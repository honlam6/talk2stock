#!/usr/bin/env python3
"""Omni v6 收口审计修复单测：
1. report_party_rank 装饰器错挂修复 + ToolRegistry.self_check() handler 签名防回归；
2. to_agent_tools 透传 compact_schema / terminal_on_draft，写工具出草稿 1 轮早停；
3. 请求级 Token 预算池（单域/重路由/DAG 共享）与步数不重置；
4. Native 空输出回退 JSON 时扣减已用步数与 Token。
"""
import inspect
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from core import agent as agentmod
from core import agents as agentsmod
from core import config as cfgmod
from core import ledger as ledgermod
from core import llm as llmmod
from core import tools as toolsmod
from core.agents import router as routermod
from core.agents.blackboard import RunBlackboard


class TestReportPartyRankAndSelfCheck(unittest.TestCase):
    def test_report_party_rank_handler_signature_and_return(self):
        toolsmod.ensure_loaded()
        sp = toolsmod.REGISTRY.get("report_party_rank")
        self.assertIsNotNone(sp)
        self.assertEqual(sp.handler.__name__, "_report_party_rank")
        params = list(inspect.signature(sp.handler).parameters.keys())
        self.assertEqual(params[:2], ["args", "ctx"])

        ctx = toolsmod.ToolContext(erp=None, perm_ctx=None)
        fake_res = {"suppliers": [{"name": "华东供货商", "amount": 1000.0}], "customers": []}
        with mock.patch.object(ledgermod, "top_parties", return_value=fake_res) as m_top:
            res = sp.handler({"top": 5}, ctx)
        self.assertIsInstance(res, tuple)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0], fake_res)
        self.assertIn("5", res[1])
        m_top.assert_called_once_with(top=5)

    def test_self_check_rejects_bad_handler_signature(self):
        toolsmod.ensure_loaded()
        self.assertEqual(toolsmod.REGISTRY.self_check(), [])

        reg = toolsmod.ToolRegistry()

        def bad_order(ctx, top):
            return {}, ""

        def bad_arity(args):
            return {}, ""

        reg.register(toolsmod.ToolSpec(
            name="bad_order_tool", domain="report", desc="bad",
            args_schema={"type": "object", "properties": {}}, handler=bad_order,
        ))
        reg.register(toolsmod.ToolSpec(
            name="bad_arity_tool", domain="report", desc="bad2",
            args_schema={"type": "object", "properties": {}}, handler=bad_arity,
        ))
        errs = reg.self_check()
        self.assertTrue(any("bad_order_tool" in e for e in errs), errs)
        self.assertTrue(any("bad_arity_tool" in e for e in errs), errs)


