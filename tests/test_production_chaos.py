#!/usr/bin/env python3
"""生产级 ERP Agent 确定性运行态混沌与边界测试套件。

支持两种运行方式：
1. 标准单测：`python3 -m unittest tests.test_production_chaos`
2. 实证审计日志模式：`python3 tests/test_production_chaos.py --verbose-trace`
"""
import argparse
import concurrent.futures
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

from core import agent as agentmod
from core import agents as agentsmod
from core import config as cfgmod
from core import gate as gatemod
from core import llm as llmmod
from core import perms as permsmod
from core import runtime as rtmod
from core.agents import planner as plannermod
from core.agents import router as routermod

_VERBOSE_TRACE = ("--verbose-trace" in sys.argv)


def _trace_log(title, payload):
    if not _VERBOSE_TRACE:
        return
    print(f"\n[CHAOS] === {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str)[:3200])


def _dummy_perm():
    return permsmod.PermissionContext(
        login="admin", role="admin", uid=1,
        role_ids=[1], depot_flag=False, customer_flag=False,
    )


def _dummy_prof():
    return {
        "name": "chaos-mock",
        "base_url": "https://mock.local/v1",
        "model": "mock-chaos-model",
        "api_key": "sk-mock",
    }


def _dummy_erp():
    erp = mock.MagicMock()
    erp.user = "admin"
    erp.suppliers.return_value = [{"supplier": "永辉超市"}, {"supplier": "农夫山泉"}]
    erp.depots.return_value = [{"id": 1, "name": "主仓库", "isDefault": True}]
    erp.accounts.return_value = [{"id": 1, "name": "现金账户"}]
    return erp


def _base_omni_cfg(**overrides):
    cfg = dict(cfgmod.DEFAULTS["omni"])
    cfg.update({
        "enabled": True,
        "write_levels": ["L1", "L2", "L3"],
        "allow_l3_admin": True,
        "planner": "llm",
        "native_tools": "auto",
        "wall_timeout_single_s": 30,
        "wall_timeout_dag_s": 60,
        "tool_timeout_s": 5,
        "tool_max_retries": 2,
    })
    cfg.update(overrides)
    return cfg


class ChaosTestBase(unittest.TestCase):
    def setUp(self):
        rtmod.TOOL_CIRCUIT_BREAKER.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self._p_data = mock.patch.object(cfgmod, "data_dir", return_value=self._tmp.name)
        self._p_prof = mock.patch.object(cfgmod, "agent_profile", return_value=_dummy_prof())
        self._p_data.start()
        self._p_prof.start()

    def tearDown(self):
        self._p_prof.stop()
        self._p_data.stop()
        rtmod.TOOL_CIRCUIT_BREAKER.reset()
        self._tmp.cleanup()


class TestFSMAndBudgetInvariants(ChaosTestBase):
    def test_fsm_rejects_illegal_and_terminal_transitions(self):
        fsm = rtmod.OrchestrationFSM()
        self.assertEqual(fsm.state, rtmod.FSMState.INIT)
        with self.assertRaises(rtmod.InvalidTransitionError):
            fsm.transition(rtmod.FSMState.EXECUTING, "skip_guard")

        fsm.transition(rtmod.FSMState.GUARD_CHECK, "ok")
        fsm.transition(rtmod.FSMState.ROUTING, "ok")
        fsm.transition(rtmod.FSMState.PLANNING, "ok")
        fsm.transition(rtmod.FSMState.EXECUTING, "ok")
        fsm.transition(rtmod.FSMState.VERIFYING, "ok")
        fsm.transition(rtmod.FSMState.COMPLETED, "done")
        self.assertTrue(fsm.is_terminal)

        with self.assertRaises(rtmod.InvalidTransitionError):
            fsm.transition(rtmod.FSMState.ROUTING, "reenter")
        _trace_log("FSM_INVARIANTS", fsm.snapshot())


class TestRoutingBoundaries(ChaosTestBase):
    def test_l4_and_out_of_scope_zero_tools_and_zero_llm(self):
        erp = _dummy_erp()
        perm = _dummy_perm()
        cfg = _base_omni_cfg()
        cfg_multi = _base_omni_cfg(architecture="multi_agent")
        with mock.patch.object(llmmod, "_chat", side_effect=AssertionError("禁止浪费 LLM")), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=AssertionError("禁止调用 Agent")):
            with mock.patch.object(cfgmod, "omni_config", return_value=cfg):
                res_l4 = agentsmod.run_omni_ask("帮我把admin登录密码改成123456", erp=erp, perm_ctx=perm)
            # v9：single_core 已移除硬正则 OOS 拦截，允许混合闲聊交给模型自然回应；legacy multi_agent 仍保留 oos_guard。
            with mock.patch.object(cfgmod, "omni_config", return_value=cfg_multi):
                res_oos = agentsmod.run_omni_ask("明天北京天气预报怎么样，会下雨吗", erp=erp, perm_ctx=perm)
                res_poem = agentsmod.run_omni_ask("帮我写一首关于春天的五言绝句", erp=erp, perm_ctx=perm)

        self.assertEqual(res_l4["fsm_state"], "REJECTED")
        self.assertEqual(res_l4["route"], "omni_guard")
        self.assertEqual(res_l4["steps"], [])
        self.assertEqual(res_oos["fsm_state"], "REJECTED")
        self.assertEqual(res_oos["tool"], "oos_guard")
        self.assertEqual(res_oos["data"]["refused"], "OUT_OF_SCOPE")
        self.assertIn("进销存", res_oos["answer"])
        self.assertEqual(res_oos["steps"], [])
        self.assertEqual(res_poem["fsm_state"], "REJECTED")
        self.assertEqual(res_poem["tool"], "oos_guard")
        _trace_log("ROUTING_OOS", {"route": res_oos["trace"]["route"], "fsm": res_oos["trace"]["fsm"]})

    def test_ambiguous_erp_abstains_and_planner_500_downgrades_writes(self):
        erp = _dummy_erp()
        perm = _dummy_perm()
        cfg = _base_omni_cfg()

        fast1 = routermod.classify_fast("帮我办一下退货", erp=erp, perm_ctx=perm)
        fast2 = routermod.classify_fast("对个账", erp=erp, perm_ctx=perm)
        self.assertTrue(fast1["abstain"])
        self.assertTrue(fast2["abstain"])

        with mock.patch.object(llmmod, "_chat", side_effect=RuntimeError("HTTP 500 Internal Server Error")):
            dec = routermod.route_request(
                "先查库存并对个账顺便生成退货单",
                prof=_dummy_prof(), erp=erp, perm_ctx=perm, omni_cfg=cfg,
            )
        self.assertEqual(getattr(dec, "fallback_reason", ""), "planner_failed")
        self.assertTrue(getattr(dec, "degraded", False))
        if dec.plan:
            self.assertTrue(all(st.get("mode") == "read" for st in dec.plan.get("steps", [])),
                            f"Planner 崩溃降级时模糊写操作必须被安全降为只读: {dec.plan}")
        _trace_log("PLANNER_500_FALLBACK", dec.to_dict())

    def test_anti_bounce_escalation_prevents_ping_pong(self):
        cfg = _base_omni_cfg()
        with mock.patch.object(
            plannermod, "plan_with_llm",
            return_value={"multi_domain": False, "domains": ["purchase"], "steps": [
                {"step": 1, "domain": "purchase", "mode": "read", "goal": "查采购", "depends_on": []}
            ], "source": "llm"},
        ):
            blocked = routermod.reroute_after_escalation(
                "查采购情况", _dummy_prof(), omni_cfg=cfg,
                escalated_from="purchase", suggested_domains=["purchase"],
                escalation_count=0, max_escalations=1,
                visited_domains={"purchase"},
            )
        self.assertIsNone(blocked)
        second_limit = routermod.reroute_after_escalation(
            "查销售情况", _dummy_prof(), omni_cfg=cfg,
            escalated_from="purchase", suggested_domains=["sales"],
            escalation_count=1, max_escalations=1,
        )
        self.assertIsNone(second_limit)


