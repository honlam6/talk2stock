#!/usr/bin/env python3
"""WP-2 T2 单测：工具去重叠、name/id 双支持、ClarificationRequest 包装、SQL 3 维度过滤与 REST 双层过滤。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


class _ScopedErp(object):
    """带仓库/客户主数据与 REST 单据的假 ERP。"""

    def __init__(self, depots=None, bills=None):
        self._depots = depots if depots is not None else [
            {"id": 1, "name": "总仓", "address": "老地址", "enabled": True},
            {"id": 2, "name": "门店仓", "address": "天河路", "enabled": True},
        ]
        self._bills = bills if bills is not None else []
        self.req_paths = []

    def depots(self):
        return [dict(d) for d in self._depots]

    def master_get(self, entity, rid):
        for d in self._depots:
            if int(d["id"]) == int(rid):
                return dict(d)
        return None

    def bills(self, btype=None, sub_type=None, page_size=50, **kw):
        return [dict(b) for b in self._bills]

    def find_depot(self, name):
        for d in self._depots:
            if str(d.get("name")) == str(name):
                return dict(d), "exact"
        return None, "none"

    def find_party(self, name, ptype):
        return None, "none"

    def official_report(self, rkey, **kw):
        return {"ok": True, "report_key": rkey, "title": rkey, "total": len(self._bills),
                "rows": [dict(b) for b in self._bills], "summary": {}}

    def _req(self, path, method="GET", body=None):
        self.req_paths.append((method, path))
        return {"code": 200, "data": {"rows": []}}

    def invalidate(self, prefix=""):
        pass


class TestWp2ToolsIsolation(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self._td = tempfile.TemporaryDirectory()
        self._old = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        self.adm = permsmod.PermissionContext(login="admin", role="admin")
        self.omni_cfg = {
            "enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory", "finance",
                        "master", "report", "workflow", "system"],
            "max_tools_injected": 12,
        }
        self.mem = permsmod.PermissionContext(
            login="m", role="member", btn_codes={"1", "2"}, depot_flag=True, customer_flag=True,
            allowed_depots={1}, allowed_customers={20}, degraded=False,
        )

    def tearDown(self):
        cfgmod.DATA_DIR = self._old
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def _ctx(self, erp=None, perm_ctx=None):
        return toolsmod.ToolContext(erp=erp or _ScopedErp(), perm_ctx=perm_ctx or self.adm)

    # ---------- ① 工具去重叠：转单唯一入口 ----------
    def test_order_conversion_has_single_entry(self):
        so = toolsmod.REGISTRY.get("draft_sales_order")
        o2b = toolsmod.REGISTRY.get("draft_order_to_bill")
        blob = so.desc + " " + " ".join(so.examples)
        for kw in ("转销售出库", "转单", "转入库", "转出库", "link_number"):
            self.assertNotIn(kw, blob, f"draft_sales_order 不得再声明转单能力：{kw}")
        self.assertIn("转", o2b.desc)
        self.assertIn("订单", o2b.desc)
        # 转单问句必须命中唯一入口
        names = {s.name for s in toolsmod.REGISTRY.route("按销售订单 XSDD001 转销售出库",
                                                        perm_ctx=self.adm, omni_cfg=self.omni_cfg)}
        self.assertIn("draft_order_to_bill", names)

    # ---------- ② name / id 双支持 + reason 必填 ----------
    def test_master_tools_accept_name_or_id_and_require_reason(self):
        for name in ("draft_master_update", "draft_master_toggle"):
            sp = toolsmod.REGISTRY.get(name)
            props = sp.args_schema["properties"]
            self.assertIn("id", props)
            self.assertIn("name", props)
            self.assertNotIn("id", sp.args_schema.get("required") or [])
            self.assertIn("reason", sp.args_schema.get("required") or [])

    def test_l2_l3_tools_require_reason_in_schema(self):
        for name in ("draft_bill_audit", "draft_bill_update", "draft_order_close",
                     "draft_bill_void", "draft_finance_update"):
            sp = toolsmod.REGISTRY.get(name)
            self.assertIn("reason", sp.args_schema.get("required") or [], name)

    def test_master_update_by_name_only_resolves_id(self):
        erp = _ScopedErp()
        sp = toolsmod.REGISTRY.get("draft_master_update")
        with mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.omni_cfg):
            obs, note, extra = sp.handler(
                {"entity": "depot", "name": "门店仓", "changes": {"address": "天河路 1 号"},
                 "reason": "搬迁"}, self._ctx(erp))
        self.assertTrue(obs.get("drafted"), obs)
        self.assertEqual(extra["action_draft"]["target"]["id"], 2)
        self.assertTrue(extra["confirm_token"])

    # ---------- ③ ClarificationRequest 包装（绝不输出 action_draft） ----------
    def test_clarification_wrapped_without_action_draft(self):
        erp = _ScopedErp(depots=[
            {"id": 1, "name": "退货仓", "address": "A", "enabled": True},
            {"id": 2, "name": "退货仓", "address": "B", "enabled": True},
        ])
        sp = toolsmod.REGISTRY.get("draft_master_toggle")
        with mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.omni_cfg):
            res = sp.handler({"entity": "depot", "name": "退货仓", "enabled": False,
                              "reason": "停用"}, self._ctx(erp))
        self.assertEqual(len(res), 3)
        obs, question, extra = res
        self.assertTrue(obs["needs_clarification"])
        self.assertNotIn("action_draft", extra)
        self.assertNotIn("confirm_token", extra)
        self.assertIn("clarification", extra)
        self.assertEqual(extra["clarification"]["status"], "needs_clarification")
        self.assertTrue(question)

    # ---------- ④ SQL 工具接入 3 维度过滤 ----------
    def test_sql_tools_inject_row_level_clauses(self):
        captured = []

        def fake_run(sql, limit=200):
            captured.append(sql)
            rows = []
            if "FROM jsh_supplier" in sql:
                rows = [{"id": 20, "supplier": "永辉", "type": "客户",
                         "begin_get": 0, "begin_pay": 0, "advance_in": 0}]
            return {"columns": [], "rows": rows, "row_count": len(rows), "truncated": False}

        cases = [
            ("purchase_orders", {}, ["_di.depot_id IN (1)", "h.sub_type NOT IN"]),
            ("sales_orders", {}, ["_di.depot_id IN (1)", "h.organ_id IN (20)"]),
            ("order_fulfillment", {}, ["di.depot_id IN (1)"]),
            ("retail_summary", {}, ["_di.depot_id IN (1)", "h.organ_id IN (20)"]),
            ("stock_trace", {}, ["di.depot_id IN (1)", "h.organ_id IN (20)"]),
            ("allocation_records", {}, ["di.depot_id IN (1)", "another_depot_id"]),
            ("assemble_records", {}, ["di.depot_id IN (1)"]),
            ("stock_warning_detail", {}, ["mis.depot_id IN (1)"]),
            ("report_profit", {}, ["di.depot_id IN (1)", "h.organ_id IN (20)"]),
            ("report_inout_summary", {}, ["di.depot_id IN (1)", "jsh_material_current_stock.depot_id IN (1)"]),
            ("financial_bills", {}, ["ah.type NOT IN"]),
            ("unpaid_bills", {}, ["_di.depot_id IN (1)", "h.organ_id IN (20)"]),
            ("party_statement", {"party": "永辉"}, ["_di.depot_id IN (1)"]),
            ("bill_detail", {"number": "XSCK001"}, ["_di.depot_id IN (1)"]),
        ]
        with mock.patch("core.dbread._run", side_effect=fake_run):
            for name, args, expects in cases:
                captured.clear()
                sp = toolsmod.REGISTRY.get(name)
                sp.handler(args, self._ctx(perm_ctx=self.mem))
                blob = " ".join(captured)
                for frag in expects:
                    self.assertIn(frag, blob, f"{name} 未注入 {frag}")

    def test_admin_sql_has_no_scope_clause(self):
        captured = []

        def fake_run(sql, limit=200):
            captured.append(sql)
            return {"columns": [], "rows": [], "row_count": 0, "truncated": False}

        with mock.patch("core.dbread._run", side_effect=fake_run):
            toolsmod.REGISTRY.get("purchase_orders").handler({}, self._ctx(perm_ctx=self.adm))
        blob = " ".join(captured)
        self.assertNotIn("_di.depot_id IN", blob)
        self.assertNotIn("NOT IN ('销售'", blob)

    # ---------- ⑤ REST 双层过滤 ----------
    def test_stock_query_filters_unauthorized_depots_and_recomputes_total(self):
        erp = _ScopedErp()
        data = {"material": "可乐", "unit": "瓶",
                "by_depot": [{"depot": "总仓", "stock": 10}, {"depot": "门店仓", "stock": 999}],
                "total": 1009}
        with mock.patch("core.ask._stock_query", return_value=(data, "原句")):
            obs, note, _extra = toolsmod.REGISTRY.get("stock_query").handler({"material": "可乐"},
                                                                   self._ctx(erp, self.mem))
        self.assertEqual([r["depot"] for r in obs["by_depot"]], ["总仓"])
        self.assertEqual(obs["total"], 10)
        self.assertIn("授权仓库", note)

    def test_stock_query_clamps_unauthorized_depot_argument(self):
        erp = _ScopedErp()
        obs, note, _extra = toolsmod.REGISTRY.get("stock_query").handler(
            {"material": "可乐", "depot": "门店仓"}, self._ctx(erp, self.mem))
        self.assertIn("error", obs)
        self.assertIn("无权", obs["error"])

    def test_aggregate_rest_tools_denied_for_restricted_member(self):
        for name in ("low_stock", "stock_value", "debts", "query_bills", "today_stats",
                     "month_stats", "ops_summary", "recent_bills", "procurement_suggest",
                     "search_history", "sql_query", "db_schema"):
            obs, note, _extra = toolsmod.REGISTRY.get(name).handler({}, self._ctx(perm_ctx=self.mem))
            self.assertIn("error", obs, name)
            self.assertIn("数据权限限制", obs["error"], name)

    def test_query_bills_clamps_unauthorized_customer(self):
        class _PartyErp(_ScopedErp):
            def find_party(self, name, ptype):
                return {"id": 99, "supplier": name}, "exact"

        obs, note, _extra = toolsmod.REGISTRY.get("query_bills").handler(
            {"party": "永辉超市"}, self._ctx(_PartyErp(), self.mem))
        self.assertIn("error", obs)
        self.assertIn("无权", obs["error"])

    def test_report_official_rows_filtered_and_clamped(self):
        erp = _ScopedErp(bills=[
            {"depotId": 1, "organId": 20, "n": "ok"},
            {"depotId": 2, "organId": 20, "n": "无权仓"},
        ])
        obs, note, _extra = toolsmod.REGISTRY.get("report_official").handler(
            {"report_key": "in_detail"}, self._ctx(erp, self.mem))
        self.assertEqual([r["n"] for r in obs["rows"]], ["ok"])

        erp2 = _ScopedErp(bills=[{"n": "无维度键"}])
        obs2, _, _extra = toolsmod.REGISTRY.get("report_official").handler(
            {"report_key": "in_detail"}, self._ctx(erp2, self.mem))
        self.assertIn("error", obs2)

    def test_rest_fallback_filters_rows_when_sql_unreachable(self):
        erp = _ScopedErp(bills=[
            {"id": 1, "number": "XSDD001", "organId": 20, "depotId": 1, "status": "1",
             "organName": "永辉", "totalPrice": 100},
            {"id": 2, "number": "XSDD002", "organId": 99, "depotId": 2, "status": "1",
             "organName": "越权客户", "totalPrice": 200},
        ])
        with mock.patch("core.dbread._run", side_effect=RuntimeError("mysql down")):
            obs, note, _extra = toolsmod.REGISTRY.get("sales_orders").handler({}, self._ctx(erp, self.mem))
        self.assertEqual([r["number"] for r in obs["orders"]], ["XSDD001"])

    def test_master_search_filters_customers_and_depots(self):
        class _MasterErp(_ScopedErp):
            def suppliers(self, stype=None):
                return [{"id": 20, "supplier": "永辉"}, {"id": 99, "supplier": "越权客户"}]

        erp = _MasterErp()
        obs, _, _extra = toolsmod.REGISTRY.get("master_search").handler(
            {"entity": "customer"}, self._ctx(erp, self.mem))
        self.assertEqual([r["supplier"] for r in obs["items"]], ["永辉"])
        obs2, _, _extra = toolsmod.REGISTRY.get("master_search").handler(
            {"entity": "depot"}, self._ctx(erp, self.mem))
        self.assertEqual([r["name"] for r in obs2["items"]], ["总仓"])


if __name__ == "__main__":
    unittest.main()
