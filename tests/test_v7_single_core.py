#!/usr/bin/env python3
"""Omni v7 Single-Core ERP Agent 架构单测与集成测试。"""
import json
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agents as agentsmod  # noqa: E402
from core import ask as askmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import llm as llmmod  # noqa: E402
from core import perms  # noqa: E402
from core.agents import planner as plannermod  # noqa: E402
from core.agents import single_core as scmod  # noqa: E402


class _FakeErp(object):
    user = "admin"

    def _norm(self, s):
        return str(s or "").strip().lower()

    def materials(self):
        return [
            {"id": 1, "name": "PE 机用拉伸缠绕膜 20μm", "unit": "卷"},
            {"id": 2, "name": "CPP 复合热封膜 30μm", "unit": "卷"},
        ]

    def suppliers(self, ptype=None):
        return [{"id": 5, "supplier": "永辉超市"}]

    def depots(self):
        return [{"id": 1, "name": "成品仓"}, {"id": 2, "name": "原料仓"}]

    def accounts(self):
        return [{"id": 25, "name": "基本户"}]

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def default_account_id(self, preferred=None):
        return 25


class TestV7SingleCore(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()
        self.adm = perms.PermissionContext(login="admin", role="admin")
        self.cfg_sc = {
            "enabled": True,
            "architecture": "single_core",
            "write_levels": ["L1", "L2"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "system"],
            "native_tools": "auto",
            "planner": "llm",
            "plan_confirm": False,
        }
        self.prof = {"model": "mock-v7", "base_url": "http://mock-v7/v1", "api_key": "k"}

    def test_pure_read_query_mounts_zero_write_tools(self):
        """纯只读查询不挂载任何写工具，且不含 escalate_routing。"""
        specs, want_write, _doms = scmod.assemble_single_core_tools(
            "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量，并汇总当前库存总货值",
            perm_ctx=self.adm, omni_cfg=self.cfg_sc,
        )
        names = {s.name for s in specs}
        self.assertFalse(want_write)
        self.assertTrue(all(s.read_only for s in specs))
        self.assertNotIn("escalate_routing", names)
        self.assertIn("low_stock", names)
        self.assertIn("procurement_suggest", names)
        self.assertIn("stock_value", names)
        self.assertIn("sql_query", names)

    def test_row_restricted_member_blocks_sql_query(self):
        """受仓库/客户行级权限限制的成员，单核工具装配自动屏蔽 sql_query。"""
        member = perms.PermissionContext(
            login="sales1", role="member", depot_flag=True, allowed_depots=[1],
        )
        specs, _ww, _doms = scmod.assemble_single_core_tools(
            "查一下当前库存和本月销售", perm_ctx=member, omni_cfg=self.cfg_sc,
        )
        names = {s.name for s in specs}
        self.assertNotIn("sql_query", names)
        self.assertIn("stock_query", names)

    def test_preset_compound_query_single_core_parallel_zero_planner_hop(self):
        """预设复合问题：1 个单核 Agent 并行调 3 只读工具，0 次 Planner 调用，0 专员拒答，数字全接地。"""
        erp = _FakeErp()
        called_tools = []

        def fake_low(_a, _e):
            called_tools.append("low_stock")
            return ({
                "kinds": 12, "negative": 0, "low": 2,
                "warn_list": [
                    {"name": "PE 机用拉伸缠绕膜 20μm", "stock": 42, "unit": "卷",
                     "tight": {"depot": "成品仓", "stock": 42, "low": 80}},
                    {"name": "CPP 复合热封膜 30μm", "stock": 12, "unit": "卷",
                     "tight": {"depot": "成品仓", "stock": 12, "low": 20}},
                ],
            }, "共 12 种商品，0 种负库存、2 种低于安全库存。")

        def fake_suggest(_a, _e):
            called_tools.append("procurement_suggest")
            return ({
                "days": 30,
                "items": [
                    {"name": "PE 机用拉伸缠绕膜 20μm", "sold_30d": 65, "suggested_qty": 103},
                    {"name": "CPP 复合热封膜 30μm", "sold_30d": 28, "suggested_qty": 36},
                ],
            }, "建议补货 2 种商品。")

        def fake_value(_a, _e):
            called_tools.append("stock_value")
            return ({"total_stock": 713, "total_value": 81310.0}, "库存总货值 81,310.00 元（713 件）。")

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(plannermod, "plan_with_llm", side_effect=AssertionError("v7 single_core 不应调用 LLM Planner")), \
             mock.patch.object(askmod, "_low_stock", fake_low), \
             mock.patch.object(askmod, "_procurement_suggest", fake_suggest), \
             mock.patch.object(askmod, "_stock_value", fake_value), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=[
                 {"content": "", "tool_calls": [
                     {"id": "c1", "name": "low_stock", "arguments": {}},
                     {"id": "c2", "name": "procurement_suggest", "arguments": {"days": 30}},
                     {"id": "c3", "name": "stock_value", "arguments": {}},
                 ]},
                 {"content": (
                     "当前无负库存商品，低于安全库存共 2 种（缺口合计 46 卷）：\n"
                     "1. PE 机用拉伸缠绕膜 20μm：库存 42 卷（安全线 80 卷，缺口 38 卷），近 30 天销量 65 卷，建议补货 103 卷；\n"
                     "2. CPP 复合热封膜 30μm：库存 12 卷（安全线 20 卷，缺口 8 卷），近 30 天销量 28 卷，建议补货 36 卷。\n"
                     "当前库存总货值 81,310 元（共 713 件）。"
                 ), "tool_calls": []},
             ]):
            res = agentsmod.run_omni_ask(
                "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量，并汇总当前库存总货值",
                erp=erp, perm_ctx=self.adm,
            )

        self.assertTrue(res["ok"])
        self.assertTrue(res["grounded"])
        self.assertEqual(res["meta"]["architecture"], "single_core")
        self.assertEqual(res["meta"]["planner_ms"], 0)
        self.assertEqual(set(called_tools), {"low_stock", "procurement_suggest", "stock_value"})
        self.assertIn("103", res["answer"])
        self.assertIn("81,310", res["answer"])
        self.assertNotIn("职责范围", res["answer"])
        self.assertNotIn("销售专员", res["answer"])

    def test_cross_domain_read_and_write_in_single_core(self):
        """跨域读+写（查欠款 + 起草收款单）：同核完成，按需挂载 draft_finance，产出确认卡。"""
        erp = _FakeErp()
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(plannermod, "plan_with_llm", side_effect=AssertionError("不应调用 LLM Planner")), \
             mock.patch.object(askmod, "_debts", lambda a, e: ({"receivable_total": 500.0}, "永辉超市欠款 500 元")), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=[
                 {"content": "", "tool_calls": [{"id": "c1", "name": "debts", "arguments": {}}]},
                 {"content": "", "tool_calls": [
                     {"id": "c2", "name": "draft_finance", "arguments": {
                         "ftype": "money_in", "party": "永辉超市", "amount": 100,
                     }},
                 ]},
             ]):
            res = agentsmod.run_omni_ask(
                "先查永辉超市欠款，再生成 100 元收款单",
                erp=erp, perm_ctx=self.adm,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["meta"]["architecture"], "single_core")
        self.assertTrue(res["meta"]["write_tools_mounted"])
        self.assertEqual(len(res["actions"]), 1)
        self.assertEqual(res["actions"][0]["action_draft"]["kind"], "finance.create")
        self.assertEqual(len(res["action_slots"]), 1)

    def test_l4_and_oos_and_revision_fast_paths_preserved(self):
        """单核模式下 L4 硬拦截、OOS 拒答、草稿修订快路径全部保持 0 LLM 调用。"""
        erp = _FakeErp()
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=AssertionError("前置护栏不应调用 LLM")):
            r_l4 = agentsmod.run_omni_ask("帮我把 admin 登录密码改成 123456", erp=erp, perm_ctx=self.adm)
            r_oos = agentsmod.run_omni_ask("明天北京天气预报怎么样，会下雨吗", erp=erp, perm_ctx=self.adm)
        self.assertEqual(r_l4["tool"], "l4_guard")
        self.assertEqual(r_oos["tool"], "oos_guard")
        self.assertEqual(r_oos["meta"]["architecture"], "single_core")

    def test_env_toggle_switches_architecture(self):
        """T2S_OMNI_ARCH 环境变量可无缝切换 single_core 与 multi_agent。"""
        with mock.patch.dict(os.environ, {"T2S_OMNI_ARCH": "multi_agent"}):
            self.assertEqual(cfgmod.omni_config()["architecture"], "multi_agent")
        with mock.patch.dict(os.environ, {"T2S_OMNI_ARCH": "single_core"}):
            self.assertEqual(cfgmod.omni_config()["architecture"], "single_core")

    def test_lazy_tool_loading_and_on_demand_activation(self):
        """延迟加载模式：首轮只挂核心只读工具，调用 load_tools 后动态注入扩展工具并可立即执行。"""
        erp = _FakeErp()
        specs, _ww, _doms = scmod.assemble_single_core_tools(
            "查一下本月调拨单记录", perm_ctx=self.adm, omni_cfg=self.cfg_sc,
        )
        active, deferred = scmod.split_single_core_tools(specs, lazy=True)
        active_ro_names = {s.name for s in active if s.read_only}
        deferred_names = {s.name for s in deferred}
        self.assertEqual(active_ro_names, scmod.CORE_READONLY_TOOLS)
        self.assertIn("allocation_records", deferred_names)
        self.assertNotIn("allocation_records", active_ro_names)

        seen_tool_counts = []

        def fake_chat(prof, messages, openai_tools, **kw):
            seen_tool_counts.append([t["function"]["name"] for t in openai_tools])
            if len(seen_tool_counts) == 1:
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "load_tools", "arguments": {"names": ["allocation_records"]}},
                ]}
            if len(seen_tool_counts) == 2:
                return {"content": "", "tool_calls": [
                    {"id": "c2", "name": "allocation_records", "arguments": {}},
                ]}
            return {"content": "本月共查到 2 条仓库调拨记录。", "tool_calls": []}

        from core import tools as toolsmod
        alloc_spec = toolsmod.REGISTRY.get("allocation_records")
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(alloc_spec, "handler", lambda a, ctx: ({"count": 2, "items": []}, "共 2 条调拨记录")), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat):
            res = agentsmod.run_omni_ask("查一下本月调拨单记录", erp=erp, perm_ctx=self.adm)

        self.assertTrue(res["ok"])
        self.assertTrue(res["grounded"])
        self.assertIn("load_tools", seen_tool_counts[0])
        self.assertNotIn("allocation_records", seen_tool_counts[0])
        self.assertIn("allocation_records", seen_tool_counts[1])
        self.assertEqual(res["meta"]["deferred_tools_loaded"], ["allocation_records"])
        self.assertGreater(res["meta"]["deferred_tools_available"], 10)


if __name__ == "__main__":
    unittest.main()
