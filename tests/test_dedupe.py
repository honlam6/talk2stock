#!/usr/bin/env python3
"""业务防重单测——全 mock，不碰数据库、不碰 ERP。

覆盖：
- 同往来单位 + 同商品 + 同数量（或差 ≤10%）→ 命中，带出原单号；
- 单位不同 / 数量差太大 → 不命中（不误伤正常业务）；
- 其它业务类型（其它入库等）不参与防重；
- 查询失败 → skipped，不抛异常、不阻断出卡；
- invalidate 清缓存。

跑法：python3 -m unittest tests.test_dedupe -v
"""
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import dedupe as dmod   # noqa: E402


def _draft(party="美宜佳", name="可乐", qty=100, biz="purchase_in"):
    return {"biz": biz, "party": party,
            "items": [{"name": name, "qty": qty, "unit": "瓶", "price": 3.5}]}


def _rows(party="美宜佳", name="可乐", qty=100, number="CGRK001"):
    return [{"number": number, "create_time": "2026-11-25 10:20:00",
             "oper_time": "2026-11-25 10:00:00", "party": party,
             "material_name": name, "basic_number": qty, "oper_number": qty}]


class TestDedupe(unittest.TestCase):
    def setUp(self):
        dmod.invalidate()

    def _check(self, rows, draft=None, organ_id=100):
        with mock.patch.object(dmod, "_q", return_value=rows):
            return dmod.check(draft or _draft(), organ_id=organ_id)

    def test_same_bill_hits(self):
        """同单位、同商品、同数量 → 命中并带出原单号。"""
        r = self._check(_rows())
        self.assertTrue(r["hit"])
        self.assertFalse(r["skipped"])
        self.assertEqual(r["matches"][0]["number"], "CGRK001")
        self.assertEqual(r["matches"][0]["hits"][0]["name"], "可乐")

    def test_quantity_tolerance(self):
        """数量差 5% 仍算同一笔（拆行/改包装余量）；差 50% 不算。"""
        self.assertTrue(self._check(_rows(qty=105))["hit"])
        dmod.invalidate()
        self.assertFalse(self._check(_rows(qty=50))["hit"])

    def test_different_material(self):
        self.assertFalse(self._check(_rows(name="矿泉水"))["hit"])

    def test_sql_scopes_by_organ_id(self):
        """按 organ_id 精确过滤，不 join 客户表（jshERP 无 jsh_customer）。"""
        calls = []

        def fake_q(sql):
            calls.append(sql)
            return []

        with mock.patch.object(dmod, "_q", side_effect=fake_q):
            dmod.check(_draft(), organ_id=777)
        self.assertIn("h.organ_id = 777", calls[0])
        self.assertNotIn("jsh_customer", calls[0])

    def test_non_bill_biz_skipped(self):
        r = self._check(_rows(), _draft(biz="other_in"))
        self.assertFalse(r["hit"])
        self.assertTrue(r["skipped"])

    def test_missing_organ_id_skipped(self):
        """新单位还没 id → 不判重（第一次建档案，不可能重复）。"""
        r = self._check(_rows(), organ_id=None)
        self.assertFalse(r["hit"])
        self.assertTrue(r["skipped"])
        self.assertIn("往来单位ID", r["reason"])

    def test_query_failure_degrades(self):
        """数据库不可达 → skipped，绝不抛异常。"""
        with mock.patch.object(dmod, "_q", side_effect=RuntimeError("db down")):
            r = dmod.check(_draft(), organ_id=100)
        self.assertFalse(r["hit"])
        self.assertTrue(r["skipped"])
        self.assertIn("不可用", r["reason"])

    def test_cache_reuse_and_invalidate(self):
        """窗口查询 45 秒内复用；invalidate 后重新查。"""
        calls = []

        def fake_q(sql):
            calls.append(sql)
            return _rows()

        with mock.patch.object(dmod, "_q", side_effect=fake_q):
            dmod.check(_draft(), organ_id=100)
            dmod.check(_draft(), organ_id=100)
            self.assertEqual(len(calls), 1)
            dmod.invalidate()
            dmod.check(_draft(), organ_id=100)
            self.assertEqual(len(calls), 2)


