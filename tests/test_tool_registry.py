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


if __name__ == "__main__":
    unittest.main()
