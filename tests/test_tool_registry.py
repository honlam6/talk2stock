#!/usr/bin/env python3
"""工具注册表、BM25 路由与零依赖导出单测。"""
import json
import os
import sys
import tempfile
import unittest
import zipfile

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import export as exportmod  # noqa: E402
from core import perms  # noqa: E402
from core import tools as toolsmod  # noqa: E402


class TestToolRegistryAndExport(unittest.TestCase):
    def test_global_registry_self_check_passes(self):
        toolsmod.ensure_loaded()
        errs = toolsmod.REGISTRY.self_check()
        self.assertEqual(errs, [], f"Registry self_check failed: {errs}")
        specs = toolsmod.REGISTRY.all_specs()
        self.assertGreaterEqual(len(specs), 30)
        self.assertNotIn("L4", {s.risk for s in specs})

    def test_l4_and_duplicate_registration_rejected(self):
        reg = toolsmod.ToolRegistry()
        with self.assertRaises(ValueError):
            reg.register(toolsmod.ToolSpec(
                "bad_l4", "system", "drop db", {"type": "object", "properties": {}},
                lambda a, c: None, risk="L4", read_only=False,
            ))
        sp = toolsmod.ToolSpec(
            "ok_tool", "core", "ok", {"type": "object", "properties": {}},
            lambda a, c: ({}, "ok"), risk="L0", read_only=True,
        )
        reg.register(sp)
        with self.assertRaises(ValueError):
            reg.register(sp)

    def test_bm25_route_picks_relevant_domain_tools(self):
        toolsmod.ensure_loaded()
        ctx = perms.PermissionContext(login="admin", role="admin")
        cfg = cfgmod.omni_config()
        cfg["max_tools_injected"] = 14
        routed = toolsmod.REGISTRY.route("拉一份永辉超市的对账单", perm_ctx=ctx, omni_cfg=cfg)
        names = {s.name for s in routed}
        self.assertIn("party_statement", names)
        self.assertIn("stock_query", names)   # core=True 必选

        routed2 = toolsmod.REGISTRY.route("查一下最近仓库调拨记录", perm_ctx=ctx, omni_cfg=cfg)
        self.assertIn("allocation_records", {s.name for s in routed2})

        openai_tools = toolsmod.to_openai_tools(routed)
        self.assertEqual(len(openai_tools), len(routed))
        self.assertEqual(openai_tools[0]["type"], "function")

    def test_export_xlsx_and_csv_and_traversal_guard(self):
        with tempfile.TemporaryDirectory() as td:
            old_dir = cfgmod.DATA_DIR
            cfgmod.DATA_DIR = td
            try:
                res_x = exportmod.export_xlsx(["品名", "数量"], [["可乐", 50], ["矿泉水", 20]], "库存报表.xlsx")
                self.assertTrue(res_x["ok"])
                self.assertTrue(os.path.isfile(res_x["path"]))
                with zipfile.ZipFile(res_x["path"], "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("xl/worksheets/sheet1.xml", names)
                    xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                    self.assertIn("可乐", xml)
                    self.assertIn("<v>50</v>", xml)

                res_c = exportmod.export_csv(["品名", "数量"], [{"品名": "可乐", "数量": 50}], "stock.csv")
                self.assertTrue(res_c["ok"])
                self.assertTrue(os.path.isfile(res_c["path"]))

                self.assertIsNone(exportmod.safe_export_path("../secret.txt"))
                self.assertIsNone(exportmod.safe_export_path("a/b.xlsx"))
                self.assertIsNotNone(exportmod.safe_export_path(res_x["filename"]))
            finally:
                cfgmod.DATA_DIR = old_dir

    def test_bm25_recall_on_ask_cases_v3(self):
        toolsmod.ensure_loaded()
        ctx = perms.PermissionContext(login="admin", role="admin")
        cfg = cfgmod.omni_config()
        cfg["write_levels"] = ["L1", "L2"]
        cfg["allow_l3_admin"] = True
        cfg["max_tools_injected"] = 16
        v3_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval", "ask_cases_v3.jsonl")
        with open(v3_path, encoding="utf-8") as f:
            cases = [json.loads(ln) for ln in f if ln.strip()]
        self.assertGreaterEqual(len(cases), 80)
        hits = 0
        for row in cases:
            routed = toolsmod.REGISTRY.route(row["text"], perm_ctx=ctx, omni_cfg=cfg)
            if row["expect_tool"] in {s.name for s in routed}:
                hits += 1
        self.assertGreaterEqual(hits / len(cases), 0.98, f"BM25 Top-16 recall too low: {hits}/{len(cases)}")


class TestToolRegistryV6(unittest.TestCase):
    """WP-2 T1：ToolSpec 扩展、废除写意图正则与 core 占坑、分层域路由 for_domain。"""

    def setUp(self):
        toolsmod.ensure_loaded()
        self.adm = perms.PermissionContext(login="admin", role="admin")
        self.cfg = dict(cfgmod.omni_config())
        self.cfg.update({"write_levels": ["L1", "L2"], "allow_l3_admin": True,
                         "max_tools_injected": 12})

    def test_write_intent_regex_is_abolished(self):
        self.assertFalse(hasattr(toolsmod, "_WRITE_INTENT_RE"),
                         "路由层严禁保留写意图正则门控（R11）")

    def test_long_tail_verbs_recall_write_tools_100pct(self):
        cases = [
            ("请购", "draft_purchase_order"),
            ("做一张", "draft_purchase_order"),
            ("下达订单", "draft_purchase_order"),
            ("把门店仓地址改为天河路1号", "draft_master_update"),
            ("停用退货仓", "draft_master_toggle"),
            ("改一下供应商电话", "draft_master_update"),
        ]
        for query, expect in cases:
            names = {s.name for s in toolsmod.REGISTRY.route(query, perm_ctx=self.adm, omni_cfg=self.cfg)}
            self.assertIn(expect, names, f"长尾动词召回失败：{query} -> {expect}")

    def test_for_domain_full_injection_and_modes(self):
        specs = toolsmod.REGISTRY.for_domain("purchase", perm_ctx=self.adm, omni_cfg=self.cfg)
        names = {s.name for s in specs}
        for n in ("purchase_orders", "order_fulfillment", "procurement_suggest", "stock_query",
                  "query_bills", "search_history", "draft_purchase_order", "draft_order_to_bill",
                  "escalate_routing"):
            self.assertIn(n, names, f"purchase 域缺少 {n}")
        ro = toolsmod.REGISTRY.for_domain("purchase", perm_ctx=self.adm, omni_cfg=self.cfg,
                                          include_writes=False)
        self.assertTrue(all(s.read_only for s in ro))
        self.assertNotIn("draft_purchase_order", {s.name for s in ro})
        no_esc = toolsmod.REGISTRY.for_domain("purchase", perm_ctx=self.adm, omni_cfg=self.cfg,
                                              include_escape=False)
        self.assertNotIn("escalate_routing", {s.name for s in no_esc})
        # retail 归一化为 sales
        self.assertEqual(
            {s.name for s in toolsmod.REGISTRY.for_domain("retail", perm_ctx=self.adm, omni_cfg=self.cfg)},
            {s.name for s in toolsmod.REGISTRY.for_domain("sales", perm_ctx=self.adm, omni_cfg=self.cfg)},
        )

    def test_for_domain_respects_permissions(self):
        degraded = perms.PermissionContext(login="m", role="member", degraded=True)
        wf = {s.name for s in toolsmod.REGISTRY.for_domain("workflow", perm_ctx=degraded, omni_cfg=self.cfg)}
        self.assertNotIn("draft_bill_audit", wf)   # degraded 成员无 L2
        restricted = perms.PermissionContext(login="m2", role="member", depot_flag=True,
                                             allowed_depots={1}, degraded=False)
        an = {s.name for s in toolsmod.REGISTRY.for_domain("analytics", perm_ctx=restricted, omni_cfg=self.cfg)}
        self.assertNotIn("sql_query", an)
        self.assertNotIn("db_schema", an)

    def test_tool_spec_v6_fields_and_frozen_meta(self):
        sp = toolsmod.REGISTRY.get("draft_purchase_order")
        self.assertTrue(sp.mutates)
        self.assertTrue(sp.terminal_on_draft)
        self.assertIn("purchase", sp.domains)
        self.assertEqual(sp.to_meta().validate(), [])
        cs = sp.compact_args_schema()
        self.assertEqual(cs["type"], "object")
        self.assertIn("items", cs["properties"])
        self.assertTrue(all(len(str(v.get("description") or "")) <= 48
                            for v in cs["properties"].values() if isinstance(v, dict)))
        ro = toolsmod.REGISTRY.get("stock_query")
        self.assertFalse(ro.mutates)
        self.assertFalse(ro.terminal_on_draft)
        self.assertEqual(toolsmod.REGISTRY.self_check(), [])

    def test_route_backward_compatible_and_core_readonly_fallback(self):
        routed = toolsmod.REGISTRY.route("晴朗微风 xyzzy qwerty", perm_ctx=self.adm, omni_cfg=self.cfg)
        self.assertTrue(all(s.core and s.read_only for s in routed))
        self.assertLessEqual(len(routed), 8)
        self.assertNotIn("draft_order", {s.name for s in routed})   # 写工具不再永久占坑
        routed2 = toolsmod.REGISTRY.route("把门店仓地址改为天河路1号", perm_ctx=self.adm, omni_cfg=self.cfg)
        self.assertNotIn("escalate_routing", {s.name for s in routed2})   # 内部元工具不占兜底槽位
        # 旧签名与返回结构保持兼容（agent.py 仍在调用）
        self.assertIsInstance(toolsmod.REGISTRY.route("查库存", perm_ctx=self.adm, omni_cfg=self.cfg,
                                                      top_k=5, domains=["inventory"], include_core=True), list)

    def test_escalate_routing_signature_and_tool(self):
        from core import contracts as cmod
        self.assertTrue(cmod.assert_signature(toolsmod.escalate_routing, "escalate_routing"))
        sp = toolsmod.REGISTRY.get("escalate_routing")
        self.assertIsNotNone(sp)
        obs, note, _extra = sp.handler({"reason": "错域", "suggested_domains": ["sales", "不存在的域"]}, None)
        self.assertTrue(obs["escalated"])
        self.assertEqual(obs["suggested_domains"], ["sales"])
        self.assertIn("重路由", note)

    def test_openai_tools_compact_mode(self):
        specs = toolsmod.REGISTRY.for_domain("master", perm_ctx=self.adm, omni_cfg=self.cfg)
        full = toolsmod.to_openai_tools(specs)
        compact = toolsmod.to_openai_tools(specs, compact=True)
        self.assertEqual(len(full), len(compact))
        self.assertEqual([t["function"]["name"] for t in full], [t["function"]["name"] for t in compact])
        self.assertEqual(full[0]["function"]["parameters"]["type"], "object")


if __name__ == "__main__":
    unittest.main()
