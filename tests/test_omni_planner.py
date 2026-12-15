#!/usr/bin/env python3
"""Omni Supervisor 规划器、领域写工具边界、结构化前序事实、汇总去重、计划编辑与关键词校准单测（WP-B）。"""
import json
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core import ask as askmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import llm as llmmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402
from core.agents import planner as plannermod  # noqa: E402
from core.agents.profiles import DOMAIN_PROFILES  # noqa: E402


class _FakeErp(object):
    def materials(self):
        return []

    def suppliers(self, ptype=None):
        return []

    def depots(self):
        return []

    def accounts(self):
        return []


class TestOmniPlannerAndSupervisor(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self.prof = {"model": "mock-llm", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.omni_cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory", "finance", "master", "report", "workflow"],
            "planner": "llm",
            "plan_confirm": False,
            "max_tools_injected": 16,
            "native_tools": "off",
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    # ---- B1: 模型规划与校验兜底 ----
    def test_llm_plan_valid_adopted(self):
        valid_json = json.dumps({
            "steps": [
                {"step": 1, "domain": "sales", "goal": "查询永辉超市当前销售欠款金额", "depends_on": [], "needs": []},
                {"step": 2, "domain": "finance", "goal": "为永辉超市起草 100 元收款单草稿", "depends_on": [1], "needs": ["永辉超市应收金额"]},
            ]
        }, ensure_ascii=False)
        with mock.patch.object(llmmod, "_chat", return_value=valid_json) as m_chat:
            pl = plannermod.make_plan("先查永辉超市销售欠款再生成 100 元收款单", self.prof, self.omni_cfg)
        self.assertEqual(m_chat.call_count, 1)
        self.assertIsNotNone(pl)
        self.assertEqual(pl["source"], "llm")
        self.assertEqual(len(pl["steps"]), 2)
        self.assertEqual(pl["steps"][0]["domain"], "sales")
        self.assertEqual(pl["steps"][1]["depends_on"], [1])

    def test_planner_prompt_includes_registry_capability_catalog(self):
        """规划 prompt 的工具目录由注册表自动生成，补货/低库存查询能直接看到确定性工具。"""
        seen = {}

        def fake_chat(prof, msgs, **kw):
            seen["prompt"] = msgs[0]["content"]
            return json.dumps({"steps": [
                {"step": 1, "domain": "inventory", "mode": "read",
                 "goal": "排查低于安全库存和负库存商品并汇总库存总货值", "depends_on": []},
                {"step": 2, "domain": "purchase", "mode": "read",
                 "goal": "按近30天销量计算建议补货量", "depends_on": []},
            ]}, ensure_ascii=False)

        with mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            pl = plannermod.plan_with_llm(
                "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量，并汇总当前库存总货值",
                self.prof, hint_domains=["inventory", "purchase"])
        self.assertIsNotNone(pl)
        prompt = seen["prompt"]
        self.assertIn("procurement_suggest", prompt)
        self.assertIn("low_stock", prompt)
        self.assertIn("stock_value", prompt)
        self.assertIn("depends_on 必须留空", prompt)
        self.assertEqual([s["mode"] for s in pl["steps"]], ["read", "read"])
        self.assertEqual([s["depends_on"] for s in pl["steps"]], [[], []])

    def test_keyword_plan_restock_query_uses_parallel_read_steps(self):
        """关键词兜底：补货量是采购域只读确定性能力，不得误判为 write，也不串行依赖。"""
        pl = plannermod.make_plan(
            "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量，并汇总当前库存总货值",
            self.prof, dict(self.omni_cfg, planner="keyword"))
        self.assertIsNotNone(pl)
        self.assertEqual(pl["domains"], ["inventory", "purchase"])
        self.assertTrue(all(s["mode"] == "read" for s in pl["steps"]))
        self.assertEqual([s["depends_on"] for s in pl["steps"]], [[], []])

    def test_llm_plan_invalid_cases_fallback_to_keyword(self):
        bad_payloads = [
            "NOT JSON AT ALL",
            json.dumps({"steps": [{"step": i, "domain": "finance", "goal": f"步骤目标{i}号", "depends_on": []} for i in range(1, 6)]}),  # >4 steps
            json.dumps({"steps": [{"step": 1, "domain": "unknown_dom", "goal": "查询一些内容", "depends_on": []}]}),  # bad domain
            json.dumps({"steps": [
                {"step": 1, "domain": "sales", "goal": "查询永辉超市销售欠款", "depends_on": [2]},  # forward ref
                {"step": 2, "domain": "finance", "goal": "生成收款单草稿一百元", "depends_on": [1]},
            ]}),
        ]
        for raw in bad_payloads:
            with mock.patch.object(llmmod, "_chat", return_value=raw):
                pl = plannermod.make_plan("先查永辉超市销售欠款再生成 100 元收款单", self.prof, self.omni_cfg)
            self.assertIsNotNone(pl)
            self.assertEqual(pl["source"], "keyword_fallback")

    def test_single_domain_without_conjunction_skips_llm(self):
        with mock.patch.object(llmmod, "_chat", side_effect=AssertionError("should not call LLM")):
            pl = plannermod.make_plan("可乐还有多少库存", self.prof, self.omni_cfg)
        self.assertIsNone(pl)

    def test_keyword_planner_mode_never_calls_llm(self):
        cfg = dict(self.omni_cfg, planner="keyword")
        with mock.patch.object(llmmod, "_chat", side_effect=AssertionError("should not call LLM")):
            pl = plannermod.make_plan("先查永辉超市销售欠款再生成 100 元收款单", self.prof, cfg)
        self.assertIsNotNone(pl)
        self.assertEqual(pl["source"], "keyword")

    # ---- B2: 子 Agent 专属写工具边界 ----
    def test_domain_write_tool_boundaries_enforced(self):
        fin_specs = agentsmod._filter_domain_specs(
            toolsmod.REGISTRY.route("帮我给永辉超市收款并下采购订单", perm_ctx=self.adm, omni_cfg=self.omni_cfg, domains=DOMAIN_PROFILES["finance"]["domains"]),
            DOMAIN_PROFILES["finance"],
        )
        fin_names = {s.name for s in fin_specs}
        self.assertNotIn("draft_purchase_order", fin_names)
        self.assertNotIn("draft_sales_order", fin_names)

        pur_specs = agentsmod._filter_domain_specs(
            toolsmod.REGISTRY.route("采购订单和财务收款", perm_ctx=self.adm, omni_cfg=self.omni_cfg, domains=DOMAIN_PROFILES["purchase"]["domains"]),
            DOMAIN_PROFILES["purchase"],
        )
        pur_names = {s.name for s in pur_specs}
        self.assertNotIn("draft_finance", pur_names)
        self.assertNotIn("draft_finance_update", pur_names)

    # ---- B3 & B4: 结构化前序事实 + 句子/草稿去重 + 接地 ----
    def test_supervisor_dedups_sentences_and_drafts_and_passes_prior_facts(self):
        plan_json = json.dumps({
            "steps": [
                {"step": 1, "domain": "sales", "goal": "查询永辉超市欠款金额", "depends_on": [], "needs": []},
                {"step": 2, "domain": "finance", "goal": "起草永辉超市100元收款单", "depends_on": [1], "needs": ["欠款金额"]},
            ]
        }, ensure_ascii=False)
        dup_action = {
            "action_draft": {"id": "aaa", "kind": "finance.create", "risk": "L1", "payload": {"ftype": "money_in", "amount": 100}},
            "confirm_token": "tok1",
        }
        dup_action_2 = {
            "action_draft": {"id": "bbb", "kind": "finance.create", "risk": "L1", "payload": {"ftype": "money_in", "amount": 100}},
            "confirm_token": "tok2",
        }
        seen_ctxs = []

        def fake_run_agent(goal, tools, **kw):
            seen_ctxs.append(kw.get("context_block") or "")
            on_ev = kw.get("on_event")
            if len(seen_ctxs) == 1:
                if on_ev:
                    on_ev({"type": "action_draft", "payload": dup_action})
                return {
                    "ok": True,
                    "answer": "永辉超市当前应收欠款 1664 元。",
                    "steps": [{"tool": "debts", "ok": True, "note": "永辉超市应收欠款 1664 元"}],
                    "observations": [{"party": "永辉超市", "unpaid": 1664}],
                    "tokens": {"prompt": 100, "completion": 50},
                    "grounded": True,
                }
            if on_ev:
                on_ev({"type": "action_draft", "payload": dup_action_2})
            return {
                "ok": True,
                "answer": "永辉超市当前应收欠款 1664 元。已起草 100 元收款单草稿。",
                "steps": [{"tool": "draft_finance", "ok": True, "note": "已起草 100 元收款单"}],
                "observations": [{"amount": 100}],
                "tokens": {"prompt": 100, "completion": 50},
                "grounded": False,  # 单步看 1664 未接地，但结合前序 prior_obs 应判定为接地！
            }

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.omni_cfg), \
             mock.patch.object(askmod, "_context", lambda erp: "BASE"), \
             mock.patch.object(llmmod, "_chat", return_value=plan_json), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake_run_agent):
            res = agentsmod.run_omni_ask("先查永辉超市销售欠款再生成 100 元收款单", erp=_FakeErp(), perm_ctx=self.adm)

        self.assertTrue(res["ok"])
        # 第二步上下文注入了结构化前序事实与业务规则
        self.assertIn("永辉超市应收欠款 1664 元", seen_ctxs[1])
        self.assertIn("# 你的职责", seen_ctxs[1])
        # 相同草稿自动去重为 1 份，并在 warnings 提示
        self.assertEqual(len(res["actions"]), 1)
        self.assertTrue(any("重复" in w for w in res.get("warnings") or []))
        # 相同句子只出现一次
        self.assertEqual(res["answer"].count("永辉超市当前应收欠款 1664 元。"), 1)
        # 结合前序观察的 1664，整体应接地为 True
        self.assertTrue(res["grounded"])

    # ---- B5: plan_confirm 与 plan_override ----
    def test_plan_confirm_and_plan_override(self):
        cfg_confirm = dict(self.omni_cfg, plan_confirm=True, planner="keyword")
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: cfg_confirm), \
             mock.patch.object(agentmod, "run_agent", side_effect=AssertionError("must not call sub-agent")):
            r_conf = agentsmod.run_omni_ask("先查永辉超市销售欠款再生成 100 元收款单", erp=_FakeErp(), perm_ctx=self.adm)
        self.assertTrue(r_conf["ok"])
        self.assertTrue(r_conf.get("need_plan_confirm"))
        self.assertTrue(r_conf["plan"]["steps"])

        # 非法 plan_override 直接报错，0 次子 Agent 调用
        bad_override = {"steps": [{"step": 1, "domain": "bogus", "goal": "坏目标"}]}
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: cfg_confirm), \
             mock.patch.object(agentmod, "run_agent", side_effect=AssertionError("must not call sub-agent")):
            r_bad = agentsmod.run_omni_ask("测试", erp=_FakeErp(), perm_ctx=self.adm, plan_override=bad_override)
        self.assertFalse(r_bad["ok"])

        # 合法 plan_override 直接按覆盖计划执行
        good_override = {"steps": [
            {"step": 1, "domain": "finance", "goal": "查询永辉超市欠款余额", "depends_on": []},
            {"step": 2, "domain": "workflow", "goal": "查看待审核单据列表", "depends_on": [1]},
        ]}
        called = []

        def fake_sub(goal, tools, **kw):
            called.append(goal)
            return {"ok": True, "answer": "完成 1 步。", "steps": [{"tool": "debts", "ok": True, "note": "1"}],
                    "observations": [{"n": 1}], "tokens": {"prompt": 10, "completion": 10}, "grounded": True}

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: cfg_confirm), \
             mock.patch.object(askmod, "_context", lambda erp: "BASE"), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake_sub):
            r_ok = agentsmod.run_omni_ask("测试", erp=_FakeErp(), perm_ctx=self.adm, plan_override=good_override)
        self.assertTrue(r_ok["ok"])
        self.assertEqual(len(called), 2)
        self.assertIn("查询永辉超市欠款余额", called[0])

    # ---- B6: 关键词分域离线校准 ----
    def test_keyword_domain_calibration(self):
        v3_path = os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl")
        multi_path = os.path.join(REPO_ROOT, "eval", "multi_domain_cases.jsonl")
        with open(v3_path, encoding="utf-8") as f:
            v3 = [json.loads(ln) for ln in f if ln.strip() and not ln.strip().startswith('{"_comment"')]
        with open(multi_path, encoding="utf-8") as f:
            multi = [json.loads(ln) for ln in f if ln.strip() and not ln.strip().startswith('{"_comment"')]

        fp = [r["id"] for r in v3 if agentsmod.plan_task(r["text"]) is not None]
        fp_rate = len(fp) / len(v3)
        self.assertLessEqual(fp_rate, 0.05, f"Single-domain false positive rate too high: {len(fp)}/{len(v3)} ({fp})")

        hits = sum(
            1 for r in multi
            if all(d in agentsmod.detect_domains(r["text"]) for d in r["expect_domains"])
        )
        cov = hits / len(multi)
        self.assertGreaterEqual(cov, 0.90, f"Multi-domain coverage too low: {hits}/{len(multi)}")


