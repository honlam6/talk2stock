#!/usr/bin/env python3
"""方案遗留缺口回归：E06 实付超额强警告、场景 4.5 停用影响范围、finance.create 金额补丁契约。"""
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import actions as actmod                      # noqa: E402
from core.actions import base as basemod                # noqa: E402
from tests.test_actions_v2 import _FakeOmniErp, _MasterFakeErp   # noqa: E402


class E06PayAmountTest(unittest.TestCase):
    def setUp(self):
        self.erp = _FakeOmniErp()

    def _draft(self, pay_amount):
        return actmod.resolve_action("bill.create", {
            "biz": "sale_out", "party": "永辉超市", "depot": "成品仓",
            "items": [{"name": "可乐", "qty": 10, "unit": "瓶", "price": 3.5}],
            "pay_amount": pay_amount,
        }, erp=self.erp)

    def test_pay_amount_exceeds_total_warns(self):
        act = self._draft(9999)
        self.assertTrue(any("大于单据合计" in w for w in act.get("warnings") or []), act.get("warnings"))

    def test_pay_amount_within_total_no_warning(self):
        act = self._draft(10)
        self.assertFalse(any("大于单据合计" in w for w in act.get("warnings") or []))

    def test_no_pay_amount_no_warning(self):
        act = self._draft(None)
        self.assertFalse(any("大于单据合计" in w for w in act.get("warnings") or []))


class MasterToggleImpactTest(unittest.TestCase):
    def setUp(self):
        self.erp = _MasterFakeErp()

    def test_disable_depot_with_stock_and_orders_warns(self):
        impact = {"stock_total": 15.0, "stock_rows": 2, "open_orders": 1}
        with mock.patch("core.ledger.master_disable_impact", return_value=impact):
            act = actmod.resolve_action("master.toggle", {
                "entity": "depot", "name": "退货仓", "enabled": False, "reason": "停用退货仓",
            }, erp=self.erp)
        ws = act.get("warnings") or []
        self.assertTrue(any("非零库存" in w for w in ws), ws)
        self.assertTrue(any("未完成单据" in w for w in ws), ws)

    def test_enable_has_no_impact_warning(self):
        with mock.patch("core.ledger.master_disable_impact", return_value={"stock_total": 9, "stock_rows": 1, "open_orders": 2}):
            act = actmod.resolve_action("master.toggle", {
                "entity": "depot", "name": "退货仓", "enabled": True, "reason": "启用退货仓",
            }, erp=self.erp)
        self.assertFalse(any("非零库存" in w for w in act.get("warnings") or []))

    def test_impact_lookup_failure_is_silent(self):
        with mock.patch("core.ledger.master_disable_impact", side_effect=RuntimeError("db down")):
            act = actmod.resolve_action("master.toggle", {
                "entity": "depot", "name": "退货仓", "enabled": False, "reason": "停用退货仓",
            }, erp=self.erp)
        self.assertEqual(act.get("errors") or [], [])
        self.assertFalse(any("非零库存" in w for w in act.get("warnings") or []))


