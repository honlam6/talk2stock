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

    def test_v8_static_facade_mounts_13_deterministic_tools(self):
        """v8 静态 13 域门面：全量按字母序挂载，不依赖正则探测且不含 escalate_routing/load_tools。"""
        specs, want_write, _doms = scmod.assemble_single_core_tools(
            "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量，并汇总当前库存总货值",
            perm_ctx=self.adm, omni_cfg=self.cfg_sc,
        )
        names = [s.name for s in specs]
        self.assertEqual(names, sorted(names))
        self.assertTrue(want_write)
        self.assertNotIn("escalate_routing", names)
        self.assertNotIn("load_tools", names)
        self.assertIn("erp_inventory", names)
        self.assertIn("erp_sql", names)
        self.assertIn("draft_bill", names)
        self.assertIn("memory", names)
        self.assertIn("session_search", names)

    def test_row_restricted_member_blocks_sql_query(self):
        """受仓库/客户行级权限限制的成员，单核工具装配自动屏蔽 erp_sql。"""
        member = perms.PermissionContext(
            login="sales1", role="member", depot_flag=True, allowed_depots=[1],
        )
        specs, _ww, _doms = scmod.assemble_single_core_tools(
            "查一下当前库存和本月销售", perm_ctx=member, omni_cfg=self.cfg_sc,
        )
        names = {s.name for s in specs}
        self.assertNotIn("erp_sql", names)
        self.assertIn("erp_inventory", names)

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
                     {"id": "c1", "name": "erp_inventory", "arguments": {"action": "low_stock"}},
                     {"id": "c2", "name": "erp_inventory", "arguments": {"action": "restock_suggest", "days": 30}},
                     {"id": "c3", "name": "erp_inventory", "arguments": {"action": "value"}},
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
                 {"content": "", "tool_calls": [{"id": "c1", "name": "erp_finance", "arguments": {"action": "debts"}}]},
                 {"content": "", "tool_calls": [
                     {"id": "c2", "name": "draft_finance", "arguments": {
                         "action": "create", "ftype": "money_in", "party": "永辉超市", "amount": 100,
                     }},
                 ]},
                 {"content": "永辉超市当前欠款 500 元，已起草 100 元收款单草稿（待人工确认）。", "tool_calls": []},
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

    def test_l4_guard_preserved_and_mixed_input_not_hard_rejected(self):
        """单核模式下 L4 硬拦截保持 0 LLM 调用；闲聊+业务混合输入不再被正则 OOS 误杀。"""
        erp = _FakeErp()
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=AssertionError("L4 硬护栏不应调用 LLM")):
            r_l4 = agentsmod.run_omni_ask("帮我把 admin 登录密码改成 123456", erp=erp, perm_ctx=self.adm)
        self.assertEqual(r_l4["tool"], "l4_guard")

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(askmod, "_stock_value", lambda a, e: ({"total_stock": 713, "total_value": 81310.0}, "总货值 81,310 元")), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=[
                 {"content": "", "tool_calls": [{"id": "c1", "name": "erp_inventory", "arguments": {"action": "value"}}]},
                 {"content": "当前库存总货值 81,310 元（713 件）。", "tool_calls": []},
             ]):
            r_mix = agentsmod.run_omni_ask("明天北京天气预报怎么样，顺便查一下库存总货值", erp=erp, perm_ctx=self.adm)
        self.assertTrue(r_mix["ok"])
        self.assertNotEqual(r_mix.get("tool"), "oos_guard")
        self.assertIn("81,310", r_mix["answer"])

    def test_env_toggle_switches_architecture(self):
        """T2S_OMNI_ARCH 环境变量可无缝切换 single_core 与 multi_agent。"""
        with mock.patch.dict(os.environ, {"T2S_OMNI_ARCH": "multi_agent"}):
            self.assertEqual(cfgmod.omni_config()["architecture"], "multi_agent")
        with mock.patch.dict(os.environ, {"T2S_OMNI_ARCH": "single_core"}):
            self.assertEqual(cfgmod.omni_config()["architecture"], "single_core")

    def test_zero_lazy_hop_direct_facade_dispatch(self):
        """v8 零拆工具跳数：首轮即直接调用 erp_inventory(action='allocation')，无需 load_tools。"""
        erp = _FakeErp()
        seen_tool_lists = []

        def fake_chat(prof, messages, openai_tools, **kw):
            seen_tool_lists.append([t["function"]["name"] for t in openai_tools])
            if len(seen_tool_lists) == 1:
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "erp_inventory", "arguments": {"action": "allocation"}},
                ]}
            return {"content": "本月共查到 2 条仓库调拨记录。", "tool_calls": []}

        from core import tools as toolsmod
        toolsmod.ensure_loaded()
        alloc_spec = toolsmod.REGISTRY.get("allocation_records")
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda: self.cfg_sc), \
             mock.patch.object(alloc_spec, "handler", lambda a, ctx: ({"count": 2, "items": []}, "共 2 条调拨记录")), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_chat):
            res = agentsmod.run_omni_ask("查一下本月调拨单记录", erp=erp, perm_ctx=self.adm)

        self.assertTrue(res["ok"])
        self.assertTrue(res["grounded"])
        self.assertNotIn("load_tools", seen_tool_lists[0])
        self.assertIn("erp_inventory", seen_tool_lists[0])
        self.assertEqual(res["meta"]["deferred_tools_loaded"], [])


if __name__ == "__main__":
    unittest.main()
