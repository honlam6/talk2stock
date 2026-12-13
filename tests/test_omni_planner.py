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
