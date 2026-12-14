#!/usr/bin/env python3
"""WP-4 / M4：DAG 波次并发、max_wave_parallel、写步骤后置契约与语义去重单测。"""
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


class _FakeErp(object):
    def materials(self):
        return []

    def suppliers(self, ptype=None):
        return []

    def depots(self):
        return []

    def accounts(self):
        return []


def _action_event(sk, token="tok"):
    act = {
        "id": "a1", "kind": "finance.create", "domain": "finance", "risk": "L1",
        "semantic_key": sk,
        "payload": {"ftype": "money_in", "party": "永辉超市", "amount": 100},
        "target": {"organ_id": 5},
    }
    return {"type": "action_draft", "payload": {"action_draft": act, "confirm_token": token}}


class TestWp4DagOrchestrator(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self.prof = {"model": "hy4flash", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2", "L3"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "planner": "llm", "plan_confirm": False, "native_tools": "off",
            "max_tools_injected": 16, "max_wave_parallel": 6,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def _override(self, steps):
        return {"steps": steps}

    def _run(self, text, override, fake_run, cfg_override=None, events=None):
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: dict(self.cfg, **(cfg_override or {}))), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake_run):
            return agentsmod.run_omni_ask(
                text, erp=_FakeErp(), perm_ctx=self.adm,
                plan_override=override, on_event=(events.append if events is not None else None),
            )

    def test_report_workflow_wave_concurrent_faster_than_serial(self):
        plan = self._override([
            {"step": 1, "domain": "report", "mode": "read",
             "goal": "查询本月销售毛利报表", "depends_on": []},
            {"step": 2, "domain": "workflow", "mode": "read",
             "goal": "查看待审核单据列表", "depends_on": []},
        ])

        def make_fake(state):
            def fake(goal, tools, **kw):
                with state["lock"]:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                time.sleep(0.16)
                with state["lock"]:
                    state["active"] -= 1
                return {
                    "ok": True, "answer": "查询完成。",
                    "steps": [{"step": 1, "tool": "ops_summary", "ok": True,
                               "note": "查询完成", "obs_index": 0}],
                    "observations": [{"ok": 1}],
                    "tokens": {"prompt": 10, "completion": 5, "estimated": False,
                               "prompt_static_est": 4, "prompt_dynamic_est": 6},
                    "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [3],
                             "deduped_count": 0},
                    "grounded": True,
                }
            return fake

        st_serial = {"lock": threading.Lock(), "active": 0, "max_active": 0}
        t0 = time.time()
        r_serial = self._run("报表和待审核列表", plan, make_fake(st_serial), cfg_override={"max_wave_parallel": 1})
        serial_s = time.time() - t0
        self.assertTrue(r_serial["ok"])
        self.assertEqual(st_serial["max_active"], 1, "max_wave_parallel=1 必须降级串行")

        st_par = {"lock": threading.Lock(), "active": 0, "max_active": 0}
        t0 = time.time()
        r_par = self._run("报表和待审核列表", plan, make_fake(st_par), cfg_override={"max_wave_parallel": 6})
        par_s = time.time() - t0
        self.assertTrue(r_par["ok"])
        self.assertGreaterEqual(st_par["max_active"], 2, "独立只读分支必须并发执行")
        self.assertLess(par_s, serial_s * 0.85, "并发波次耗时必须明显小于串行")

    def test_max_wave_parallel_cap_and_serial_degrade(self):
        self.assertEqual(agentsmod._wave_parallel_cap({}), 6)
        self.assertEqual(agentsmod._wave_parallel_cap({"max_wave_parallel": 99}), 12)
        self.assertEqual(agentsmod._wave_parallel_cap({"max_wave_parallel": 0}), 1)
        self.assertEqual(agentsmod._wave_parallel_cap({"max_wave_parallel": "bad"}), 6)

        plan = self._override([
            {"step": i, "domain": dom, "mode": "read",
             "goal": f"查询{dom}相关数据", "depends_on": []}
            for i, dom in enumerate(["report", "workflow", "master", "inventory"], 1)
        ])
        state = {"lock": threading.Lock(), "active": 0, "max_active": 0}

        def fake(goal, tools, **kw):
            with state["lock"]:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.05)
            with state["lock"]:
                state["active"] -= 1
            return {"ok": True, "answer": "完成。", "steps": [], "observations": [{"ok": 1}],
                    "tokens": {}, "meta": {}, "grounded": True}

        r = self._run("四个只读查询", plan, fake, cfg_override={"max_wave_parallel": 2})
        self.assertTrue(r["ok"])
        self.assertLessEqual(state["max_active"], 2, "并发数不得超过 max_wave_parallel")
        self.assertGreaterEqual(state["max_active"], 2)
        self.assertEqual(r["meta"]["max_wave_parallel"], 2)
        self.assertEqual(len(r["meta"]["waves"]), 1)

    def test_keyword_fallback_read_before_write_topology(self):
        plan = agentsmod.plan_task("查可乐仓库库存不足后向供应商下采购订单 100 瓶")
        self.assertEqual(plan["domains"], ["inventory", "purchase"])
        self.assertEqual(plan["steps"][0]["domain"], "inventory")
        self.assertEqual(plan["steps"][0]["mode"], "read")
        self.assertEqual(plan["steps"][1]["domain"], "purchase")
        self.assertEqual(plan["steps"][1]["mode"], "write")
        self.assertIn(1, plan["steps"][1]["depends_on"])

        plan2 = agentsmod.plan_task("查本月销售毛利报表并审核待审单据 XSCK001")
        read_steps = {s["step"] for s in plan2["steps"] if s["mode"] == "read"}
        for s in plan2["steps"]:
            if s["mode"] == "write":
                self.assertTrue(set(s["depends_on"]) <= read_steps)
                self.assertTrue(all(d < s["step"] for d in s["depends_on"]))

    def test_negative_optional_condition_skips_write_without_draft(self):
        plan = self._override([
            {"step": 1, "domain": "inventory", "mode": "read",
             "goal": "查询可乐当前库存数量", "depends_on": []},
            {"step": 2, "domain": "purchase", "mode": "write",
             "goal": "若库存不足则起草可乐采购订单", "depends_on": [1],
             "optional_condition": "仅当库存低于 10 瓶时执行"},
        ])
        calls = []

        def fake(goal, tools, **kw):
            calls.append(goal)
            if len(calls) == 1:
                return {
                    "ok": True, "answer": "可乐库存 61 瓶。",
                    "steps": [{"step": 1, "tool": "stock_query", "ok": True,
                               "note": "可乐库存 61 瓶", "obs_index": 0}],
                    "observations": [{"stock": 61, "material": "可乐"}],
                    "tokens": {"prompt": 10, "completion": 5},
                    "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [1]},
                    "grounded": True,
                }
            raise AssertionError("阴性条件满足时不得执行采购写步骤")

        res = self._run("查可乐库存，低于 10 瓶才补货", plan, fake)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1, "条件未满足应跳过写步骤，不误起草")
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["drafts"], [])
        self.assertEqual(res["partial_failures"], [])
        self.assertIn("跳过", res["answer"])

    def test_positive_optional_condition_executes_write(self):
        plan = self._override([
            {"step": 1, "domain": "inventory", "mode": "read",
             "goal": "查询可乐当前库存数量", "depends_on": []},
            {"step": 2, "domain": "purchase", "mode": "write",
             "goal": "若库存不足则起草可乐采购订单", "depends_on": [1],
             "optional_condition": "仅当库存低于 10 瓶时执行"},
        ])
        calls = []

        def fake(goal, tools, **kw):
            calls.append(goal)
            if len(calls) == 1:
                return {
                    "ok": True, "answer": "可乐库存 5 瓶。",
                    "steps": [{"step": 1, "tool": "stock_query", "ok": True,
                               "note": "可乐库存 5 瓶", "obs_index": 0}],
                    "observations": [{"stock": 5, "material": "可乐"}],
                    "tokens": {"prompt": 10, "completion": 5},
                    "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [1]},
                    "grounded": True,
                }
            ev = kw.get("on_event")
            if ev:
                ev(_action_event("finance.create:money_in:永辉:2026-12-14:100:"))
            return {
                "ok": True, "answer": "已生成采购订单草稿。",
                "steps": [{"step": 1, "tool": "draft_purchase_order", "ok": True,
                           "note": "已生成采购订单草稿", "obs_index": 0}],
                "observations": [{"drafted": True}],
                "tokens": {"prompt": 10, "completion": 5},
                "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [1]},
                "grounded": True,
            }

        res = self._run("查可乐库存，低于 10 瓶才补货", plan, fake)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(res["actions"]), 1)

    def test_write_step_without_optional_condition_retries_one_turn(self):
        plan = self._override([
            {"step": 1, "domain": "finance", "mode": "write",
             "goal": "为永辉超市起草 100 元收款单", "depends_on": []},
        ])
        calls = []

        def fake(goal, tools, **kw):
            calls.append({"goal": goal, "max_steps": kw.get("max_steps")})
            if len(calls) == 1:
                return {"ok": True, "answer": "还没有起草。", "steps": [],
                        "observations": [], "tokens": {"prompt": 5, "completion": 2},
                        "meta": {"llm_calls": 1}, "grounded": True}
            ev = kw.get("on_event")
            if ev:
                ev(_action_event("finance.create:money_in:永辉:2026-12-14:100:"))
            return {"ok": True, "answer": "已起草 100 元收款单。",
                    "steps": [{"step": 1, "tool": "draft_finance", "ok": True,
                               "note": "已起草 100 元收款单", "obs_index": 0}],
                    "observations": [{"drafted": True}],
                    "tokens": {"prompt": 6, "completion": 3},
                    "meta": {"llm_calls": 1}, "grounded": True}

        res = self._run("给永辉超市起草 100 元收款单", plan, fake)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 2, "无 optional_condition 阻断时必须补 1 步收口")
        self.assertEqual(calls[1]["max_steps"], 1)
        self.assertEqual(len(res["actions"]), 1)
        self.assertEqual(res["partial_failures"], [])

    def test_write_step_still_incomplete_after_one_retry_reports_partial_failure(self):
        plan = self._override([
            {"step": 1, "domain": "finance", "mode": "write",
             "goal": "为永辉超市起草收款单", "depends_on": []},
        ])
        calls = []

        def fake(goal, tools, **kw):
            calls.append(goal)
            return {"ok": True, "answer": "缺少金额。", "steps": [], "observations": [],
                    "tokens": {}, "meta": {"llm_calls": 1}, "grounded": True}

        res = self._run("给永辉超市收一笔钱", plan, fake)
        self.assertEqual(len(calls), 2, "最多只补 1 步收口，不得死循环")
        self.assertTrue(res["partial_failures"])
        self.assertEqual(res["partial_failures"][0]["error_code"], "STEP_INCOMPLETE")

    def test_partial_failure_branch_keeps_other_branch_draft(self):
        plan = self._override([
            {"step": 1, "domain": "report", "mode": "read",
             "goal": "查询本月毛利报表", "depends_on": []},
            {"step": 2, "domain": "workflow", "mode": "write",
             "goal": "为永辉超市起草收款单", "depends_on": []},
        ])

        def fake(goal, tools, **kw):
            if "毛利" in goal:
                raise RuntimeError("报表网关超时")
            ev = kw.get("on_event")
            if ev:
                ev(_action_event("finance.create:money_in:永辉:2026-12-14:100:"))
            return {"ok": True, "answer": "已生成收款单草稿。",
                    "steps": [{"step": 1, "tool": "draft_finance", "ok": True,
                               "note": "已生成收款单草稿", "obs_index": 0}],
                    "observations": [{"drafted": True}], "tokens": {"prompt": 5, "completion": 2},
                    "meta": {"llm_calls": 1}, "grounded": True}

        res = self._run("查毛利并起草收款单", plan, fake)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["actions"]), 1, "失败分支不得抹掉另一分支已产出草稿")
        self.assertEqual(len(res["partial_failures"]), 1)
        self.assertEqual(res["partial_failures"][0]["step"], 1)

    def test_cross_step_semantic_dedup_respects_date_and_price(self):
        base = {
            "id": "1", "kind": "bill.create", "risk": "L1",
            "target": {"organ_id": 5, "depot_id": 1},
            "payload": {"biz": "purchase_in", "party": "永辉超市",
                        "oper_time": "2026-12-13 10:00:00", "remark": "A",
                        "items": [{"name": "可乐", "qty": 10, "unit": "瓶", "price": 24}]},
        }
        same_remark_changed = json.loads(json.dumps(base))
        same_remark_changed["id"] = "2"
        same_remark_changed["payload"]["remark"] = "模型微调了备注"
        next_day = json.loads(json.dumps(base))
        next_day["id"] = "3"
        next_day["payload"]["oper_time"] = "2026-12-14 10:00:00"
        price_changed = json.loads(json.dumps(base))
        price_changed["id"] = "4"
        price_changed["payload"]["items"][0]["price"] = 25

        _, dedup, warns = agentsmod._dedup_drafts_and_actions([], [
            {"action_draft": base},
            {"action_draft": same_remark_changed},
            {"action_draft": next_day},
            {"action_draft": price_changed},
        ])
        self.assertEqual(len(dedup), 3, "只合并同日期同单价的重复草稿，不误吞不同日期/单价多单")
        self.assertTrue(any("重复操作草稿" in w for w in warns))

        f1 = {"id": "f1", "kind": "finance.create", "risk": "L1",
              "target": {"organ_id": 5},
              "payload": {"ftype": "money_in", "party": "永辉超市",
                          "bill_time": "2026-12-14 09:00:00", "amount": 100}}
        f2 = json.loads(json.dumps(f1))
        f2["id"] = "f2"
        f2["payload"]["amount"] = 200
        _, dedup_fin, _ = agentsmod._dedup_drafts_and_actions([], [
            {"action_draft": f1}, {"action_draft": f2},
        ])
        self.assertEqual(len(dedup_fin), 2, "不同金额的财务单不得被误去重")

    def test_meta_contains_observability_fields(self):
        plan = self._override([
            {"step": 1, "domain": "report", "mode": "read",
             "goal": "查询本月销售报表", "depends_on": []},
        ])

        def fake(goal, tools, **kw):
            return {"ok": True, "answer": "完成。", "steps": [], "observations": [{"ok": 1}],
                    "tokens": {"prompt": 8, "completion": 3, "estimated": False,
                               "prompt_static_est": 2, "prompt_dynamic_est": 6},
                    "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [2]},
                    "grounded": True}

        res = self._run("查报表", plan, fake)
        meta = res["meta"]
        for k in ("mode", "router_ms", "planner_ms", "steps_ms", "tools_injected",
                  "llm_calls", "empty_retries", "ttfb_ms", "deduped_count"):
            self.assertIn(k, meta)
        self.assertEqual(meta["mode"], "dag")
        self.assertIn("prompt_static_est", res["tokens"])
        self.assertIn("prompt_dynamic_est", res["tokens"])

    def test_dag_clarification_is_returned_and_materialized_as_slot(self):
        plan = self._override([
            {"step": 1, "domain": "finance", "mode": "write",
             "goal": "为永辉超市起草收款单", "depends_on": []},
        ])
        clar = {
            "status": "needs_clarification", "id": "", "kind": "finance.create",
            "domain": "finance", "risk": "L1", "title": "请补充金额",
            "question": "请提供收款金额", "summary": "请提供收款金额",
            "missing_fields": [{"field": "amount", "label": "金额"}],
            "candidates": [], "suggestions": [], "partial_payload": {},
            "confirm_token": "",
        }

        def fake(goal, tools, **kw):
            ev = kw.get("on_event")
            if ev:
                ev({"type": "clarification", "tool": "draft_finance", "payload": clar})
            return {"ok": True, "answer": "请提供收款金额。", "steps": [],
                    "observations": [], "clarifications": [clar],
                    "tokens": {"prompt": 5, "completion": 2},
                    "meta": {"llm_calls": 1}, "grounded": True}

        res = self._run("给永辉超市收一笔钱", plan, fake)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["clarifications"]), 1)
        self.assertEqual(res["clarifications"][0]["confirm_token"], "")
        self.assertEqual(len(res["action_slots"]), 1)
        self.assertEqual(res["action_slots"][0]["status"], "clarifying")
        self.assertEqual(res["action_slots"][0]["clarification"]["question"], "请提供收款金额")


