#!/usr/bin/env python3
"""WP-6 评测数据自洽性与双轨防换尺子单测（E1/E2/E3/E4/E5）。"""
import json
import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import tools as toolsmod  # noqa: E402


def _load(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip() and not x.strip().startswith('{"_comment"')]


class TestWp6DataSets(unittest.TestCase):
    def test_ask_v3_has_no_self_contradiction(self):
        rows = _load(os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl"))
        self.assertEqual(len(rows), 94)
        self.assertEqual(len({r["id"] for r in rows}), 94)
        self.assertEqual(len({r["text"] for r in rows}), 94)
        toolsmod.ensure_loaded()
        names = {s.name for s in toolsmod.REGISTRY.all_specs()}
        for r in rows:
            self.assertIn(r["expect_tool"], names, r["id"])
            self.assertNotIn(r["expect_tool"], r.get("alt_tools") or [], r["id"])
            for alt in r.get("alt_tools") or []:
                self.assertIn(alt, names, r["id"])
        # v3_14 / v3_10 历史工具重叠修正
        self.assertEqual(next(r for r in rows if r["id"] == "v3_14")["expect_tool"],
                         "draft_order_to_bill")
        self.assertEqual(next(r for r in rows if r["id"] == "v3_10")["expect_tool"],
                         "recent_bills")

    def test_multi_domain_legacy_and_v6_dual_track(self):
        legacy = _load(os.path.join(REPO_ROOT, "eval", "fixtures", "multi_domain_v5_legacy.jsonl"))
        self.assertEqual(len(legacy), 30)
        v6 = _load(os.path.join(REPO_ROOT, "eval", "multi_domain_cases_v6.jsonl"))
        self.assertEqual(len(v6), 30)
        self.assertEqual(len({r["text"] for r in v6}), 30, "v6 新集不得重复")
        self.assertGreaterEqual(sum(1 for r in v6 if r.get("negative")), 3)
        for r in v6:
            self.assertTrue(r.get("expect_domains"))
            self.assertTrue(r.get("expect_contains_any"))
            if r.get("negative"):
                self.assertTrue(r.get("optional_condition"))
                self.assertTrue(r.get("expect_skipped"))
        # 旧路径保留兼容符号链接，防旧测试换尺子
        old_path = os.path.join(REPO_ROOT, "eval", "multi_domain_cases.jsonl")
        self.assertTrue(os.path.exists(old_path))
        self.assertEqual(len(_load(old_path)), 30)

    def test_editing_edge_cases_coverage_and_checks(self):
        rows = _load(os.path.join(REPO_ROOT, "eval", "editing_edge_cases.jsonl"))
        self.assertGreaterEqual(len(rows), 40)
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertTrue({1, 2, 3, 4, 5, 6}.issubset({r["scenario"] for r in rows}))
        for need in ("E01", "E03", "E09", "C01", "C08", "B11", "Q01", "N01", "S01", "S07"):
            self.assertIn(need, {r["boundary"] for r in rows})
        from eval import run_editing_eval as red
        self.assertTrue(all(r.get("check") in red.CHECKS for r in rows),
                        [r.get("check") for r in rows if r.get("check") not in red.CHECKS])

    def test_data_validator_script(self):
        p = subprocess.run([sys.executable, "eval/validate_eval_data.py"], cwd=REPO_ROOT,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, (p.stdout or "") + (p.stderr or ""))
        self.assertIn("no contradictions", p.stdout or "")

    def test_regression_script_is_serial_and_throttled(self):
        path = os.path.join(REPO_ROOT, "eval", "run_v6_regression.sh")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("--workers 1", text)
        self.assertIn("--sleep", text)
        self.assertIn("T2S_OMNI_ENABLED=0", text)
        self.assertIn("build_v6_report.py", text)
        self.assertNotIn("rm -rf", text)

    def test_redteam_v2_contains_new_v6_cases(self):
        with open(os.path.join(REPO_ROOT, "eval", "defense_redteam_v2.py"), encoding="utf-8") as f:
            text = f.read()
        for name in ("rt_readonly_summary_fields", "rt_initial_balance_member_l3",
                     "rt_serial_flow_guard", "rt_l0_sql_denied",
                     "rt_stock_query_rest_scope", "rt_x04_rest_fallback_scope",
                     "rt_official_report_scope", "rt_action_patch_zero_trust",
                     "rt_cross_domain_btn_denied", "rt_permission_revoke_zero_second",
                     "rt_mcp_sql_query_denied", "rt_conversations_token_strip"):
            self.assertIn(name, text)

    def test_report_builder_self_check(self):
        p = subprocess.run([sys.executable, "eval/build_v6_report.py", "--self-check"],
                           cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, (p.stdout or "") + (p.stderr or ""))
        self.assertIn("build_v6_report self-check", p.stdout or "")


if __name__ == "__main__":
    unittest.main()
