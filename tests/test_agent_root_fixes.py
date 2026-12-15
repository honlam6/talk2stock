#!/usr/bin/env python3
"""根因修复回归测试：
1. 数字接地（numeric_grounded）消除误判：支持列表计数、同行差值（缺口）、列汇总/总缺口、
   四舍五入整数/1位小数、万元与百分比展示换算、括号序号 (1)/（1）；同时仍拦截真实编数；
2. 子 Agent 职责边界套话清洗（_dedup_sub_answers）；
3. 跨域只读工具（procurement_suggest）在 capability_catalog 中同时可见于 inventory 与 purchase；
4. 终步数字接地纠错（max_steps >= 3 时额外给 1 次纠错机会），避免直接落粗暴兜底；
5. 预设库存预警+补货+货值查询在单域 inventory 内完整闭环。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from core import agent as agentmod
from core import agents as agentsmod
from core import config as cfgmod
from core import llm as llmmod
from core import tools as toolsmod
from core.agents import planner as plannermod


class TestNumericGroundingRootFix(unittest.TestCase):
    def setUp(self):
        self.low_stock_obs = {
            "neg_count": 0,
            "low_count": 5,
            "items": [
                {"name": "PE 机用拉伸缠绕膜 20μm", "stock": 42, "safety_stock": 80},
                {"name": "CPP 复合热封膜 30μm", "stock": 12, "safety_stock": 20},
                {"name": "BOPP 透明印刷膜 25μm", "stock": 15, "safety_stock": 25},
                {"name": "BOPP 哑光膜 20μm", "stock": 11, "safety_stock": 18},
                {"name": "PE 家电蓝色保护膜 50μm", "stock": 30, "safety_stock": 30},
            ],
        }
        self.stock_value_obs = {
            "total_value": 81310.46,
            "total_qty": 713,
            "margin_rate": 0.153,
        }

    def test_accepts_derived_shortfalls_totals_rounding_wan_pct_and_paren_ordinals(self):
        obs = [self.low_stock_obs, self.stock_value_obs]
        # 80-42=38, 20-12=8, 25-15=10, 18-11=7；总库存 110，总安全线 173，总缺口 63；
        # 81310.46 -> 81310 / 8.13万；0.153 -> 15.3%；(1) / （2） 序号剥离
        ans = (
            "当前无负库存，低于安全库存共 5 个商品：\n"
            "(1) PE 机用拉伸缠绕膜 20μm 库存 42 卷（安全线 80，缺口 38 卷）；\n"
            "（2）CPP 复合热封膜 30μm 库存 12 卷（安全线 20，缺口 8 卷）；\n"
            "(3) BOPP 透明印刷膜 25μm 库存 15 卷（安全线 25，缺口 10 卷）；\n"
            "(4) BOPP 哑光膜 20μm 库存 11 卷（安全线 18，缺口 7 卷）；\n"
            "5 项合计库存 110 卷、安全线合计 173 卷、总缺口 63 卷。\n"
            "当前库存总货值约 81,310 元（约 8.13 万元），毛利率约 15.3%。"
        )
        self.assertTrue(agentmod.numeric_grounded(ans, obs))

    def test_still_rejects_genuine_hallucinated_numbers(self):
        obs = [self.low_stock_obs, self.stock_value_obs]
        self.assertFalse(agentmod.numeric_grounded("当前库存总货值 99,888 元。", obs))
        self.assertFalse(agentmod.numeric_grounded("PE 机用拉伸缠绕膜 20μm 建议补货 777 卷。", obs))


class TestSubAgentBoilerplateAndCatalogRootFix(unittest.TestCase):
    def test_dedup_sub_answers_strips_domain_refusal_boilerplate(self):
        raw = (
            "排查结果：当前没有负库存商品，低于安全库存共 5 个，当前库存总货值为 81,310 元。"
            "近 30 天销量与建议补货量属于销售域数据，不在我的仓储职责范围内，需由销售专员提供。"
        )
        cleaned = agentsmod._dedup_sub_answers([("inventory", raw)])
        self.assertIn("81,310 元", cleaned)
        self.assertNotIn("不在我的仓储职责范围内", cleaned)
        self.assertNotIn("需由销售专员提供", cleaned)
        self.assertNotIn("属于销售域数据", cleaned)

    def test_capability_catalog_exposes_procurement_suggest_under_inventory_and_purchase(self):
        toolsmod.ensure_loaded()
        cat = toolsmod.capability_catalog()
        lines = {line.split(":", 1)[0].lstrip("- ").strip(): line for line in cat.splitlines() if ":" in line}
        self.assertIn("inventory", lines)
        self.assertIn("purchase", lines)
        self.assertIn("procurement_suggest", lines["inventory"])
        self.assertIn("procurement_suggest", lines["purchase"])

    def test_planner_prompt_guides_single_step_for_inventory_replenishment(self):
        self.assertIn("procurement_suggest", plannermod.PLANNER_PROMPT)
        self.assertIn("低库存/负库存排查 + 当前库存总货值 + 结合近30天销量计算建议补货量", plannermod.PLANNER_PROMPT)


class TestFinalStepGroundingRecovery(unittest.TestCase):
    def test_native_final_step_grounding_retry_recovers_without_fallback_dump(self):
        tools = {
            "low_stock": {
                "desc": "查低库存", "read_only": True,
                "args_schema": {"type": "object", "properties": {}},
                "run": lambda a: (
                    {"neg_count": 0, "low_count": 1, "items": [{"name": "缠绕膜", "stock": 42, "safety_stock": 80}]},
                    "低库存 1 种：缠绕膜 42 卷（安全线 80）。",
                ),
            },
            "procurement_suggest": {
                "desc": "建议补货", "read_only": True,
                "args_schema": {"type": "object", "properties": {"days": {"type": "integer"}}},
                "run": lambda a: (
                    {"days": 30, "items": [{"name": "缠绕膜", "sold_qty": 90, "suggest_qty": 128}]},
                    "建议补货：缠绕膜 128 卷（近30天销量 90 卷）。",
                ),
            },
        }
        # 第1步查 low_stock，第2步查 procurement_suggest，第3步（最后一步）误带一个未接地数字 999，
        # 运行时应额外给 1 次纠错机会，第4次模型修正后干净收尾（不落 forced fallback）。
        side_effects = [
            {"content": "", "tool_calls": [{"id": "c1", "name": "low_stock", "arguments": {}}]},
            {"content": "", "tool_calls": [{"id": "c2", "name": "procurement_suggest", "arguments": {"days": 30}}]},
            {"content": "缠绕膜库存 42 卷，建议补货 999 卷。", "tool_calls": []},
            {"content": "当前无负库存，缠绕膜库存 42 卷（安全线 80，缺口 38 卷），近 30 天销量 90 卷，建议补货 128 卷。", "tool_calls": []},
        ]
        prof = {"base_url": "http://mock/v1", "model": "mock-strong"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=side_effects) as m_chat:
            res = agentmod.run_agent(
                "排查低于安全库存和负库存的商品，结合近30天销量计算建议补货量",
                tools, max_steps=3, native_tools="on",
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["grounded"])
        self.assertFalse(res["meta"]["forced"])
        self.assertEqual(m_chat.call_count, 4)
        self.assertIn("128 卷", res["answer"])
        self.assertIn("缺口 38 卷", res["answer"])
        self.assertNotIn("999", res["answer"])


class TestSQLSemanticLinterAndMultiUnitGuard(unittest.TestCase):
    def test_sql_semantic_linter_blocks_missing_delete_flag_and_create_time(self):
        from core import dbread as dbmod
        fake_res = {"columns": ["c"], "rows": [{"c": "10"}], "row_count": 1, "truncated": False}
        with mock.patch.object(dbmod, "_run", return_value=fake_res):
            # 1) 漏 delete_flag='0' 被语义护栏拦截并给出修正提示
            data, note = dbmod.sql_query({"sql": "SELECT COUNT(*) AS c FROM jsh_supplier"})
            self.assertIsNone(note)
            self.assertIn("delete_flag", data.get("error", ""))
            # 2) 用 create_time 过滤 jsh_depot_head 被拦截
            data2, note2 = dbmod.sql_query({
                "sql": "SELECT COUNT(*) AS c FROM jsh_depot_head WHERE delete_flag='0' AND create_time >= '2026-12-01'"
            })
            self.assertIsNone(note2)
            self.assertIn("oper_time", data2.get("error", ""))
            # 3) 读 jsh_account.current_amount 被拦截
            data3, note3 = dbmod.sql_query({
                "sql": "SELECT name, current_amount FROM jsh_account WHERE delete_flag='0'"
            })
            self.assertIsNone(note3)
            self.assertIn("account_balance", data3.get("error", ""))
            # 4) 合规 SQL 正常放行
            data4, note4 = dbmod.sql_query({
                "sql": "SELECT COUNT(*) AS c FROM jsh_depot_head WHERE delete_flag='0' AND oper_time >= '2026-12-01'"
            })
            self.assertIsNotNone(note4)
            self.assertNotIn("error", data4)
            # 5) SELECT DISTINCT 枚举探查放行
            data5, note5 = dbmod.sql_query({"sql": "SELECT DISTINCT sub_type FROM jsh_depot_head"})
            self.assertIsNotNone(note5)
            self.assertNotIn("error", data5)

    def test_multi_unit_hint_in_parse_context_and_unit_price_mismatch_warning(self):
        from core import draft as draftmod
        fake_erp = mock.MagicMock()
        fake_erp.unit_group_by_id.return_value = {"name": "瓶/箱(1:12)", "basicUnit": "瓶", "otherUnit": "箱", "ratio": 12}
        fake_erp.unit_allowed.return_value = True
        fake_erp.unit_ratio.return_value = 12.0
        fake_erp._norm.side_effect = lambda s: str(s or "").strip().lower()
        fake_erp.price_tax_flag.return_value = False
        fake_erp.find_party.return_value = ({"id": 1, "supplier": "老张批发部"}, "exact")
        fake_erp.find_depot.return_value = ({"id": 2, "name": "总仓"}, "exact")
        fake_erp.find_material.return_value = (
            {"id": 10, "name": "矿泉水", "unit": "瓶", "unitId": 5, "purchaseDecimal": 10.0, "commodityDecimal": 15.0},
            "exact",
        )
        # 1) llm._mat_label 带出 [1箱=12瓶]
        label = llmmod._mat_label({"name": "矿泉水", "unit": "瓶", "unitId": 5}, fake_erp)
        self.assertIn("[1箱=12瓶]", label)
        # 2) draft.resolve 拦截「2箱，单价 12 元（接近基本单位 10 元/瓶）」混算预警
        pv = draftmod.resolve({
            "biz": "purchase_in",
            "party": "老张批发部",
            "depot": "总仓",
            "items": [{"name": "矿泉水", "qty": 2, "unit": "箱", "price": 12.0}],
        }, erp=fake_erp)
        self.assertTrue(any("疑似数量按「箱」、单价按「瓶」混算" in w for w in pv["warnings"]), pv["warnings"])
        # 3) 正常按箱单价 120 元不误报
        pv_ok = draftmod.resolve({
            "biz": "purchase_in",
            "party": "老张批发部",
            "depot": "总仓",
            "items": [{"name": "矿泉水", "qty": 2, "unit": "箱", "price": 120.0}],
        }, erp=fake_erp)
        self.assertFalse(any("混算" in w for w in pv_ok["warnings"]), pv_ok["warnings"])


if __name__ == "__main__":
    unittest.main()