class TestCompactSchemaAndTerminalOnDraft(unittest.TestCase):
    def test_to_agent_tools_exposes_compact_and_terminal_on_draft(self):
        toolsmod.ensure_loaded()
        sp_w = toolsmod.REGISTRY.get("draft_purchase_order")
        sp_r = toolsmod.REGISTRY.get("stock_query")
        ctx = toolsmod.ToolContext()
        at = toolsmod.to_agent_tools([sp_w, sp_r], ctx)
        self.assertTrue(at["draft_purchase_order"]["terminal_on_draft"])
        self.assertFalse(at["stock_query"]["terminal_on_draft"])
        self.assertIsInstance(at["draft_purchase_order"]["compact_schema"], dict)
        self.assertEqual(at["draft_purchase_order"]["compact_schema"].get("type"), "object")

    def test_native_uses_compact_schema_and_stops_on_draft_in_one_call(self):
        captured_tools = []
        long_desc = "非常非常冗长的参数说明" * 10
        compact_schema = {
            "type": "object",
            "properties": {"party": {"type": "string", "description": "简短说明"}},
        }
        full_schema = {
            "type": "object",
            "properties": {"party": {"type": "string", "description": long_desc}},
        }
        draft_extra = {
            "action_draft": {"kind": "bill.create", "summary": "采购入库单", "semantic_key": "k1"},
            "confirm_token": "tok123",
        }
        tools = {
            "draft_purchase_order": {
                "desc": "起草采购单",
                "args_hint": "{}",
                "read_only": False,
                "terminal": False,
                "terminal_on_draft": True,
                "args_schema": full_schema,
                "compact_schema": compact_schema,
                "run": lambda args: (
                    {"drafted": True, "summary": "采购入库单"},
                    "已生成采购草稿（待人工确认）：采购入库单。",
                    draft_extra,
                ),
            }
        }

        def fake_chat(prof, messages, openai_tools, **kw):
            captured_tools.append(openai_tools)
            collect = kw.get("collect")
            if isinstance(collect, dict):
                collect.update({"prompt_tokens": 500, "completion_tokens": 80})
            return {
                "content": "",
                "tool_calls": [{"id": "c1", "name": "draft_purchase_order", "arguments": {"party": "华东"}}],
            }

        prof = {"base_url": "http://mock", "model": "mock-m"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat) as m_chat:
            res = agentmod.run_agent("采购100瓶可乐", tools, max_steps=4, native_tools="on")

        self.assertTrue(res["ok"])
        self.assertEqual(m_chat.call_count, 1)
        self.assertEqual(res["meta"]["llm_calls"], 1)
        self.assertTrue(res["meta"]["terminal"])
        self.assertIn("已生成采购草稿", res["answer"])
        self.assertEqual(captured_tools[0][0]["function"]["parameters"], compact_schema)

    def test_terminal_on_draft_does_not_stop_on_clarification(self):
        clar = {"status": "needs_clarification", "kind": "bill.create", "question": "请问采购多少瓶？"}
        tools = {
            "draft_purchase_order": {
                "desc": "起草采购单",
                "args_hint": "{}",
                "read_only": False,
                "terminal": False,
                "terminal_on_draft": True,
                "args_schema": {"type": "object", "properties": {}},
                "compact_schema": {"type": "object", "properties": {}},
                "run": lambda args: (
                    {"needs_clarification": True, "status": "needs_clarification", "question": "请问采购多少瓶？"},
                    "请问采购多少瓶？",
                    {"clarification": clar},
                ),
            }
        }
        calls = [0]

        def fake_chat(prof, messages, openai_tools, **kw):
            calls[0] += 1
            if calls[0] == 1:
                return {
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "draft_purchase_order", "arguments": {}}],
                }
            return {"content": "请问需要采购多少瓶？", "tool_calls": []}

        prof = {"base_url": "http://mock", "model": "mock-m"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat):
            res = agentmod.run_agent("采购可乐", tools, max_steps=4, native_tools="on")

        self.assertTrue(res["ok"])
        self.assertEqual(calls[0], 2)
        self.assertFalse(res["meta"]["terminal"])
        self.assertEqual(len(res.get("clarifications") or []), 1)


