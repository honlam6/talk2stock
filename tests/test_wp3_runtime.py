#!/usr/bin/env python3
"""WP-3 / R4：步骤日志（note/obs_index）、单步幂等、逃生信号与 meta 可观测性单测。

验收硬要求（§5.3 R4）：
- steps[] 每条记录写入 "note" 与 "obs_index"；
- 支持 ClarificationRequest 与 escalate_routing 特殊信号透传返回；
- 同子步 semantic_key 重复草稿拦截缓存；
- meta 新增 ttfb_ms / empty_retries / prompt_static_est / prompt_dynamic_est。
"""
import json
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod        # noqa: E402
from core import config as cfgmod         # noqa: E402
from core import contracts as cmod        # noqa: E402
from core import llm as llmmod            # noqa: E402


def _prof():
    return {"model": "mock", "base_url": "http://x", "api_key": "k"}


def _resp(payload):
    return json.dumps(payload, ensure_ascii=False)


def _read_tools():
    return {
        "stock_query": {
            "desc": "查库存", "args_hint": "{}", "read_only": True,
            "args_schema": {"type": "object", "properties": {}},
            "run": lambda a: ({"stock": 50}, "可乐库存 50 瓶"),
        },
    }


def _draft_tools(calls, semantic_key="bill.create:purchase_order:supplier_12:mat_5_100_0"):
    def run(args):
        calls.append(dict(args or {}))
        sk = semantic_key(dict(args or {})) if callable(semantic_key) else semantic_key
        draft = {"kind": "bill.create", "domain": "purchase", "title": "采购订单草稿",
                 "summary": "新建采购订单 · 美宜佳商贸", "semantic_key": sk}
        return ({"drafted": True, "kind": "bill.create", "summary": draft["summary"]},
                "已生成采购订单草稿（待人工确认）",
                {"action_draft": draft, "confirm_token": "TOKEN-ONLY-IN-MEMORY"})
    return {
        "draft_purchase_order": {
            "desc": "起草采购订单", "args_hint": "{}", "read_only": False,
            "args_schema": {"type": "object", "properties": {}},
            "run": run,
        },
    }


class TestStepLog(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_json_loop_step_has_note_and_obs_index(self):
        replies = [_resp({"thought": "查", "tool": "stock_query", "args": {}}),
                   _resp({"thought": "答", "final": "可乐库存 50 瓶"})]
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("查库存", _read_tools(), max_steps=3, native_tools="off")
        self.assertTrue(out["ok"])
        st = out["steps"][0]
        self.assertEqual(st["tool"], "stock_query")
        self.assertTrue(st["note"], "steps[0]['note'] 必须非空（修复 v5 note 永远为空的缺陷）")
        self.assertEqual(st["note"], "可乐库存 50 瓶")
        self.assertEqual(st["obs_index"], 0)
        # 非工具步也必须带 note/obs_index 键，避免下游 _extract_step_facts 读空串
        for s in out["steps"]:
            self.assertIn("note", s)
            self.assertIn("obs_index", s)

    def test_native_step_has_note_and_obs_index(self):
        def fake_tools(prof, messages, openai_tools, **kw):
            if not any(m.get("role") == "tool" for m in messages):
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "stock_query", "arguments": {}}]}
            return {"content": "库存已查到", "tool_calls": []}

        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查库存", _read_tools(), max_steps=3, native_tools="auto")
        tool_steps = [s for s in out["steps"] if s.get("tool")]
        self.assertEqual(len(tool_steps), 1)
        self.assertEqual(tool_steps[0]["note"], "可乐库存 50 瓶")
        self.assertEqual(tool_steps[0]["obs_index"], 0)

    def test_failed_step_obs_index_is_none(self):
        tools = {"boom": {"desc": "炸", "args_hint": "{}",
                          "run": lambda a: (_ for _ in ()).throw(RuntimeError("挂了"))}}
        replies = [_resp({"thought": "调", "tool": "boom", "args": {}}),
                   _resp({"thought": "答", "final": "没有数据"})]
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("查", tools, max_steps=2, native_tools="off")
        self.assertIsNone(out["steps"][0]["obs_index"])
        self.assertEqual(out["steps"][0]["note"], "")