class FinanceCreateAmountPatchTest(unittest.TestCase):
    def setUp(self):
        self.erp = _FakeOmniErp()

    def _draft(self, rows):
        return {"kind": "finance.create", "risk": "L1", "domain": "finance",
                "payload": {"rows": rows, "party": "永辉超市"}}

    def test_single_row_amount_rewrites_row(self):
        draft = self._draft([{"eachAmount": 100, "accountName": "基本户"}])
        captured = {}

        def _fake_resolve(kind, payload, erp=None, omni_cfg=None):
            captured.update(payload or {})
            return {"kind": kind, "payload": payload, "risk": "L1"}

        with mock.patch.object(actmod, "resolve_action", side_effect=_fake_resolve):
            out = basemod.patch_action(draft, {"amount": 500}, erp=self.erp)
        self.assertEqual(out["payload"]["rows"][0]["eachAmount"], 500.0)
        self.assertNotIn("amount", out["payload"])

    def test_multi_row_amount_returns_clarification(self):
        draft = self._draft([{"eachAmount": 100}, {"eachAmount": 200}])
        out = basemod.patch_action(draft, {"amount": 500}, erp=self.erp)
        self.assertEqual(out.get("status"), "needs_clarification")
        self.assertEqual(out.get("confirm_token", ""), "")
        self.assertTrue(out.get("question"))

    def test_rows_edit_still_supported(self):
        draft = self._draft([{"id": 1, "eachAmount": 100}])
        captured = {}

        def _fake_resolve(kind, payload, erp=None, omni_cfg=None):
            captured.update(payload or {})
            return {"kind": kind, "payload": payload, "risk": "L1"}

        with mock.patch.object(actmod, "resolve_action", side_effect=_fake_resolve):
            basemod.patch_action(draft, {"rows": [{"id": 1, "eachAmount": 300}]}, erp=self.erp)
        self.assertTrue(captured.get("rows"))


if __name__ == "__main__":
    unittest.main()


class StockQueryVariantsTest(unittest.TestCase):
    """同名多规格：必须全部列出，禁止静默挑一个（v6 ON 回归 a6 的根因）。"""

    class _Erp(object):
        def __init__(self):
            self.mats = [
                {"id": 917, "name": "螺丝", "model": "M8×20", "standard": "", "unit": "盒"},
                {"id": 918, "name": "螺丝", "model": "M10×30", "standard": "", "unit": "盒"},
                {"id": 920, "name": "可乐", "model": "", "standard": "", "unit": "瓶"},
            ]

        def materials(self):
            return list(self.mats)

        def find_material(self, name):
            q = str(name or "").strip().lower()
            for m in self.mats:
                if str(m["name"]).lower() == q:
                    return m, "exact"
            for m in self.mats:
                if q and q in (str(m["name"]) + " " + str(m.get("model") or "")).lower():
                    return m, "fuzzy"
            return None, ""

        def material_by_id(self, mid):
            for m in self.mats:
                if int(m["id"]) == int(mid):
                    return m
            return None

        def material_candidates(self, name, n=3):
            return []

        def depots(self):
            return [{"id": 1, "name": "总仓"}]

        def find_depot(self, name):
            return {"id": 1, "name": "总仓"}, "exact"

        def stock(self, mid, did=None):
            return {917: 0.0, 918: 5.0, 920: 3.0}.get(int(mid), 0.0)

        def _ranked_candidates(self, rows, key, q, n=3):
            return []

    def setUp(self):
        from core import ask as askmod
        self.askmod = askmod
        self.erp = self._Erp()

    def test_same_name_variants_listed(self):
        data, note = self.askmod._stock_query({"material": "螺丝"}, self.erp)
        self.assertTrue(data.get("ambiguous"))
        self.assertEqual(len(data.get("variants") or []), 2)
        self.assertIn("M8", note)
        self.assertIn("M10", note)
        self.assertIn("clarification", data)
        self.assertEqual(len(data["clarification"].get("options") or []), 2)

    def test_spec_hint_picks_single(self):
        data, note = self.askmod._stock_query({"material": "螺丝（M8×20）"}, self.erp)
        self.assertFalse(data.get("ambiguous"))
        self.assertEqual(data.get("material"), "螺丝")

    def test_material_id_query(self):
        data, note = self.askmod._stock_query({"material_id": 918}, self.erp)
        self.assertEqual(data.get("total"), 5.0)
        self.assertNotIn("ambiguous", data)

    def test_unique_name_unchanged(self):
        data, note = self.askmod._stock_query({"material": "可乐"}, self.erp)
        self.assertEqual(data.get("total"), 3.0)
        self.assertNotIn("ambiguous", data)

    def test_not_found_returns_candidates_path(self):
        data, note = self.askmod._stock_query({"material": "雪碧"}, self.erp)
        self.assertFalse(data.get("found", True))
        self.assertIn("没有查到", note)
