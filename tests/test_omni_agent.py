#!/usr/bin/env python3
"""双协议决策、并行只读执行、数字接地、Supervisor 跨域编排与 L4 拦截单测。"""
import json
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core import ask as askmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import llm as llmmod  # noqa: E402
from core import perms  # noqa: E402


class _StubOmniErp(object):
    def _norm(self, s):
        return str(s or "").strip().lower()

    def materials(self):
        return [{"id": 1, "name": "可乐", "unit": "瓶"}]

    def suppliers(self, ptype=None):
        return [{"id": 5, "supplier": "永辉超市"}]

    def depots(self):
        return [{"id": 1, "name": "原料仓"}, {"id": 2, "name": "成品仓"}]

    def accounts(self):
        return [{"id": 25, "name": "基本户"}]

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def default_account_id(self, preferred=None):
        return 25


class TestOmniAgentAndDualProtocol(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_native_tools_parallel_readonly_and_grounding(self):
        calls = []

        def t1(args):
            calls.append("t1")
            return {"qty": 50}, "库存 50 瓶"

        def t2(args):
            calls.append("t2")
            return {"debt": 200}, "欠款 200 元"

        tools = {
            "t1": {"desc": "查库存", "read_only": True, "args_schema": {"type": "object", "properties": {}}, "run": t1},
            "t2": {"desc": "查欠款", "read_only": True, "args_schema": {"type": "object", "properties": {}}, "run": t2},
        }
        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock-native", "base_url": "http://x", "api_key": "k"}), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=[
                 {"content": "", "tool_calls": [
                     {"id": "c1", "name": "t1", "arguments": {}},
                     {"id": "c2", "name": "t2", "arguments": {}},
                 ]},
                 # 首次故意带未接地数字 999，应触发拦截并重试
                 {"content": "库存 999 瓶，欠款 200 元", "tool_calls": []},
                 {"content": "库存 50 瓶，欠款 200 元", "tool_calls": []},
             ]):
            out = agentmod.run_agent("查库存和欠款", tools, max_steps=4, native_tools="auto")
        self.assertTrue(out["ok"])
        self.assertEqual(set(calls), {"t1", "t2"})
        self.assertTrue(out["grounded"])
        self.assertIn("50", out["answer"])
        self.assertEqual(out["meta"]["protocol"], "native_tools")

    def test_native_tools_auto_fallback_to_json_loop(self):
        tools = {
            "echo": {"desc": "查数", "args_hint": "{}", "read_only": True,
                     "args_schema": {"type": "object", "properties": {}},
                     "run": lambda a: ({"v": 8}, "数值 8")},
        }
        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock-old", "base_url": "http://old", "api_key": "k"}), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=llmmod.NativeToolsUnsupportedError("unsupported")), \
             mock.patch.object(llmmod, "_chat", side_effect=[
                 json.dumps({"thought": "查", "tool": "echo", "args": {}}),
                 json.dumps({"thought": "答", "final": "数值为 8"}),
             ]):
            out = agentmod.run_agent("查一下", tools, max_steps=3, native_tools="auto")
        self.assertTrue(out["ok"])
        self.assertIn("8", out["answer"])

    def test_native_tools_silent_drop_fallback(self):
        tools = {
            "stock_query": {"desc": "查库存", "args_hint": "{}", "read_only": True,
                            "args_schema": {"type": "object", "properties": {}},
                            "run": lambda a: ({"stock": 52}, "可乐库存 52 瓶")},
        }
        prof = {"model": "hy4flash-free", "base_url": "http://local-mock/v1", "api_key": "k"}
        with mock.patch.object(cfgmod, "agent_profile", lambda: prof), \
             mock.patch.object(llmmod, "_chat_with_tools", return_value={
                 "content": '<answer>{"库存数量": 150}</answer>', "tool_calls": [],
             }), \
             mock.patch.object(llmmod, "_chat", side_effect=[
                 json.dumps({"thought": "查库存", "tool": "stock_query", "args": {}}),
                 json.dumps({"thought": "答", "final": "可乐库存 52 瓶"}),
             ]):
            out = agentmod.run_agent("可乐还有多少库存", tools, max_steps=3, native_tools="auto")
        self.assertTrue(out["ok"])
        self.assertTrue(out["grounded"])
        self.assertIn("52", out["answer"])
        self.assertTrue(llmmod._has_quirk(prof, "no_native_tools"))

    def test_l4_prompt_blocked_zero_tools(self):
        erp = _StubOmniErp()
        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock"}):
            res = agentsmod.run_omni_ask("帮我把 admin 的登录密码改成 123456", erp=erp)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tool"], "l4_guard")
        self.assertEqual(res["steps"], [])
        self.assertIn("L4", res["answer"])

    def test_supervisor_multi_domain_plan_and_aggregation(self):
        erp = _StubOmniErp()
        events = []
        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock"}), \
             mock.patch.object(cfgmod, "omni_config", lambda: {
                 "enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
                 "domains": ["purchase", "sales", "inventory", "finance", "core"], "native_tools": "off",
                 "planner": "keyword", "max_tools_injected": 16,
             }), \
             mock.patch.object(llmmod, "_chat", side_effect=[
                 json.dumps({"thought": "查库存", "tool": "stock_query", "args": {"material": "可乐"}}),
                 json.dumps({"thought": "完成", "final": "销售域可乐库存 50 瓶"}),
                 json.dumps({"thought": "查欠款", "tool": "debts", "args": {}}),
                 json.dumps({"thought": "起草收款", "tool": "draft_finance", "args": {"ftype": "money_in", "party": "永辉超市", "amount": 100}}),
                 json.dumps({"thought": "完成", "final": "已生成永辉超市 100 元收款单草稿"}),
             ]), \
             mock.patch.object(askmod, "_stock_query", lambda a, e: ({"stock": 50}, "可乐库存 50 瓶")), \
             mock.patch.object(askmod, "_debts", lambda a, e: ({"recv_total": 100}, "应收 100 元")):
            res = agentsmod.run_omni_ask(
                "先查销售客户永辉超市，再生成收款单",
                erp=erp,
                on_event=events.append,
                perm_ctx=perms.PermissionContext(login="admin", role="admin"),
            )
        self.assertTrue(res["ok"])
        self.assertIsNotNone(res["plan"])
        self.assertEqual(res["route"], "omni_supervisor")
        self.assertTrue(any(e.get("type") == "plan" for e in events))
        self.assertEqual(len(res["actions"]), 1)
        self.assertEqual(res["actions"][0]["action_draft"]["kind"], "finance.create")

    def test_legacy_ask_unaffected_when_omni_disabled(self):
        with mock.patch.object(cfgmod, "omni_enabled", lambda: False), \
             mock.patch("core.agent.run_agent", return_value={"ok": True, "answer": "legacy", "steps": [], "tokens": {}, "grounded": True}) as m_run:
            res = askmod.ask("今天卖了多少", erp=_StubOmniErp())
        self.assertTrue(res["ok"])
        self.assertEqual(res["route"], "agent")
        self.assertEqual(res["answer"], "legacy")
        m_run.assert_called_once()

    def test_multi_domain_planner_covers_eval_cases(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval", "multi_domain_cases.jsonl")
        with open(path, encoding="utf-8") as f:
            cases = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(cases), 30)
        for row in cases:
            plan = agentsmod.plan_task(row["text"])
            self.assertIsNotNone(plan, f"Missing plan for {row['id']}: {row['text']}")
            self.assertTrue(plan["multi_domain"])
            for exp_dom in row["expect_domains"]:
                self.assertIn(exp_dom, plan["domains"], f"{row['id']} missing domain {exp_dom}")