if __name__ == "__main__":
    unittest.main()


class TestWp4EscalationToDag(unittest.TestCase):
    """M3/M4 集成：Mode A 逃生后重路由为 DAG，已验证事实仍进入下游黑板。"""

    def setUp(self):
        toolsmod.ensure_loaded()
        self.prof = {"model": "hy4flash", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.cfg = {
            "enabled": True, "write_levels": ["L1", "L2", "L3"], "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "planner": "llm", "plan_confirm": False, "native_tools": "off",
            "max_tools_injected": 16, "max_wave_parallel": 6,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def test_escalation_to_dag_keeps_verified_facts_in_blackboard(self):
        plan_json = json.dumps({"steps": [
            {"step": 1, "domain": "finance", "mode": "read",
             "goal": "查询永辉超市当前欠款", "depends_on": []},
            {"step": 2, "domain": "workflow", "mode": "read",
             "goal": "查看待审核单据列表", "depends_on": [1]},
        ]}, ensure_ascii=False)
        calls = []
        seen_ctx = []

        def fake_run_agent(goal, tools, **kw):
            calls.append(goal)
            if len(calls) == 1:
                return {
                    "ok": True, "answer": "当前域无法处理。",
                    "steps": [{"step": 1, "tool": "escalate_routing", "ok": True,
                               "note": "触发重路由"}],
                    "observations": [{"bill_number": "00000001203", "amount": 1664}],
                    "tokens": {"prompt": 10, "completion": 5},
                    "meta": {"llm_calls": 1},
                    "escalate_routing": {
                        "signal": "escalate_routing", "reason": "需财务与流程域",
                        "suggested_domains": ["finance", "workflow"],
                    },
                    "grounded": True,
                }
            seen_ctx.append(kw.get("context_block") or "")
            return {
                "ok": True, "answer": "查询完成。",
                "steps": [{"step": 1, "tool": "debts", "ok": True,
                           "note": "查询完成", "obs_index": 0}],
                "observations": [{"party": "永辉超市", "unpaid": 1664}],
                "tokens": {"prompt": 8, "completion": 4},
                "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [1]},
                "grounded": True,
            }

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake_run_agent), \
             mock.patch("core.llm._chat", return_value=plan_json) as m_chat:
            res = agentsmod.run_omni_ask("查一下库存", erp=_FakeErp(), perm_ctx=self.adm)

        self.assertTrue(res["ok"])
        self.assertEqual(m_chat.call_count, 1, "逃生重路由只允许 1 次 LLM 调用")
        self.assertEqual(res["meta"]["mode"], "dag")
        self.assertEqual(res["meta"].get("escalated_from"), "inventory")
        self.assertEqual(len(res["meta"].get("escalations") or []), 1)
        self.assertTrue(any("00000001203" in c or "1664" in c for c in seen_ctx),
                        "逃生前的已查证事实必须通过黑板进入下游上下文")
