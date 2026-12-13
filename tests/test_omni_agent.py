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


if __name__ == "__main__":
    unittest.main()