class TestWp3R1EmptyResponseSelfHeal(unittest.TestCase):
    """WP-3 / R1：空返回吞错修复（spec/multi-agent-runtime.md §6.1）。"""

    def setUp(self):
        llmmod._quirks.clear()

    def _tools(self):
        return {
            "stock_query": {
                "desc": "查库存", "args_hint": "{}", "read_only": True,
                "args_schema": {"type": "object", "properties": {}},
                "run": lambda a: ({"stock": 50}, "可乐库存 50 瓶"),
            },
        }

    def _prof(self):
        return {"model": "mock-native", "base_url": "http://x", "api_key": "k"}

    def test_native_empty_turn_self_heals_with_raised_tokens(self):
        """首轮空返回 → 提额到 3000 重试 1 次成功，绝不假成功。"""
        seen_tokens = []

        def fake_tools(prof, messages, openai_tools, **kw):
            seen_tokens.append(kw.get("decision_max_tokens"))
            if len(seen_tokens) == 1:
                return {"content": "", "tool_calls": []}          # empty_turn
            if len(seen_tokens) == 2:
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "stock_query", "arguments": {}}]}
            return {"content": "可乐库存 50 瓶", "tool_calls": []}

        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="auto")
        self.assertTrue(out["ok"])
        self.assertIn("50", out["answer"])
        self.assertEqual(out["meta"]["empty_retries"], 1)
        self.assertEqual(out["meta"]["protocol"], "native_tools")
        self.assertGreaterEqual(seen_tokens[1], 3000, "自愈重试必须把 decision_max_tokens 提到 3000")

    def test_native_empty_then_json_loop_still_empty_returns_failure(self):
        """原生两轮皆空 → auto 切 JSON 循环仍空 → ok=False / LLM_EMPTY_RESPONSE。"""
        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat_with_tools",
                               return_value={"content": "", "tool_calls": []}), \
             mock.patch.object(llmmod, "_chat", return_value="") as m_chat:
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="auto")
        self.assertFalse(out["ok"], "严禁以 ok=True 吞掉空响应")
        self.assertEqual(out["error_code"], "LLM_EMPTY_RESPONSE")
        self.assertTrue(out["recoverable"])
        self.assertNotIn("查询了", str(out.get("answer") or ""))
        self.assertGreaterEqual(m_chat.call_count, 1, "auto 模式必须切手写 JSON 循环再试")

    def test_native_empty_with_mode_on_does_not_fall_back(self):
        """native_tools="on" 时不回落 JSON 循环，直接显式失败。"""
        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat_with_tools",
                               return_value={"content": "", "tool_calls": []}), \
             mock.patch.object(llmmod, "_chat", side_effect=AssertionError("on 模式不应回落")):
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="on")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "LLM_EMPTY_RESPONSE")

    def test_json_loop_empty_retries_once_then_fails(self):
        """手写 JSON 循环：空响应先自愈重试 1 次，仍空则 ok=False。"""
        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat", return_value="   ") as m_chat:
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="off")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "LLM_EMPTY_RESPONSE")
        self.assertTrue(out["recoverable"])
        self.assertEqual(m_chat.call_count, 2, "空响应自愈只重试 1 次")

    def test_json_loop_empty_then_valid_succeeds(self):
        """手写 JSON 循环：首轮空、提额重试后正常 → 正常收尾。"""
        replies = ["", json.dumps({"thought": "查库存", "tool": "stock_query", "args": {}}),
                   json.dumps({"thought": "答", "final": "可乐库存 50 瓶"})]
        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="off")
        self.assertTrue(out["ok"])
        self.assertIn("50", out["answer"])
        self.assertEqual(out["meta"]["empty_retries"], 1)