if __name__ == "__main__":
    unittest.main()


class _DualIdentityErp(_FakeErp):
    def suppliers(self, ptype=None):
        if ptype == "供应商":
            return [{"id": 1, "supplier": "永辉超市"}]
        if ptype == "客户":
            return [{"id": 2, "supplier": "永辉超市"}]
        return []


class TestWp4M1Router(unittest.TestCase):
    """WP-4 / M1：Abstain-First 快速分类、4 级修订定址、合并式单次规划与逃生重路由。"""

    def setUp(self):
        toolsmod.ensure_loaded()
        self.prof = {"model": "hy4flash", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2", "L3"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "planner": "llm",
            "plan_confirm": False,
            "native_tools": "off",
            "max_tools_injected": 16,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def test_high_confidence_single_domain_zero_llm(self):
        from core.agents import router
        with mock.patch.object(llmmod, "_chat", side_effect=AssertionError("fast route must not call LLM")):
            dec = router.route_request("可乐还有多少库存", prof=self.prof, omni_cfg=self.cfg,
                                       perm_ctx=self.adm)
        self.assertEqual(dec.mode, "single")
        self.assertEqual(dec.domain, "inventory")
        self.assertEqual(dec.source, "fast_rule")
        self.assertFalse(getattr(dec, "llm_used", False))

    def test_dual_identity_and_ambiguous_return_abstain_to_llm(self):
        from core.agents import router
        fast = router.classify_fast("永辉超市欠款多少", erp=_DualIdentityErp(), perm_ctx=self.adm)
        self.assertTrue(fast["abstain"])
        self.assertIn("dual_identity", fast["reason"])
        fast2 = router.classify_fast("帮我退货", perm_ctx=self.adm)
        self.assertTrue(fast2["abstain"])
        self.assertIn("ambiguous_word", fast2["reason"])

        plan_json = json.dumps({"steps": [{
            "step": 1, "domain": "finance", "mode": "read",
            "goal": "查询永辉超市当前欠款", "depends_on": [], "needs": [],
        }]}, ensure_ascii=False)
        with mock.patch.object(llmmod, "_chat", return_value=plan_json) as m_chat:
            dec = router.route_request("永辉超市欠款多少", prof=self.prof,
                                       erp=_DualIdentityErp(), omni_cfg=self.cfg,
                                       perm_ctx=self.adm)
        self.assertEqual(m_chat.call_count, 1, "双身份必须弃权并交 LLM 合并路由")
        self.assertEqual(dec.mode, "single")
        self.assertEqual(dec.domain, "finance")
        self.assertEqual(dec.source, "llm_planner")

    def test_revision_four_level_addressing_and_ambiguity_clarification(self):
        from core.agents import router
        bill0 = {
            "slot_index": 0, "kind": "bill.create", "domain": "purchase", "status": "draft",
            "action_draft": {"kind": "bill.create", "domain": "purchase", "title": "采购单A",
                             "payload": {"biz": "purchase_in", "items": [{"name": "可乐", "qty": 10, "price": 2}]}},
        }
        fin1 = {
            "slot_index": 1, "kind": "finance.create", "domain": "finance", "status": "draft",
            "action_draft": {"kind": "finance.create", "domain": "finance", "title": "收款单B",
                             "payload": {"ftype": "money_in", "party": "永辉超市", "amount": 100}},
        }
        slots = [bill0, fin1]
        r1 = router.resolve_revision_target("把第一张数量改成 80", slots)
        self.assertTrue(r1["is_revision"])
        self.assertEqual(r1["level"], 1)
        self.assertEqual(r1["target_slot_index"], 0)
        self.assertIsNone(r1["clarification"])

        r2 = router.resolve_revision_target("把金额改成 200", slots)
        self.assertEqual(r2["level"], 2)
        self.assertEqual(r2["target_slot_index"], 1)

        r3 = router.resolve_revision_target("把那张改一下", [bill0])
        self.assertEqual(r3["level"], 3)
        self.assertEqual(r3["target_slot_index"], 0)

        bill2 = dict(bill0, slot_index=2, action_draft=dict(bill0["action_draft"], title="采购单C"))
        r4 = router.resolve_revision_target("把数量改成 80", [bill0, bill2])
        self.assertTrue(r4["is_revision"])
        self.assertEqual(r4["level"], 4)
        self.assertIsNone(r4["target_slot_index"])
        clar = r4["clarification"]
        self.assertEqual(clar["status"], "needs_clarification")
        self.assertEqual(clar.get("confirm_token"), "")
        self.assertEqual(len(clar["candidates"]), 2)
        self.assertTrue(clar["question"])

    def test_merged_planner_uses_1200_tokens_30s_wall_no_extra_thread(self):
        from core.agents import planner as plannermod
        seen = {}
        main_ident = __import__("threading").get_ident()

        def fake_chat(prof, messages, **kw):
            seen["thread"] = __import__("threading").get_ident()
            seen["kw"] = kw
            seen["prof"] = prof
            return json.dumps({"steps": [{
                "step": 1, "domain": "inventory", "mode": "read",
                "goal": "查询可乐当前库存", "depends_on": [], "needs": [],
            }]}, ensure_ascii=False)

        with mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            plan = plannermod.plan_with_llm("可乐还有多少库存", self.prof)
        self.assertIsNotNone(plan)
        self.assertEqual(seen["kw"].get("decision_max_tokens"), 1200)
        self.assertEqual(seen["kw"].get("purpose"), "omni_plan")
        self.assertEqual(float(seen["prof"].get("wall_timeout")), 30.0)
        self.assertEqual(seen["thread"], main_ident, "合并规划必须同步调用 llm._chat，禁止另起挂死线程")

    def test_mode_a_escalate_routing_reroutes_at_most_once(self):
        calls = []

        def fake_run_agent(goal, tools, **kw):
            calls.append(set(tools.keys()))
            if len(calls) == 1:
                return {
                    "ok": True,
                    "answer": "当前域无法处理",
                    "steps": [{"step": 1, "tool": "escalate_routing", "ok": True,
                               "note": "触发单域逃生重路由：需要财务域"}],
                    "observations": [{"escalated": True, "reason": "需要财务域"}],
                    "tokens": {"prompt": 10, "completion": 5},
                    "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [1]},
                    "grounded": True,
                    "escalate_routing": {
                        "signal": "escalate_routing",
                        "reason": "需要财务域",
                        "suggested_domains": ["finance"],
                    },
                }
            return {
                "ok": True,
                "answer": "永辉超市欠款 100 元。",
                "steps": [{"step": 1, "tool": "debts", "ok": True, "note": "永辉超市欠款 100 元"}],
                "observations": [{"party": "永辉超市", "debt": 100}],
                "tokens": {"prompt": 20, "completion": 10},
                "meta": {"llm_calls": 1, "empty_retries": 0, "ttfb_ms": [2]},
                "grounded": True,
            }

        plan_json = json.dumps({"steps": [{
            "step": 1, "domain": "finance", "mode": "read",
            "goal": "查询永辉超市欠款", "depends_on": [], "needs": [],
        }]}, ensure_ascii=False)
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(llmmod, "_chat", return_value=plan_json) as m_chat, \
             mock.patch.object(agentmod, "run_agent", side_effect=fake_run_agent):
            res = agentsmod.run_omni_ask("帮我查一下库存", erp=_FakeErp(), perm_ctx=self.adm)

        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 2, "错域后必须且只能重路由一次")
        self.assertIn("debts", calls[1])
        self.assertIn("escalate_routing", calls[0])
        self.assertIn("escalate_routing", calls[1], "Mode A 必须自动挂载逃生元工具")
        self.assertEqual(m_chat.call_count, 1)
        self.assertEqual(len(res["meta"].get("escalations") or []), 1)
        self.assertEqual(res["meta"].get("escalated_from"), "inventory")


