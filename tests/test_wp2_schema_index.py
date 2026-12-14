#!/usr/bin/env python3
"""WP-2 T5：dbread.schema_index() 表名 + 一句话功能索引（≤800 字符）与缓存/降级行为。"""
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import dbread  # noqa: E402

ALL_TABLES = [
    "jsh_account", "jsh_account_head", "jsh_account_item", "jsh_depot", "jsh_depot_head",
    "jsh_depot_item", "jsh_function", "jsh_in_out_item", "jsh_log", "jsh_material",
    "jsh_material_attribute", "jsh_material_category", "jsh_material_current_stock",
    "jsh_material_extend", "jsh_material_initial_stock", "jsh_material_property", "jsh_msg",
    "jsh_orga_user_rel", "jsh_organization", "jsh_person", "jsh_platform_config", "jsh_role",
    "jsh_sequence", "jsh_serial_number", "jsh_supplier", "jsh_sys_dict_data",
    "jsh_sys_dict_type", "jsh_system_config", "jsh_tenant", "jsh_unit", "jsh_user",
    "jsh_user_business",
]


def _rows(tables=ALL_TABLES, comment="表注释说明"):
    return [{"table_name": t, "table_comment": comment, "column_name": "id",
             "column_comment": "", "data_type": "bigint", "ordinal_position": 1}
            for t in tables]


class TestSchemaIndex(unittest.TestCase):
    def setUp(self):
        dbread._cache["index"] = None
        dbread._cache["index_at"] = 0.0

    def test_index_within_800_chars_and_has_all_core_tables(self):
        with mock.patch.object(dbread, "_schema_rows", lambda: _rows()):
            text = dbread.schema_index()
        self.assertLessEqual(len(text), 800)
        self.assertTrue(text)
        for t in dbread.CORE_TABLES:
            self.assertIn(t, text, f"索引缺少核心表 {t}")
        for t in ALL_TABLES:
            self.assertIn(t, text, f"索引缺少表 {t}")

    def test_index_falls_back_to_names_only_when_hints_too_long(self):
        long_comment = "很长的表注释" * 20
        with mock.patch.object(dbread, "_schema_rows", lambda: _rows(comment=long_comment)):
            text = dbread.schema_index()
        self.assertLessEqual(len(text), 800)
        for t in dbread.CORE_TABLES:
            self.assertIn(t, text)

    def test_index_keeps_core_tables_when_table_count_explodes(self):
        many = ALL_TABLES + ["jsh_extra_%03d" % i for i in range(200)]
        with mock.patch.object(dbread, "_schema_rows", lambda: _rows(many)):
            text = dbread.schema_index()
        self.assertLessEqual(len(text), 800)
        for t in dbread.CORE_TABLES:
            self.assertIn(t, text)

    def test_index_cached_and_db_down_returns_empty(self):
        calls = {"n": 0}

        def counting():
            calls["n"] += 1
            return _rows()

        with mock.patch.object(dbread, "_schema_rows", counting):
            first = dbread.schema_index()
            second = dbread.schema_index()
        self.assertEqual(first, second)
        self.assertEqual(calls["n"], 1, "索引应命中进程内缓存")

        dbread._cache["index"] = None
        dbread._cache["index_at"] = 0.0
        with mock.patch.object(dbread, "_schema_rows", side_effect=RuntimeError("db down")):
            self.assertEqual(dbread.schema_index(), "")

    def test_schema_brief_still_available(self):
        with mock.patch.object(dbread, "_schema_rows", lambda: _rows()):
            brief = dbread.schema_brief()
        self.assertIn("jsh_depot_head", brief)
        self.assertIn(dbread.CORE_SQL_CHEATSHEET, brief)


if __name__ == "__main__":
    unittest.main()