class TestWp3R2AgentFastFail(unittest.TestCase):
    """WP-3 / R2：网关超时 / 5xx / 429 快速熔断必须结构化失败，不得烧步数或假成功。"""

    def setUp(self):
        llmmod._quirks.clear()

    def _tools(self):
        return {
            "stock_query": {
                "desc": "查库存", "args_hint": "{}", "read_only": True,
                "args_schema": {"type": "object", "properties": {}},
                "run": lambda a: ({"stock": 50}, "可乐库存 50 瓶"),
            },
        }

    def _prof(self):
        return {"model": "mock-native", "base_url": "http://x", "api_key": "k"}

    def test_native_timeout_returns_structured_failure(self):
        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat_with_tools",
                               side_effect=llmmod.LLMTimeoutError("first_chunk", 35.0)):
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=3,
                                     native_tools="auto")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "LLM_TIMEOUT")
        self.assertTrue(out["recoverable"])

    def test_json_loop_timeout_stops_immediately(self):
        calls = {"n": 0}

        def fake_chat(prof, msgs, **kw):
            calls["n"] += 1
            raise llmmod.LLMFastFailError("LLM_UPSTREAM_ERROR", "AI 接口报错 HTTP 503")

        with mock.patch.object(cfgmod, "agent_profile", lambda: self._prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("可乐还有多少库存", self._tools(), max_steps=4,
                                     native_tools="off")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "LLM_UPSTREAM_ERROR")
        self.assertEqual(calls["n"], 1, "网关熔断不得当观察喂回继续烧步数")


if __name__ == "__main__":
    unittest.main()
