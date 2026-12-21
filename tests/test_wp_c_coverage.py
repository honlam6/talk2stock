#!/usr/bin/env python3
"""WP-C 业务覆盖补齐单元测试（盘点录入、system 工具、官方 14 报表、订单转单、核销/零售、元数据质量）。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import actions as actmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


class _MockCoverageErp(object):
    def __init__(self):
        self.req_paths = []
        self.bills = {
            "CGDD001": {
                "head": {"id": 501, "subType": "采购订单", "number": "CGDD001", "status": "1", "organId": 5, "organName": "华南原料厂", "totalPrice": -300},
                "items": [{"materialId": 10, "name": "可乐", "operNumber": 100, "unit": "瓶", "unitPrice": 3}],
            },
            "CGDD_UNAUD": {
                "head": {"id": 502, "subType": "采购订单", "number": "CGDD_UNAUD", "status": "0", "organId": 5, "organName": "华南原料厂"},
                "items": [{"materialId": 10, "name": "可乐", "operNumber": 50, "unit": "瓶", "unitPrice": 3}],
            },
            "XSDD001": {
                "head": {"id": 503, "subType": "销售订单", "number": "XSDD001", "status": "3", "organId": 6, "organName": "永辉超市"},
                "items": [{"materialId": 10, "name": "可乐", "operNumber": 80, "unit": "瓶", "unitPrice": 5}],
            },
            "XSCK888": {
                "head": {"id": 601, "subType": "销售", "number": "XSCK888", "status": "1", "totalPrice": 500, "changeAmount": 200, "finishDebt": 0},
                "items": [],
            },
        }
        self.fulfilled = {("CGDD001", "采购"): {10: 40.0, "可乐": 40.0}, ("XSDD001", "销售"): {10: 20.0, "可乐": 20.0}}

    def ensure_login(self):
        return True

    def default_depot_name(self, d="in"):
        return "总仓"

    def default_account_id(self, preferred=None):
        return preferred or 17

    def find_depot(self, name):
        return {"id": 1, "name": name}, "exact"

    def find_material(self, name):
        return {"id": 10, "name": name, "unit": "瓶", "barCode": "BC10"}, "exact"

    def find_party(self, name, ptype):
        return {"id": 6, "supplier": name}, "exact"

    def accounts(self):
        return [{"id": 17, "name": "基本户"}, {"id": 18, "name": "微信账户"}]

    def stock(self, mid, did=None):
        return 72

    def bill_detail_by_number(self, number):
        b = self.bills.get(number)
        return {"head": dict(b["head"]), "items": [dict(x) for x in b["items"]]} if b else None

    def order_fulfilled_map(self, order_number, down_sub):
        return dict(self.fulfilled.get((order_number, down_sub), {}))

    def _req(self, path, method="GET", body=None):
        self.req_paths.append((method, path))
        return {"code": 200, "data": {"total": 2, "rows": [{"name": "可乐", "qty": 10}, {"name": "雪碧", "qty": 5}]}}

    def official_report(self, *a, **kw):
        return erpmod.JshERP.official_report(self, *a, **kw)


class TestWpCCoverage(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self._td = tempfile.TemporaryDirectory()
        self._old_dir = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        self.erp = _MockCoverageErp()
        self.adm = permsmod.PermissionContext(login="admin", role="admin")
        self.tctx = toolsmod.ToolContext(erp=self.erp, perm_ctx=self.adm)
        self.omni_cfg = {"enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
                         "domains": ["core", "purchase", "sales", "retail", "inventory", "finance", "master", "report", "workflow", "system"]}

    def tearDown(self):
        cfgmod.DATA_DIR = self._old_dir
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    # ---- C1: 盘点录入 ----
    def test_c1_stocktake_draft_checks_depot_actual_qty_and_book_diff(self):
        sp = toolsmod.REGISTRY.get("draft_stocktake")
        self.assertIsNotNone(sp)
        with mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.omni_cfg):
            # 缺少仓库返回结构化澄清（不偷猜仓库）
            bad_d = sp.handler({"depot": "", "items": [{"name": "可乐", "actual_qty": 70}]}, self.tctx)
            self.assertTrue(bad_d[0].get("needs_clarification") or "error" in bad_d[0], bad_d[0])
            # 缺少实盘数量报错或返回结构化澄清
            bad_q = sp.handler({"depot": "总仓", "items": [{"name": "可乐"}]}, self.tctx)
            self.assertTrue(bad_q[0].get("needs_clarification") or "error" in bad_q[0], bad_q[0])
            # 正常盘点（账面 72，实盘 70 -> 盘亏 -2，且带两段式复盘提示）
            obs, note, extra = sp.handler({"depot": "总仓", "items": [{"name": "可乐", "actual_qty": 70, "unit": "瓶"}]}, self.tctx)
            self.assertTrue(obs["drafted"])
            self.assertEqual(extra["action_draft"]["payload"]["biz"], "stocktake")
            self.assertTrue(any("盘亏 -2" in w for w in extra["action_draft"]["warnings"]))
            self.assertIn("盘点复盘", extra["action_draft"]["reverse_hint"])

    # ---- C2: system.py 只读工具 ----
    def test_c2_system_tools_registered_and_my_permissions(self):
        for name in ("system_logs", "system_messages", "my_permissions"):
            sp = toolsmod.REGISTRY.get(name)
            self.assertIsNotNone(sp, f"Missing {name}")
            self.assertEqual(sp.domain, "system")
            self.assertEqual(sp.risk, "L0")
            self.assertTrue(sp.read_only)

        mem = permsmod.PermissionContext(login="alice", role="member", btn_codes={"1", "2"},
                                         depot_flag=True, allowed_depots={1, 3}, degraded=False)
        mctx = toolsmod.ToolContext(erp=self.erp, perm_ctx=mem)
        data, note, _extra = toolsmod.REGISTRY.get("my_permissions").handler({}, mctx)
        self.assertTrue(data["can_audit"])
        self.assertFalse(data["can_unaudit"])
        self.assertIn("仓库 ID [1, 3]", note)

        # system_messages DB 不可达时平滑回落 REST /msg/list
        with mock.patch("core.dbread._run", side_effect=RuntimeError("no db")):
            mdata, _, _extra = toolsmod.REGISTRY.get("system_messages").handler({"limit": 5}, self.tctx)
        self.assertEqual(mdata["count"], 2)

    # ---- C3: 官方 14 张报表通用工具 ----
    def test_c3_official_14_reports_tool(self):
        sp = toolsmod.REGISTRY.get("report_official")
        self.assertIsNotNone(sp)
        enum_keys = sp.args_schema["properties"]["report_key"]["enum"]
        self.assertEqual(len(enum_keys), 14)
        self.assertGreaterEqual(len(sp.examples), 6)
        for key in enum_keys:
            data, note, _extra = sp.handler({"report_key": key, "begin_date": "2026-12-01", "end_date": "2026-12-13"}, self.tctx)
            self.assertNotIn("error", data, f"report {key} failed: {data}")
            self.assertEqual(data["report_key"], key)
            self.assertEqual(data["returned"], 2)
            self.assertTrue(note)

    # ---- C4: 订单转入库/出库 ----
    def test_c4_order_to_bill_conversion_and_validation(self):
        sp = toolsmod.REGISTRY.get("draft_order_to_bill")
        self.assertIsNotNone(sp)
        with mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.omni_cfg):
            # 100 瓶已入库 40 -> 省略 items 自动按剩余 60 转 purchase_in，link_number=CGDD001
            obs, _, extra = sp.handler({"order_number": "CGDD001"}, self.tctx)
            self.assertTrue(obs["drafted"])
            p = extra["action_draft"]["payload"]
            self.assertEqual(p["biz"], "purchase_in")
            self.assertEqual(p["link_number"], "CGDD001")
            self.assertEqual(p["items"][0]["qty"], 60.0)

            # 超出未履约数量（传 70 > 60）-> 报错
            over = sp.handler({"order_number": "CGDD001", "items": [{"name": "可乐", "qty": 70}]}, self.tctx)
            self.assertIn("error", over[0])
            self.assertIn("超过", over[0]["error"])

            # 未审核订单 -> 报错
            unaud = sp.handler({"order_number": "CGDD_UNAUD"}, self.tctx)
            self.assertIn("error", unaud[0])
            self.assertIn("已审核", unaud[0]["error"])

            # 销售订单转销售出库（80 - 20 = 60）
            obs_s, _, extra_s = sp.handler({"order_number": "XSDD001"}, self.tctx)
            self.assertTrue(obs_s["drafted"])
            self.assertEqual(extra_s["action_draft"]["payload"]["biz"], "sale_out")
            self.assertEqual(extra_s["action_draft"]["payload"]["items"][0]["qty"], 60.0)

    # ---- C5: 核销校验与零售支持 ----
    def test_c5_finance_writeoff_and_retail_account(self):
        # XSCK888 总额 500 已收 200 -> 未结 300
        ok_act = actmod.resolve_action("finance.create", {
            "ftype": "money_in", "party": "永辉超市", "account": "基本户",
            "rows": [{"amount": 250, "source_number": "XSCK888"}],
        }, erp=self.erp)
        self.assertEqual(ok_act["errors"], [])
        self.assertEqual(ok_act["payload"]["rows"][0]["billId"], 601)
        self.assertEqual(ok_act["payload"]["rows"][0]["billNumber"], "XSCK888")

        bad_act = actmod.resolve_action("finance.create", {
            "ftype": "money_in", "party": "永辉超市", "account": "基本户",
            "rows": [{"amount": 350, "source_number": "XSCK888"}],
        }, erp=self.erp)
        self.assertTrue(any("超过" in e for e in bad_act["errors"]))

        # 零售出库支持按名称解析收款账户与会员
        ret_act = actmod.resolve_action("bill.create", {
            "biz": "retail_out", "party": "会员A", "account": "微信账户", "pay_type": "现收",
            "items": [{"name": "可乐", "qty": 2, "unit": "瓶", "price": 4}],
        }, erp=self.erp)
        self.assertEqual(ret_act["errors"], [])
        self.assertEqual(ret_act["payload"]["account_id"], 18)

    # ---- C6: 工具总数 >= 52 且每个工具至少 3 条示例 ----
    def test_c6_tool_count_and_examples_quality(self):
        specs = toolsmod.REGISTRY.all_specs()
        self.assertGreaterEqual(len(specs), 52, f"Expected >= 52 tools, got {len(specs)}")
        self.assertEqual(toolsmod.REGISTRY.self_check(), [])
        short = [s.name for s in specs if len(s.examples) < 3]
        self.assertEqual(short, [], f"Tools with < 3 examples: {short}")


if __name__ == "__main__":
    unittest.main()