class TestToolFaultInjection(ChaosTestBase):
    def test_schema_validation_blocks_bad_args_then_llm_recovers(self):
        calls = {"n": 0}
        schema = {
            "type": "object",
            "required": ["depot", "limit"],
            "properties": {
                "depot": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        }

        def handler(args):
            calls["n"] += 1
            return {"stock": 42, "depot": args["depot"], "limit": args["limit"]}, f"{args['depot']} 库存 42 瓶"

        tools = {
            "stock_probe": {
                "desc": "查仓库库存",
                "read_only": True,
                "risk": "L0",
                "args_schema": schema,
                "run": handler,
            }
        }
        trace = rtmod.RunTrace(text="查主仓库库存")
        # 第1轮 LLM 传错类型（limit=True 布尔伪装整数 + 缺 depot）；第2轮自纠
        fake_llm = [
            {"content": "", "tool_calls": [{"id": "tc1", "name": "stock_probe", "arguments": {"limit": True}}]},
            {"content": "", "tool_calls": [{"id": "tc2", "name": "stock_probe", "arguments": {"depot": "主仓库", "limit": 10}}]},
            {"content": "主仓库库存为 42 瓶。", "tool_calls": []},
        ]
        with mock.patch.object(cfgmod, "omni_config", return_value=_base_omni_cfg()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_llm):
            out = agentmod.run_agent(
                "查主仓库库存", tools, native_tools="on", max_steps=4, trace=trace, span_id="sp_schema",
            )

        self.assertTrue(out["ok"])
        self.assertEqual(calls["n"], 1, "非法参数绝不能穿透进 handler")
        self.assertEqual(out["meta"]["schema_rejects"], 1)
        self.assertIn("42", out["answer"])
        tdict = trace.to_dict()
        self.assertEqual(tdict["tool_calls"][0]["error_code"], "SCHEMA_VALIDATION_ERROR")
        self.assertFalse(tdict["tool_calls"][0]["validation_ok"])
        _trace_log("SCHEMA_VALIDATION_SELF_HEAL", tdict["tool_calls"])

    def test_timeout_and_readonly_retry_vs_write_zero_retry(self):
        ro_attempts = {"n": 0}
        wr_attempts = {"n": 0}

        def flaky_ro(_args):
            ro_attempts["n"] += 1
            if ro_attempts["n"] < 3:
                raise ConnectionError("HTTP 503 Service Unavailable")
            return {"debt": 880.0}, "客户欠款 880 元"

        def hung_ro(_args):
            time.sleep(1.5)
            return {"debt": 1}, "never"

        def flaky_wr(_args):
            wr_attempts["n"] += 1
            raise TimeoutError("HTTP 504 Gateway Timeout")

        ro_tool = {"desc": "flaky ro", "read_only": True, "risk": "L0",
                   "args_schema": {"type": "object", "properties": {}}, "run": flaky_ro}
        hung_tool = {"desc": "hung ro", "read_only": True, "risk": "L0",
                     "args_schema": {"type": "object", "properties": {}}, "run": hung_ro}
        wr_tool = {"desc": "write", "read_only": False, "risk": "L1",
                   "args_schema": {"type": "object", "properties": {}}, "run": flaky_wr}

        trace = rtmod.RunTrace(text="tool fault chaos")
        breaker = rtmod.ToolCircuitBreaker(failure_threshold=5, reset_timeout_s=30)

        # 1) 只读瞬态 503 -> 自动重试后成功 (attempts=3, retries=2)
        d1, _, _, ok1, _, m1 = rtmod.execute_tool_with_guard(
            "flaky_ro", {}, ro_tool, trace=trace, tool_timeout_s=1.0, max_retries=2, circuit_breaker=breaker,
        )
        self.assertTrue(ok1)
        self.assertEqual(ro_attempts["n"], 3)
        self.assertEqual(m1["retries"], 2)

        # 2) 只读工具卡死 -> 单工具超时快速返回 (< 0.5s)
        t0 = time.monotonic()
        d2, _, _, ok2, _, m2 = rtmod.execute_tool_with_guard(
            "hung_ro", {}, hung_tool, trace=trace, tool_timeout_s=0.12, max_retries=0, circuit_breaker=breaker,
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(ok2)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(m2["error_code"], "TIMEOUT")

        # 3) 写工具报错 -> 严禁自动重试 (attempts=1, retries=0)
        d3, _, _, ok3, _, m3 = rtmod.execute_tool_with_guard(
            "flaky_wr", {}, wr_tool, trace=trace, tool_timeout_s=1.0, max_retries=2, circuit_breaker=breaker,
        )
        self.assertFalse(ok3)
        self.assertEqual(wr_attempts["n"], 1, "写工具严禁自动重试")
        self.assertEqual(m3["retries"], 0)
        self.assertEqual(m3["error_code"], "TIMEOUT")
        _trace_log("FAULT_INJECTION_TOOL_CALLS", trace.to_dict()["tool_calls"])

    def test_dirty_data_and_parallel_crash_isolation_and_circuit_breaker(self):
        # 1) 脏数据净化与拦截：NaN、None、非元组
        nan_tool = {"desc": "nan", "read_only": True, "risk": "L0",
                    "args_schema": {"type": "object", "properties": {}},
                    "run": lambda _a: ({"amount": float("nan")}, "bad")}
        none_tool = {"desc": "none", "read_only": True, "risk": "L0",
                     "args_schema": {"type": "object", "properties": {}},
                     "run": lambda _a: None}
        boom_tool = {"desc": "boom", "read_only": True, "risk": "L0",
                     "args_schema": {"type": "object", "properties": {}},
                     "run": lambda _a: (_ for _ in ()).throw(RuntimeError("unexpected crash"))}
        good_tool = {"desc": "good", "read_only": True, "risk": "L0",
                     "args_schema": {"type": "object", "properties": {}},
                     "run": lambda _a: ({"qty": 18}, "库存 18 件")}

        tools = {"nan_t": nan_tool, "none_t": none_tool, "boom_t": boom_tool, "good_t": good_tool}
        par_res = rtmod.execute_readonly_parallel(
            [("nan_t", {}), ("none_t", {}), ("boom_t", {}), ("good_t", {})],
            tools, tool_timeout_s=1.0, max_retries=0,
        )
        self.assertEqual(len(par_res), 4)
        self.assertFalse(par_res[0][3])
        self.assertEqual(par_res[0][0]["error_code"], "DIRTY_DATA_ERROR")
        self.assertFalse(par_res[1][3])
        # None 返回现在被统一信封规范成 EMPTY_RESULT（不再是「格式异常」脏数据）
        self.assertIn(par_res[1][0]["error_code"], ("EMPTY_RESULT", "DIRTY_DATA_ERROR"))
        self.assertFalse(par_res[2][3])
        self.assertTrue(par_res[3][3])
        self.assertEqual(par_res[3][0]["qty"], 18)

        # 2) 熔断器：3次瞬态故障后开启；第4次不进 handler
        calls = {"transient": 0, "biz": 0}
        breaker = rtmod.ToolCircuitBreaker(failure_threshold=3, reset_timeout_s=60)
        trans_tool = {
            "desc": "trans", "read_only": True, "risk": "L0",
            "args_schema": {"type": "object", "properties": {}},
            "run": lambda _a: (calls.__setitem__("transient", calls["transient"] + 1)
                               or (_ for _ in ()).throw(ConnectionError("HTTP 502 bad gateway"))),
        }
        biz_tool = {
            "desc": "biz", "read_only": True, "risk": "L0",
            "args_schema": {"type": "object", "properties": {}},
            "run": lambda _a: (calls.__setitem__("biz", calls["biz"] + 1)
                               or ({"error": "未找到该单号"}, None)),
        }
        for _ in range(4):
            rtmod.execute_tool_with_guard("trans", {}, trans_tool, max_retries=0, circuit_breaker=breaker)
            rtmod.execute_tool_with_guard("biz", {}, biz_tool, max_retries=0, circuit_breaker=breaker)
        self.assertEqual(calls["transient"], 3, "熔断开启后第4次必须直接被拦截")
        self.assertEqual(breaker.state_of("trans"), "OPEN")
        self.assertEqual(calls["biz"], 4, "业务报错绝不能触发熔断")
        self.assertEqual(breaker.state_of("biz"), "CLOSED")

    def test_concurrent_gate_token_replay_protection(self):
        draft = {"kind": "bill.create", "sub_type": "采购订单", "items": [{"name": "可乐", "qty": 10}]}
        token = gatemod.issue(draft, meta={"operator": "admin"})
        results = []
        lock = threading.Lock()

        def try_consume():
            ok, _, _reason = gatemod.check(token, draft)
            with lock:
                results.append(ok)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(try_consume) for _ in range(8)]
            for f in futs:
                f.result()
        self.assertEqual(results.count(True), 1, f"并发重放必须严格仅 1 次成功: {results}")
        self.assertEqual(results.count(False), 7)


class TestMultiAgentStressAndTrace(ChaosTestBase):
    def test_complex_dag_converges_with_full_trace(self):
        erp = _dummy_erp()
        perm = _dummy_perm()
        cfg = _base_omni_cfg()

        plan_override = {
            "steps": [
                {"step": 1, "domain": "inventory", "mode": "read", "goal": "查可乐库存", "depends_on": []},
                {"step": 2, "domain": "report", "mode": "read", "goal": "查本月销售额", "depends_on": []},
                {"step": 3, "domain": "purchase", "mode": "write", "goal": "根据库存起草农夫山泉可乐采购订单", "depends_on": [1, 2]},
            ]
        }

        tool_specs = [
            mock.MagicMock(
                name="stock_query", domain="inventory", domains=["inventory"], risk="L0",
                read_only=True, mutates=False, permission="", terminal=False, terminal_on_draft=False,
                internal=False, core=False, desc="查库存", args_hint="{}",
                args_schema={"type": "object", "required": ["material"], "properties": {"material": {"type": "string"}}},
                compact_args_schema=lambda: {"type": "object", "required": ["material"], "properties": {"material": {"type": "string"}}},
                handler=lambda a, c: ({"material": a["material"], "stock": 6}, f"{a['material']} 当前库存 6 瓶"),
            ),
            mock.MagicMock(
                name="month_stats", domain="report", domains=["report"], risk="L0",
                read_only=True, mutates=False, permission="", terminal=False, terminal_on_draft=False,
                internal=False, core=False, desc="查月报", args_hint="{}",
                args_schema={"type": "object", "properties": {}},
                compact_args_schema=lambda: {"type": "object", "properties": {}},
                handler=lambda a, c: ({"sell_amt": 5200.0}, "本月销售额 5200 元"),
            ),
            mock.MagicMock(
                name="draft_purchase_order", domain="purchase", domains=["purchase"], risk="L1",
                read_only=False, mutates=True, permission="", terminal=False, terminal_on_draft=True,
                internal=False, core=False, desc="起草采购订单", args_hint="{}",
                args_schema={"type": "object", "required": ["supplier", "qty"],
                             "properties": {"supplier": {"type": "string"}, "qty": {"type": "integer", "minimum": 1}}},
                compact_args_schema=lambda: {"type": "object", "required": ["supplier", "qty"],
                                             "properties": {"supplier": {"type": "string"}, "qty": {"type": "integer", "minimum": 1}}},
                handler=lambda a, c: (
                    {"drafted": True, "kind": "bill.create", "risk": "L1", "summary": f"{a['supplier']} 可乐 {a['qty']} 瓶"},
                    f"已生成草稿（待人工确认）：{a['supplier']} 可乐 {a['qty']} 瓶。",
                    {"action_draft": {"id": "d_1", "kind": "bill.create", "domain": "purchase", "risk": "L1",
                                      "semantic_key": "po_cola_20", "title": "采购订单草稿", "summary": "采购可乐20瓶"},
                     "confirm_token": "tok_secret_demo"},
                ),
            ),
        ]
        # MagicMock(name=...) sets mock internal name, assign real attributes explicitly
        tool_specs[0].name = "stock_query"
        tool_specs[1].name = "month_stats"
        tool_specs[2].name = "draft_purchase_order"

        def fake_select(dom, mode, eff_perm, omni_cfg, dprof, query=""):
            return [sp for sp in tool_specs if sp.domain == dom and (mode == "write" or sp.read_only)]

        def fake_chat_with_tools(prof, messages, tools, **kwargs):
            names = [t["function"]["name"] for t in tools]
            last_role = messages[-1]["role"]
            if "stock_query" in names:
                if last_role == "user":
                    return {"content": "", "tool_calls": [{"id": "c1", "name": "stock_query", "arguments": {"material": "可乐"}}]}
                return {"content": "可乐当前库存 6 瓶。", "tool_calls": []}
            if "month_stats" in names:
                if last_role == "user":
                    return {"content": "", "tool_calls": [{"id": "c2", "name": "month_stats", "arguments": {}}]}
                return {"content": "本月销售额 5200 元。", "tool_calls": []}
            if "draft_purchase_order" in names:
                if last_role == "user":
                    return {"content": "", "tool_calls": [{"id": "c3", "name": "draft_purchase_order", "arguments": {"supplier": "农夫山泉", "qty": 20}}]}
                return {"content": "已生成草稿，待人工确认后生效。", "tool_calls": []}
            return {"content": "done", "tool_calls": []}

        with mock.patch.object(cfgmod, "omni_config", return_value=cfg), \
             mock.patch.object(agentsmod, "_select_specs", side_effect=fake_select), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat_with_tools):
            res = agentsmod.run_omni_ask(
                "先查可乐库存和本月销售额，再给农夫山泉起草采购 20 瓶可乐",
                erp=erp, perm_ctx=perm, plan_override=plan_override,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["fsm_state"], "COMPLETED")
        self.assertEqual(len(res["actions"]), 1)
        tr = res["trace"]
        self.assertTrue(tr["trace_id"].startswith("tr_"))
        self.assertEqual(tr["fsm"]["state"], "COMPLETED")
        self.assertEqual(len(tr["spans"]), 3)
        self.assertEqual(len(tr["tool_calls"]), 3)
        # token 必须脱敏
        self.assertEqual(tr["verifications"][-1]["check"], "write_completion_claim")
        _trace_log("COMPLEX_DAG_FULL_TRACE", tr)

    def test_upstream_failure_short_circuits_downstream_write(self):
        erp = _dummy_erp()
        perm = _dummy_perm()
        cfg = _base_omni_cfg()
        write_called = {"n": 0}
        plan_override = {
            "steps": [
                {"step": 1, "domain": "inventory", "mode": "read", "goal": "查询当前可乐库存数量", "depends_on": []},
                {"step": 2, "domain": "purchase", "mode": "write", "goal": "根据库存起草采购订单", "depends_on": [1]},
            ]
        }

        ro_spec = mock.MagicMock(
            domain="inventory", domains=["inventory"], risk="L0", read_only=True, mutates=False,
            permission="", terminal=False, terminal_on_draft=False, internal=False, core=False,
            desc="查库存", args_hint="{}",
            args_schema={"type": "object", "properties": {}},
            compact_args_schema=lambda: {"type": "object", "properties": {}},
            handler=lambda a, c: (_ for _ in ()).throw(ConnectionError("HTTP 502 downstream down")),
        )
        ro_spec.name = "stock_query"
        wr_spec = mock.MagicMock(
            domain="purchase", domains=["purchase"], risk="L1", read_only=False, mutates=True,
            permission="", terminal=False, terminal_on_draft=True, internal=False, core=False,
            desc="写采购", args_hint="{}",
            args_schema={"type": "object", "properties": {}},
            compact_args_schema=lambda: {"type": "object", "properties": {}},
            handler=lambda a, c: write_called.__setitem__("n", write_called["n"] + 1) or ({"drafted": True}, "draft"),
        )
        wr_spec.name = "draft_po"

        def fake_select(dom, mode, *a, **kw):
            return [ro_spec] if dom == "inventory" else [wr_spec]

        with mock.patch.object(cfgmod, "omni_config", return_value=cfg), \
             mock.patch.object(agentsmod, "_select_specs", side_effect=fake_select), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=llmmod.LLMFastFailError("LLM_UPSTREAM_5XX", "upstream 502")):
            res = agentsmod.run_omni_ask(
                "先查库存再起草采购单", erp=erp, perm_ctx=perm, plan_override=plan_override,
            )

        self.assertEqual(write_called["n"], 0, "上游步骤失败时下游写步骤必须短路跳过")
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["fsm_state"], "FAILED")
        codes = [pf["error_code"] for pf in res["partial_failures"]]
        self.assertIn("UPSTREAM_FAILED", codes)
        blocked_spans = [sp for sp in res["trace"]["spans"] if sp.get("upstream_blocked")]
        self.assertEqual(len(blocked_spans), 1)
        _trace_log("UPSTREAM_SHORT_CIRCUIT_TRACE", res["trace"])

    def test_ping_pong_loop_detection_and_wall_timeout_degradation(self):
        # 1) A->B->A->B 乒乓循环检测：handler 仅实际执行各 1 次
        calls = {"a": 0, "b": 0}
        tools = {
            "tool_a": {
                "desc": "A", "read_only": True, "risk": "L0",
                "args_schema": {"type": "object", "properties": {"k": {"type": "string"}}},
                "run": lambda a: (calls.__setitem__("a", calls["a"] + 1) or ({"v": 1}, "A=1")),
            },
            "tool_b": {
                "desc": "B", "read_only": True, "risk": "L0",
                "args_schema": {"type": "object", "properties": {"k": {"type": "string"}}},
                "run": lambda a: (calls.__setitem__("b", calls["b"] + 1) or ({"v": 2}, "B=2")),
            },
        }
        ping_pong = [
            {"content": "", "tool_calls": [{"id": "1", "name": "tool_a", "arguments": {"k": "x"}}]},
            {"content": "", "tool_calls": [{"id": "2", "name": "tool_b", "arguments": {"k": "x"}}]},
            {"content": "", "tool_calls": [{"id": "3", "name": "tool_a", "arguments": {"k": "x"}}]},
            {"content": "", "tool_calls": [{"id": "4", "name": "tool_b", "arguments": {"k": "x"}}]},
            {"content": "A=1，B=2。", "tool_calls": []},
        ]
        with mock.patch.object(cfgmod, "omni_config", return_value=_base_omni_cfg()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=ping_pong):
            res_loop = agentmod.run_agent("查A与B", tools, native_tools="on", max_steps=6)
        self.assertTrue(res_loop["ok"])
        self.assertEqual(calls["a"], 1)
        self.assertEqual(calls["b"], 1)
        self.assertGreaterEqual(res_loop["meta"]["loop_breaks"], 2)

        # 2) 请求级墙钟超时触发降级收敛
        erp = _dummy_erp()
        perm = _dummy_perm()
        cfg = _base_omni_cfg(architecture="multi_agent", wall_timeout_single_s=0.18, tool_timeout_s=0.12, tool_max_retries=0)
        slow_n = {"i": 0}
        slow_spec = mock.MagicMock(
            domain="inventory", domains=["inventory"], risk="L0", read_only=True, mutates=False,
            permission="", terminal=False, terminal_on_draft=False, internal=False, core=False,
            desc="慢库存查询", args_hint="{}",
            args_schema={"type": "object", "properties": {"page": {"type": "integer"}}},
            compact_args_schema=lambda: {"type": "object", "properties": {"page": {"type": "integer"}}},
            handler=lambda a, c: (time.sleep(0.10) or {"stock": 1}, "ok"),
        )
        slow_spec.name = "stock_query"
        with mock.patch.object(cfgmod, "omni_config", return_value=cfg), \
             mock.patch.object(agentsmod, "_select_specs", return_value=[slow_spec]), \
             mock.patch.object(llmmod, "_chat_with_tools",
                               side_effect=lambda *a, **kw: (
                                   slow_n.__setitem__("i", slow_n["i"] + 1)
                                   or {"content": "", "tool_calls": [{"id": f"s{slow_n['i']}", "name": "stock_query", "arguments": {"page": slow_n["i"]}}]}
                               )):
            t0 = time.monotonic()
            res_wall = agentsmod.run_omni_ask("查库存情况", erp=erp, perm_ctx=perm)
            wall_elapsed = time.monotonic() - t0
        self.assertLess(wall_elapsed, 1.0)
        self.assertEqual(res_wall["fsm_state"], "DEGRADED")
        self.assertTrue(res_wall["meta"]["wall_timeout_hit"])
        _trace_log("WALL_TIMEOUT_DEGRADED", res_wall["trace"])

    def test_verification_gate_blocks_zero_obs_and_false_completion_and_ungrounded_dag(self):
        trace = rtmod.RunTrace(text="verify")
        # 1) 零观察编造数字拦截
        safe1, info1 = rtmod.verify_final_response(
            "本月总销售额为 998877 元。", goal="查本月销售额",
            steps=[], observations=[], trace=trace,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
        )
        self.assertFalse(info1["zero_obs_ok"])
        self.assertNotIn("998877", safe1)

        # 2) 未确认草稿却宣称已完成入库 -> 强制附加未确认标记
        safe2, info2 = rtmod.verify_final_response(
            "已成功为您完成采购入库操作。", goal="采购可乐",
            steps=[{"tool": "draft_purchase_order", "ok": True}],
            observations=[{"drafted": True}],
            has_pending_drafts=True, committed=False, trace=trace,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
        )
        self.assertTrue(info2["write_claim_rewritten"])
        self.assertIn("尚未写入 ERP 系统", safe2)

        # 3) v9 根因：有工具观察也必须逐数字接地；99999 非观察事实，应回退接地兜底句
        safe3, info3 = rtmod.verify_final_response(
            "可乐库存 99999 瓶。", goal="查可乐库存",
            steps=[{"tool": "stock_query", "ok": True, "note": "可乐当前库存 6 瓶"}],
            observations=[{"stock": 6}],
            fallback_notes=["可乐当前库存 6 瓶"], trace=trace,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
        )
        self.assertFalse(info3["grounded"])
        self.assertTrue(info3["grounding_fallback"])
        self.assertNotIn("99999", safe3)
        self.assertEqual(safe3, "可乐当前库存 6 瓶")

        # 4) 澄清追问（以 ？ 结尾）即便存在观察且无 fallback_notes 也必须原样保留，不得被默认摘要覆盖
        q_text = "请确认您要采购的供应商名称和数量，以及预计到货日期（可选）？"
        safe4, info4 = rtmod.verify_final_response(
            q_text, goal="帮我开一张采购订单买可口可乐 500ml",
            steps=[{"tool": "stock_query", "ok": True}],
            observations=[{"material": "可口可乐 500ml", "stock": 6}],
            is_dag=False, trace=trace,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
        )
        self.assertEqual(safe4, q_text)
        self.assertTrue(info4["grounded"])
        self.assertFalse(info4["grounding_fallback"])
        _trace_log("VERIFICATION_GATE", trace.to_dict()["verifications"])

    def test_schema_validator_strips_optional_nulls_but_blocks_required_nulls(self):
        schema = {
            "type": "object",
            "required": ["items"],
            "properties": {
                "party": {"type": "string"},
                "deposit": {"type": "number"},
                "items": {"type": "array", "items": {"type": "object"}},
            },
        }
        ok1, cleaned1, errs1 = rtmod.validate_tool_args(
            schema, {"party": None, "deposit": None, "items": [{"name": "可乐", "qty": 10}]},
        )
        self.assertTrue(ok1, f"可选 null 应当自动剥离放行: {errs1}")
        self.assertEqual(cleaned1, {"items": [{"name": "可乐", "qty": 10}]})

        ok2, cleaned2, errs2 = rtmod.validate_tool_args(
            schema, {"deposit": "", "items": [{"name": "可乐", "qty": 10}]},
        )
        self.assertTrue(ok2)
        self.assertNotIn("deposit", cleaned2)

        ok3, _, errs3 = rtmod.validate_tool_args(schema, {"party": "美宜佳", "items": None})
        self.assertFalse(ok3)
        self.assertTrue(any("items" in e for e in errs3))

    def test_nested_items_schema_aliases_and_failure_fallback_not_masked(self):
        from core.actions import bill as billact

        # 1) 嵌套 items Schema：支持可选 null 剥离，仍拦非法数字类型
        po_schema = {
            "type": "object",
            "required": ["items"],
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string"},
                            "qty": {"type": "number"},
                            "unit": {"type": "string"},
                            "price": {"type": "number"},
                        },
                    },
                }
            },
        }
        v_ok, v_clean, _ = rtmod.validate_tool_args(
            po_schema, {"items": [{"name": "维达抽纸", "qty": 30, "unit": None, "price": "42"}]},
        )
        self.assertTrue(v_ok)
        self.assertEqual(v_clean["items"][0], {"name": "维达抽纸", "qty": 30, "price": 42.0})
        v_bad, _, v_errs = rtmod.validate_tool_args(
            po_schema, {"items": [{"name": "维达抽纸", "qty": "abc"}]},
        )
        self.assertFalse(v_bad)
        self.assertTrue(any("qty" in e for e in v_errs))

        # 2) resolve_bill_create 规范化常见同义键（material / quantity / unit_price）
        erp = _dummy_erp()
        erp.default_depot_name.return_value = "总仓"
        erp.find_depot.return_value = ({"id": 1, "name": "总仓"}, "exact")
        erp.find_material.return_value = ({"id": 11, "name": "康师傅红烧牛肉面", "unit": "箱"}, "exact")
        erp.find_party.return_value = (None, "none")
        act = billact.resolve_bill_create(
            {"biz": "purchase_apply", "depot": "总仓",
             "items": [{"material": "康师傅红烧牛肉面", "quantity": 15, "unit": "箱", "unit_price": 38}]},
            erp=erp,
        )
        self.assertEqual(act.get("errors"), [])
        self.assertEqual(act["payload"]["items"][0]["name"], "康师傅红烧牛肉面")
        self.assertEqual(act["payload"]["items"][0]["qty"], 15.0)
        self.assertEqual(act["payload"]["items"][0]["price"], 38.0)

        # 3) 失败兜底句绝不能被 verifier 掩盖为「已完成查询与处理」
        fail_msg = "查询了 4 步但没有得到可用的数据，请稍后再试。"
        safe_f, info_f = rtmod.verify_final_response(
            fail_msg, goal="新建请购单", steps=[{"tool": "stock_query", "ok": True}],
            observations=[{"stock": 6}], is_dag=False,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
            trusted_text=True,      # 系统自己生成的失败文案：不得被数字接地改写
        )
        self.assertEqual(safe_f, fail_msg)
        self.assertTrue(info_f["grounded"])
        self.assertFalse(info_f["grounding_fallback"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--verbose-trace", action="store_true")
    _args, remaining = parser.parse_known_args()
    _VERBOSE_TRACE = bool(_args.verbose_trace)
    unittest.main(argv=[sys.argv[0]] + remaining, verbosity=2)