class TestDedupeV2K5(unittest.TestCase):
    """K5：全 15 类 bill.create + 6 类 finance.create + master.create 防重与语义指纹。"""

    def setUp(self):
        dmod.invalidate()

    def _action(self, kind, payload, target=None):
        return {"kind": kind, "payload": payload, "target": target or {}}

    def _bill_action(self, biz="other_in", party="美宜佳", qty=100, price=3.5,
                     oper_time="2026-12-14 10:00:00", organ_id=100):
        return self._action("bill.create", {
            "biz": biz, "party": party, "oper_time": oper_time,
            "items": [{"name": "可乐", "qty": qty, "unit": "瓶", "price": price}],
        }, {"organ_id": organ_id, "depot_id": 1})

    def test_all_15_bill_types_participate_in_v2_dedupe(self):
        """v4 只覆盖 4 类；v2 覆盖 BILL_TYPES_EXTENDED 全量类型。"""
        from core.erp import BILL_TYPES_EXTENDED
        with mock.patch.object(dmod, "_q", return_value=[]):
            for biz in BILL_TYPES_EXTENDED:
                r = dmod.check_action(self._bill_action(biz=biz))
                self.assertFalse(r["skipped"], f"{biz} 未参与 v2 防重：{r}")
                self.assertEqual(r["scope"], "bill.create")

    def test_bill_v2_hits_on_same_material_and_qty(self):
        rows = [{"number": "QTRK001", "create_time": "2026-12-14 10:20:00",
                 "oper_time": "2026-12-14 10:00:00", "material_name": "可乐",
                 "basic_number": 100, "oper_number": 100}]
        with mock.patch.object(dmod, "_q", return_value=rows) as mq:
            r = dmod.check_action(self._bill_action(biz="other_in"))
        self.assertTrue(r["hit"])
        self.assertEqual(r["matches"][0]["number"], "QTRK001")
        self.assertIn("h.sub_type = '其它'", mq.call_args[0][0])   # v2 覆盖 v4 之外的单据类型
        # v4 旧入口对该类型仍然跳过（向后兼容 R6，不改动旧行为）
        legacy = dmod.check({"biz": "other_in", "party": "美宜佳",
                             "items": [{"name": "可乐", "qty": 100}]}, organ_id=100)
        self.assertTrue(legacy["skipped"])

    def test_finance_create_hits_within_one_percent_amount(self):
        rows = [{"number": "SK001", "bill_time": "2026-12-14 10:00:00", "organ_id": 100,
                 "total_price": 1000, "change_amount": 1000, "each_amount": 1000}]
        act = self._action("finance.create", {
            "ftype": "money_in", "party": "永辉超市", "bill_time": "2026-12-14 11:00:00",
            "rows": [{"eachAmount": 1005}],
        }, {"organ_id": 100})
        with mock.patch.object(dmod, "_q", return_value=rows):
            r = dmod.check_action(act)
        self.assertTrue(r["hit"])
        self.assertEqual(r["scope"], "finance.create")
        self.assertEqual(r["matches"][0]["number"], "SK001")

        act["payload"]["rows"] = [{"eachAmount": 2000}]
        dmod.invalidate()
        with mock.patch.object(dmod, "_q", return_value=rows):
            self.assertFalse(dmod.check_action(act)["hit"])

    def test_master_create_duplicate_name_warns(self):
        rows = [{"id": 9, "name": "天河商贸", "enabled": "1"}]
        act = self._action("master.create", {"entity": "supplier", "fields": {"supplier": "天河商贸", "type": "客户"}})
        with mock.patch.object(dmod, "_q", return_value=rows):
            r = dmod.check_action(act)
        self.assertTrue(r["hit"])
        self.assertEqual(r["matches"][0]["id"], 9)

        with mock.patch.object(dmod, "_q", return_value=rows):
            out = dmod.attach(dict(act))
        self.assertTrue(out["dedupe_hits"])
        self.assertTrue(any("防重预警" in w for w in out["warnings"]))

    def test_attach_never_raises_when_db_down(self):
        act = self._bill_action()
        with mock.patch.object(dmod, "_q", side_effect=RuntimeError("db down")):
            out = dmod.attach(act)
        self.assertEqual(out.get("dedupe_hits"), [])

    def test_semantic_key_keeps_date_and_price_dimensions(self):
        """同轮两笔采购单：不同业务日期 / 不同单价绝不被误吞；仅改备注视为同一笔。"""
        from core.actions.base import semantic_key

        a = self._bill_action(biz="purchase_order", oper_time="2026-12-13 09:00:00", price=24.0)
        b = self._bill_action(biz="purchase_order", oper_time="2026-12-14 09:00:00", price=24.0)
        c = self._bill_action(biz="purchase_order", oper_time="2026-12-14 09:00:00", price=25.0)
        d = self._bill_action(biz="purchase_order", oper_time="2026-12-14 09:00:00", price=24.0)
        d["payload"]["remark"] = "模型顺手改了一句备注"

        self.assertNotEqual(semantic_key(a), semantic_key(b))   # 不同日期
        self.assertNotEqual(semantic_key(b), semantic_key(c))   # 不同单价
        self.assertEqual(semantic_key(b), semantic_key(d))      # 仅备注不同 → 同一笔（m_22）

        fin1 = self._action("finance.create", {"ftype": "money_in", "party": "永辉", "bill_time": "2026-12-14 10:00:00",
                                               "rows": [{"eachAmount": 100, "billNumber": "XSCK001"}]}, {"organ_id": 5})
        fin2 = self._action("finance.create", {"ftype": "money_in", "party": "永辉", "bill_time": "2026-12-15 10:00:00",
                                               "rows": [{"eachAmount": 100, "billNumber": "XSCK001"}]}, {"organ_id": 5})
        self.assertNotEqual(semantic_key(fin1), semantic_key(fin2))

        m1 = self._action("master.create", {"entity": "depot", "fields": {"name": "冷链仓"}})
        m2 = self._action("master.create", {"entity": "depot", "fields": {"name": "冷链仓"}})
        self.assertEqual(semantic_key(m1), semantic_key(m2))

        l2 = self._action("bill.audit", {}, {"target_type": "bill", "id": 11, "number": "XSCK001"})
        self.assertEqual(semantic_key(l2), "bill.audit:bill:11")

    def test_all_14_action_kinds_produce_semantic_key(self):
        from core.actions.base import ACTION_KINDS, make_action_draft, semantic_key
        for kind in ACTION_KINDS:
            d = make_action_draft(kind, "core", "L1", kind, {})
            self.assertTrue(d["semantic_key"].startswith(kind), kind)
            self.assertEqual(semantic_key(d), d["semantic_key"])


if __name__ == "__main__":
    unittest.main()