class TestBudgetAndStepAccounting(unittest.TestCase):
    def test_native_empty_fallback_deducts_steps_and_tokens(self):
        tools = {
            "stock_query": {
                "desc": "查库存",
                "args_hint": "{}",
                "read_only": True,
                "args_schema": {"type": "object", "properties": {}},
                "compact_schema": {"type": "object", "properties": {}},
                "run": lambda args: ({"total": 10}, "库存 10"),
            }
        }
        seen_json_kwargs = {}

        def fake_chat_tools(prof, messages, openai_tools, **kw):
            collect = kw.get("collect")
            if isinstance(collect, dict):
                collect.update({"prompt_tokens": 1200, "completion_tokens": 300})
            return {"content": "", "tool_calls": []}

        def fake_json(goal, tools, prof, **kw):
            seen_json_kwargs.update(kw)
            return {
                "ok": True, "answer": "ok", "steps": [],
                "tokens": {"prompt": 400, "completion": 100, "estimated": False},
                "observations": [], "meta": {"llm_calls": 1, "empty_retries": 0},
            }

        prof = {"base_url": "http://mock", "model": "mock-m"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat_tools), \
             mock.patch.object(agentmod, "_run_agent_json", side_effect=fake_json):
            res = agentmod.run_agent("查库存", tools, max_steps=4, max_tokens=10000, native_tools="auto")

        self.assertTrue(res["ok"])
        # round_idx=1 在 native 中消耗了 1 步和 2 次空响应（共 3000 token）
        self.assertEqual(seen_json_kwargs["max_steps"], 3)
        self.assertEqual(seen_json_kwargs["max_tokens"], 7000)
        self.assertEqual(res["tokens"]["prompt"], 2800)
        self.assertEqual(res["tokens"]["completion"], 700)

    def test_dag_stops_next_wave_when_token_budget_exhausted(self):
        toolsmod.ensure_loaded()
        plan = {
            "source": "test",
            "domains": ["inventory", "purchase"],
            "steps": [
                {"step": 1, "domain": "inventory", "mode": "read", "goal": "查库存", "depends_on": []},
                {"step": 2, "domain": "purchase", "mode": "read", "goal": "查采购单", "depends_on": [1]},
            ],
        }
        common = {
            "text": "查库存再查采购单",
            "prof": {"model": "mock-m"},
            "erp": None,
            "history": None,
            "active_actions": [],
            "eff_perm": None,
            "omni_cfg": {"enabled": True, "max_request_tokens_dag": 5000, "compact_context": True},
            "native_mode": "off",
            "base_context": "",
            "blackboard": RunBlackboard(),
            "on_event": None,
            "on_event_lock": threading.Lock(),
            "images": None,
            "previous_draft": None,
            "attachments": None,
            "token_budget": None,
        }
        call_max_tokens = []

        def fake_run_agent(goal, run_tools, **kw):
            call_max_tokens.append(kw.get("max_tokens"))
            return {
                "ok": True,
                "answer": "库存 10 瓶。",
                "steps": [{"step": 1, "tool": "stock_query", "ok": True, "observation": {"total": 10}}],
                "observations": [{"total": 10}],
                "tokens": {"prompt": 4500, "completion": 800, "estimated": False},
                "meta": {"llm_calls": 1, "steps_used": 1},
            }

        with mock.patch.object(agentmod, "run_agent", side_effect=fake_run_agent) as m_run:
            res = agentsmod._run_dag_plan(plan, common)

        # 第 1 波烧完 5300 > 5000 后，第 2 波直接跳过，不再调 LLM
        self.assertEqual(m_run.call_count, 1)
        self.assertEqual(call_max_tokens, [5000])
        self.assertTrue(any(pf.get("error_code") == "TOKEN_BUDGET_EXHAUSTED"
                            for pf in (res.get("partial_failures") or [])))

    def test_escalation_deducts_steps_and_shares_token_budget(self):
        toolsmod.ensure_loaded()
        dec1 = routermod.RouteDecision(mode="single", domain="purchase", domains=["purchase"], source="fast_rule")
        dec2 = routermod.RouteDecision(mode="single", domain="sales", domains=["sales"], source="escalation")
        recorded = []

        def fake_single_once(decision, text, prof, erp, history, active_actions, eff_perm,
                             omni_cfg, native_mode, tool_ctx, emit, **kw):
            recorded.append({
                "domain": decision.domain,
                "max_steps_override": kw.get("max_steps_override"),
                "max_tokens_override": kw.get("max_tokens_override"),
            })
            if len(recorded) == 1:
                return ({
                    "ok": True, "answer": "", "steps": [], "observations": [],
                    "tokens": {"prompt": 3000, "completion": 500, "estimated": False},
                    "meta": {"llm_calls": 1, "steps_used": 2},
                    "escalate_routing": {"signal": "escalate_routing", "reason": "错域", "suggested_domains": ["sales"]},
                }, [], 10)
            return ({
                "ok": True, "answer": "销售已完成。", "steps": [], "observations": [],
                "tokens": {"prompt": 1000, "completion": 200, "estimated": False},
                "meta": {"llm_calls": 1, "steps_used": 1},
            }, [], 10)

        with mock.patch.object(agentsmod, "_run_single_once", side_effect=fake_single_once), \
             mock.patch.object(routermod, "reroute_after_escalation", return_value=dec2):
            out = agentsmod._run_single_with_escalation(
                dec1, "查销售", {"model": "m"}, None, None, [], None,
                {"enabled": True, "max_request_tokens_single": 10000},
                "off", toolsmod.ToolContext(), lambda e: None,
                plan_usage={"prompt_tokens": 500, "completion_tokens": 100},
            )

        self.assertTrue(out["response"]["ok"])
        self.assertEqual(len(recorded), 2)
        # 首次扣除 plan_usage (600) -> 剩余 9400
        self.assertEqual(recorded[0]["max_tokens_override"], 9400)
        self.assertIsNone(recorded[0]["max_steps_override"])
        # 二次扣除首次 3500 -> 剩余 5900；首次 steps_used=2，sales base=4 -> max(2, 4-2)=2
        self.assertEqual(recorded[1]["max_tokens_override"], 5900)
        self.assertEqual(recorded[1]["max_steps_override"], 2)


if __name__ == "__main__":
    unittest.main()