class TestSemanticKeyDedupe(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_same_semantic_key_second_draft_is_intercepted(self):
        """同子步重复起草同 semantic_key → 复用首次草稿，不重复出草稿事件。"""
        calls = []
        events = []
        replies = [
            _resp({"thought": "起草", "tool": "draft_purchase_order",
                   "args": {"party": "美宜佳商贸", "items": [{"name": "可乐", "qty": 10}]}}),
            _resp({"thought": "再起草一次", "tool": "draft_purchase_order",
                   "args": {"party": "美宜佳商贸", "items": [{"name": "可乐", "qty": 10}],
                            "remark": "换个备注"}}),
            _resp({"thought": "收尾", "final": "已生成采购订单草稿"}),
        ]
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("向美宜佳下采购单", _draft_tools(calls), max_steps=4,
                                     native_tools="off", on_event=events.append)
        self.assertTrue(out["ok"])
        tool_steps = [s for s in out["steps"] if s.get("tool") == "draft_purchase_order"]
        self.assertEqual(len(tool_steps), 2)
        self.assertNotIn("deduped", tool_steps[0])
        self.assertTrue(tool_steps[1].get("deduped"), "同 semantic_key 的第二次草稿必须被拦截复用")
        self.assertEqual(out["meta"]["deduped_count"], 1)
        draft_events = [e for e in events if e.get("type") in ("draft", "action_draft")]
        self.assertEqual(len(draft_events), 1, "重复草稿不得再次推草稿事件（否则前端出两张卡）")

    def test_different_semantic_key_not_deduped(self):
        calls = []
        replies = [
            _resp({"thought": "起草", "tool": "draft_purchase_order", "args": {"party": "A"}}),
            _resp({"thought": "再起草", "tool": "draft_purchase_order", "args": {"party": "B"}}),
            _resp({"thought": "收尾", "final": "已生成两张草稿"}),
        ]
        tools = _draft_tools(calls, semantic_key=lambda a: "bill.create:%s" % (a.get("party") or ""))
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("下两张单", tools, max_steps=4, native_tools="off")
        tool_steps = [s for s in out["steps"] if s.get("tool") == "draft_purchase_order"]
        self.assertEqual(len(tool_steps), 2)
        self.assertFalse(any(s.get("deduped") for s in tool_steps))
        self.assertEqual(out["meta"]["deduped_count"], 0)


class TestEscapeAndClarification(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_escalate_routing_signature_frozen(self):
        self.assertTrue(cmod.assert_signature(agentmod.escalate_routing, "escalate_routing"))
        sig = agentmod.escalate_routing("落错域", ["purchase"], {"step": 1})
        self.assertEqual(sig["signal"], "escalate_routing")
        self.assertEqual(sig["suggested_domains"], ["purchase"])

    def test_json_loop_escalate_terminates_with_current_facts(self):
        replies = [
            _resp({"thought": "先查一下", "tool": "stock_query", "args": {}}),
            _resp({"thought": "这不是我的域", "tool": "escalate_routing",
                   "args": {"reason": "需要采购域", "suggested_domains": ["purchase"]}}),
            AssertionError("escalate_routing 之后不得再调 LLM"),
        ]
        events = []
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies) as m_chat:
            out = agentmod.run_agent("查库存并下单", _read_tools(), max_steps=4,
                                     native_tools="off", on_event=events.append)
        self.assertTrue(out["ok"])
        self.assertEqual(m_chat.call_count, 2, "escalate_routing 必须立即终止循环")
        self.assertEqual(out["escalate_routing"]["reason"], "需要采购域")
        self.assertEqual(out["escalate_routing"]["suggested_domains"], ["purchase"])
        self.assertTrue(out["meta"]["escalated"])
        self.assertIn("可乐库存 50 瓶", out["answer"], "必须返回当前步骤已核实事实")
        self.assertTrue(any(e.get("type") == "escalate_routing" for e in events))

    def test_native_escalate_terminates_without_executing_tools(self):
        def fake_tools(prof, messages, openai_tools, **kw):
            return {"content": "", "tool_calls": [
                {"id": "c1", "name": "escalate_routing",
                 "arguments": {"reason": "落错域", "suggested_domains": ["sales"]}}]}

        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查库存", _read_tools(), max_steps=3, native_tools="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(out["escalate_routing"]["suggested_domains"], ["sales"])
        self.assertTrue(out["meta"]["escalated"])
        self.assertEqual([s for s in out["steps"] if s.get("tool") == "stock_query"], [],
                         "逃生信号命中时不得再执行任何业务工具")

    def test_clarification_request_passthrough(self):
        clar = {
            "status": "needs_clarification", "kind": "bill.create", "domain": "purchase",
            "question": "请问向哪家供应商采购多少瓶可口可乐？",
            "missing_fields": [{"field": "party", "label": "供应商", "required": True}],
            "confirm_token": "",
        }
        tools = {"draft_purchase_order": {
            "desc": "起草采购订单", "args_hint": "{}", "read_only": False,
            "args_schema": {"type": "object", "properties": {}},
            "run": lambda a: (clar, "缺少供应商，需要补充"),
        }}
        events = []
        replies = [_resp({"thought": "起草", "tool": "draft_purchase_order", "args": {}}),
                   _resp({"thought": "追问", "final": "请问向哪家供应商采购多少瓶可口可乐？"})]
        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("下采购单", tools, max_steps=3, native_tools="off",
                                     on_event=events.append)
        self.assertTrue(out["ok"])
        self.assertEqual(len(out.get("clarifications") or []), 1)
        self.assertEqual(out["clarifications"][0]["question"], clar["question"])
        self.assertEqual(out["steps"][0]["clarification"]["status"], "needs_clarification")
        self.assertTrue(any(e.get("type") == "clarification" for e in events))
        # R15：澄清对象绝不携带可提交令牌
        self.assertEqual(out["clarifications"][0].get("confirm_token"), "")
        self.assertNotIn("TOKEN-ONLY-IN-MEMORY", json.dumps(out, ensure_ascii=False, default=str))


class TestMetaObservability(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_meta_has_runtime_metrics(self):
        def fake_chat(prof, msgs, **kw):
            u = kw.get("collect")
            if u is not None:
                u.update({"prompt_tokens": 10, "completion_tokens": 5, "estimated": False,
                          "ttfb_ms": 120})
            return _resp({"thought": "答", "final": "已处理"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查库存", _read_tools(), max_steps=2, native_tools="off")
        meta = out["meta"]
        for key in ("ttfb_ms", "empty_retries", "prompt_static_est", "prompt_dynamic_est",
                    "deduped_count"):
            self.assertIn(key, meta)
        self.assertEqual(meta["ttfb_ms"], [120])
        self.assertEqual(meta["empty_retries"], 0)
        self.assertGreater(meta["prompt_static_est"], 0)
        self.assertGreaterEqual(meta["prompt_dynamic_est"], 0)
        self.assertEqual(out["tokens"]["prompt_static_est"], meta["prompt_static_est"])
        self.assertEqual(out["tokens"]["prompt_dynamic_est"], meta["prompt_dynamic_est"])

    def test_native_meta_has_runtime_metrics(self):
        def fake_tools(prof, messages, openai_tools, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 10, "completion_tokens": 5, "ttfb_ms": 88})
            return {"content": "库存已查到", "tool_calls": []}

        with mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查库存", _read_tools(), max_steps=2, native_tools="auto")
        meta = out["meta"]
        self.assertEqual(meta["protocol"], "native_tools")
        self.assertEqual(meta["ttfb_ms"], [88])
        self.assertIn("prompt_static_est", meta)
        self.assertIn("prompt_dynamic_est", meta)


if __name__ == "__main__":
    unittest.main()