class TestWp4M2Profiles(unittest.TestCase):
    """WP-4 / M2：profiles 对齐 ADR-16、WP-2 工具域与 analytics/system 专家。"""

    def setUp(self):
        toolsmod.ensure_loaded()
        self.cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2", "L3"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "max_tools_injected": 16,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def test_all_write_tools_registered_and_not_cross_domain(self):
        from core.agents.profiles import validate_profiles
        self.assertEqual(validate_profiles(toolsmod.REGISTRY), [])
        for dom, prof in DOMAIN_PROFILES.items():
            if dom == "retail":
                continue
            for name in prof.get("write_tools") or set():
                sp = toolsmod.REGISTRY.get(name)
                self.assertIsNotNone(sp, f"{dom} 写工具未注册：{name}")
                self.assertFalse(sp.read_only, f"{dom} 的 {name} 不能是只读工具")
                self.assertIn(sp.risk, ("L1", "L2", "L3"))
                self.assertTrue(dom in sp.domains or (set(prof.get("domains") or []) & set(sp.domains)),
                                f"{dom} 越界写工具 {name} -> {sp.domains}")
        # 每个专家域在 Mode A 注入时都只暴露本域写工具
        for dom, prof in DOMAIN_PROFILES.items():
            if dom == "retail":
                continue
            specs = toolsmod.REGISTRY.for_domain(
                dom, perm_ctx=self.adm, omni_cfg=self.cfg,
                include_writes=True, include_escape=True,
            )
            specs = agentsmod._filter_domain_specs(specs, prof)
            writes = {s.name for s in specs if not s.read_only}
            self.assertTrue(writes <= set(prof.get("write_tools") or set()),
                            f"{dom} 暴露了越界写工具：{writes - set(prof.get('write_tools') or set())}")
            expected = {s.name for s in toolsmod.REGISTRY.for_domain(
                dom, perm_ctx=self.adm, omni_cfg=self.cfg,
                include_writes=True, include_escape=False) if not s.read_only}
            self.assertEqual(set(prof.get("write_tools") or set()), expected,
                             f"{dom} write_tools 必须与 WP-2 for_domain 写工具 100% 一致")

    def test_profiles_remove_fabrication_rules_and_follow_adr16(self):
        blob = "\n".join(
            "\n".join(prof.get("rules") or [])
            for prof in DOMAIN_PROFILES.values()
        )
        for banned in ("首个供应商", "随便选", "随便挑", "欠款不足", "强行起草", "不要因欠款不足"):
            self.assertNotIn(banned, blob)
        self.assertIn("ClarificationRequest", blob)
        self.assertIn("绝不静默填入", blob)

    def test_analytics_profile_exists_and_mode_a_mounts_escape_tool(self):
        self.assertIn("analytics", DOMAIN_PROFILES)
        self.assertEqual(DOMAIN_PROFILES["analytics"]["write_tools"], set())
        specs = toolsmod.REGISTRY.for_domain(
            "analytics", perm_ctx=self.adm, omni_cfg=self.cfg,
            include_writes=True, include_escape=True,
        )
        names = {s.name for s in specs}
        self.assertIn("sql_query", names)
        self.assertIn("escalate_routing", names)
        self.assertTrue(all(s.read_only for s in specs if s.name != "escalate_routing"))

        purchase_specs = toolsmod.REGISTRY.for_domain(
            "purchase", perm_ctx=self.adm, omni_cfg=self.cfg,
            include_writes=True, include_escape=True,
        )
        self.assertIn("escalate_routing", {s.name for s in purchase_specs})
        self.assertIn("draft_purchase_order", {s.name for s in purchase_specs})
        self.assertNotIn("draft_finance", {s.name for s in purchase_specs})

    def test_restricted_member_has_no_free_sql_in_analytics(self):
        member = permsmod.PermissionContext(
            login="m", role="member", depot_flag=True, customer_flag=True,
            allowed_depots={1}, allowed_customers={20}, degraded=False,
        )
        specs = toolsmod.REGISTRY.for_domain(
            "analytics", perm_ctx=member, omni_cfg=self.cfg,
            include_writes=False, include_escape=True,
        )
        names = {s.name for s in specs}
        self.assertNotIn("sql_query", names)
        self.assertNotIn("db_schema", names)
        self.assertIn("escalate_routing", names)
