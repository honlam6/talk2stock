#!/usr/bin/env python3
"""jshERP 权限映射模块离线单元测试。"""
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import perms  # noqa: E402
from core.tools import ToolSpec  # noqa: E402


class _FakePermErp(object):
    def __init__(self, depot_flag="1", customer_flag="1", role_id=10,
                 depots="[1][3]", customers="[20][21]", btn='[{"funId":5,"btnStr":"1,2"}]'):
        self.depot_flag = depot_flag
        self.customer_flag = customer_flag
        self.role_id = role_id
        self.depots = depots
        self.customers = customers
        self.btn = btn

    def _req(self, path):
        if path.startswith("/systemConfig/getCurrentInfo"):
            return {"code": 200, "data": {"depotFlag": self.depot_flag, "customerFlag": self.customer_flag}}
        if "Type=UserRole" in path:
            return {"code": 200, "data": {"userBusinessList": [{"value": f"[{self.role_id}]"}]}}
        if "Type=RoleFunctions" in path:
            return {"code": 200, "data": {"userBusinessList": [{"value": "[5][6]", "btnStr": self.btn}]}}
        if "Type=UserDepot" in path:
            return {"code": 200, "data": {"userBusinessList": [{"value": self.depots}]}}
        if "Type=UserCustomer" in path:
            return {"code": 200, "data": {"userBusinessList": [{"value": self.customers}]}}
        return {"code": 200, "data": []}


class TestPerms(unittest.TestCase):
    def setUp(self):
        perms.invalidate_permissions()

    def test_parse_bracket_ids_and_btn(self):
        self.assertEqual(perms.parse_bracket_ids("[1][12][99]"), [1, 12, 99])
        self.assertEqual(perms._parse_btn_str('[{"funId":1,"btnStr":"1,2,7"}]'), {"1", "2", "7"})
        self.assertEqual(perms._parse_btn_str("1,3"), {"1", "3"})

    def test_resolve_member_permissions(self):
        erp = _FakePermErp()
        ctx = perms.resolve_permissions(erp=erp, login="alice", uid=88, role="member", force=True)
        self.assertFalse(ctx.is_admin)
        self.assertFalse(ctx.degraded)
        self.assertEqual(ctx.role_ids, [10])
        self.assertTrue(ctx.can_depot(1))
        self.assertFalse(ctx.can_depot(2))
        self.assertTrue(ctx.can_customer(20))
        self.assertFalse(ctx.can_customer(99))
        self.assertTrue(ctx.has_btn("2"))
        self.assertFalse(ctx.has_btn("7"))

    def test_degraded_member_cannot_l2_or_l3(self):
        ctx = perms.resolve_permissions(erp=None, login="bob", uid=None, role="member", force=True)
        self.assertTrue(ctx.degraded)
        cfg = {"domains": ["workflow"], "write_levels": ["L1", "L2"], "allow_l3_admin": True}
        sp_l1 = ToolSpec("t_l1", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L1", read_only=False)
        sp_l2 = ToolSpec("t_l2", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L2", read_only=False)
        sp_l3 = ToolSpec("t_l3", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L3", read_only=False)
        sp_l4 = ToolSpec("t_l4", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L4", read_only=False)
        self.assertTrue(perms.check_tool_allowed(sp_l1, ctx, cfg)[0])
        self.assertFalse(perms.check_tool_allowed(sp_l2, ctx, cfg)[0])
        self.assertFalse(perms.check_tool_allowed(sp_l3, ctx, cfg)[0])
        self.assertFalse(perms.check_tool_allowed(sp_l4, ctx, cfg)[0])

    def test_admin_can_l2_l3_never_l4(self):
        ctx = perms.PermissionContext(login="admin", role="admin")
        cfg = {"domains": ["workflow"], "write_levels": ["L1", "L2"], "allow_l3_admin": True}
        sp_l3 = ToolSpec("t_l3", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L3", read_only=False)
        sp_l4 = ToolSpec("t_l4", "workflow", "d", {"type": "object", "properties": {}}, lambda a, c: None, risk="L4", read_only=False)
        self.assertTrue(perms.check_tool_allowed(sp_l3, ctx, cfg)[0])
        self.assertFalse(perms.check_tool_allowed(sp_l4, ctx, cfg)[0])
        self.assertFalse(perms.check_action_allowed({"risk": "L4"}, ctx, cfg)[0])

    def test_action_btn_permissions_for_member_unknown_and_admin(self):
        cfg = {"domains": ["workflow", "master"], "write_levels": ["L1", "L2"], "allow_l3_admin": True}
        mem_edit = perms.PermissionContext(login="m1", role="member", btn_codes={"1"}, degraded=False)
        mem_audit = perms.PermissionContext(login="m2", role="member", btn_codes={"1", "2"}, degraded=False)
        mem_deg = perms.PermissionContext(login="m3", role="member", btn_codes={"1", "2"}, degraded=True)
        adm = perms.PermissionContext(login="admin", role="admin")

        # 仅有 btn=1 的成员不能审核（需 btn=2）
        ok1, msg1 = perms.check_action_allowed({"kind": "bill.audit", "risk": "L2"}, mem_edit, cfg)
        self.assertFalse(ok1)
        self.assertIn("按钮 2", msg1)
        # 有 btn=1,2 的成员可审核
        ok2, _ = perms.check_action_allowed({"kind": "bill.audit", "risk": "L2"}, mem_audit, cfg)
        self.assertTrue(ok2)
        # 未知 kind 一律白名单拒绝
        ok_unk, msg_unk = perms.check_action_allowed({"kind": "bill.unknown", "risk": "L1"}, adm, cfg)
        self.assertFalse(ok_unk)
        self.assertIn("未登记", msg_unk)
        # 管理员全部已知 kind 通过
        for k, r in (("bill.create", "L1"), ("bill.audit", "L2"), ("bill.unaudit", "L2"), ("bill.void", "L3")):
            self.assertTrue(perms.check_action_allowed({"kind": k, "risk": r}, adm, cfg)[0], k)
        # degraded 成员做 L2 拒绝
        ok_deg, _ = perms.check_action_allowed({"kind": "bill.audit", "risk": "L2"}, mem_deg, cfg)
        self.assertFalse(ok_deg)

    def test_default_omni_config_only_l1(self):
        from core import config as cfgmod
        default_omni = cfgmod.DEFAULTS["omni"]
        self.assertEqual(default_omni["write_levels"], ["L1"])
        self.assertFalse(default_omni["allow_l3_admin"])
        adm = perms.PermissionContext(login="admin", role="admin")
        self.assertTrue(perms.check_action_allowed({"kind": "bill.create", "risk": "L1"}, adm, default_omni)[0])
        self.assertFalse(perms.check_action_allowed({"kind": "bill.audit", "risk": "L2"}, adm, default_omni)[0])
        self.assertFalse(perms.check_action_allowed({"kind": "bill.void", "risk": "L3"}, adm, default_omni)[0])

    def test_l3_requires_authenticated_admin_unless_explicitly_allowed(self):
        from core import config as cfgmod
        cfg_l3 = {"domains": ["workflow"], "write_levels": ["L1", "L2"], "allow_l3_admin": True, "allow_l3_without_auth": False}
        cfg_l3_noauth = dict(cfg_l3, allow_l3_without_auth=True)
        act_l3 = {"kind": "bill.void", "risk": "L3"}
        # 免登录模式（current_request_user 为 None）
        cfgmod.set_request_user(None, "admin", "", None)
        try:
            ctx_noauth = perms.resolve_permissions()
            self.assertEqual(ctx_noauth.login, "__noauth__")
            ok_deny, msg = perms.check_action_allowed(act_l3, ctx_noauth, cfg_l3)
            self.assertFalse(ok_deny)
            self.assertIn("免登录模式", msg)
            # 未显式传 perm_ctx 时同样走 _effective_ctx 拦截
            self.assertFalse(perms.check_action_allowed(act_l3, None, cfg_l3)[0])
            # 显式打开 allow_l3_without_auth 才允许
            self.assertTrue(perms.check_action_allowed(act_l3, ctx_noauth, cfg_l3_noauth)[0])
            # 已登录的 admin 允许
            cfgmod.set_request_user("admin_user", "admin", "管理员", 1)
            ctx_auth_adm = perms.resolve_permissions()
            self.assertEqual(ctx_auth_adm.login, "admin_user")
            self.assertTrue(perms.check_action_allowed(act_l3, ctx_auth_adm, cfg_l3)[0])
        finally:
            cfgmod.set_request_user(None, "", "", None)


class _FunPermErp(_FakePermErp):
    """带 /function/list 动态菜单映射与单据读写的权限 ERP 假件。"""

    def __init__(self, **kw):
        super(_FunPermErp, self).__init__(**kw)
        self.functions = [
            {"id": 33, "url": "/bill/purchase_in"},
            {"id": 41, "url": "/bill/sale_out"},
            {"id": 204, "url": "/financial/money_in"},
        ]
        self.bills = {"CGRK001": {"id": 11, "number": "CGRK001", "status": "0", "totalPrice": 100, "remark": ""},
                      "XSCK001": {"id": 12, "number": "XSCK001", "status": "0", "totalPrice": 200, "remark": ""}}
        self.writes = 0

    def _req(self, path, method="GET", body=None):
        if path.startswith("/function/list"):
            return {"code": 200, "data": {"rows": list(self.functions)}}
        return super(_FunPermErp, self)._req(path)

    def bill_detail_by_number(self, number):
        h = self.bills.get(number)
        return {"head": dict(h), "items": []} if h else None

    def set_bill_status(self, ids, status):
        self.writes += 1
        return {"ok": True, "ids": ids, "status": status}

    def invalidate(self, prefix=""):
        pass


class TestPermsV6Isolation(unittest.TestCase):
    """WP-2 T3：动态 URL 域映射、跨菜单越权、0 秒撤销窗口、3 维度 SQL 与 REST 双通道。"""

    def setUp(self):
        perms.invalidate_permissions()

    def test_url_dynamic_domain_mapping(self):
        self.assertEqual(perms.domain_of_url("/bill/purchase_in"), "purchase")
        self.assertEqual(perms.domain_of_url("/bill/purchase_back"), "purchase")
        self.assertEqual(perms.domain_of_url("/bill/sale_out"), "sales")
        self.assertEqual(perms.domain_of_url("/bill/retail_out"), "sales")
        self.assertEqual(perms.domain_of_url("/bill/allocation_out"), "inventory")
        self.assertEqual(perms.domain_of_url("/bill/assemble"), "inventory")
        self.assertEqual(perms.domain_of_url("/bill/other_in"), "inventory")
        self.assertEqual(perms.domain_of_url("/financial/money_in"), "finance")
        self.assertEqual(perms.domain_of_url("/material/material"), "master")
        self.assertEqual(perms.domain_of_url("/system/vendor"), "master")
        self.assertEqual(perms.domain_of_url("/system/customer"), "master")
        self.assertEqual(perms.domain_of_url("/system/unit"), "master")
        self.assertEqual(perms.domain_of_url("/system/user"), "system")
        self.assertEqual(perms.domain_of_url(""), "")

        # 动态映射覆盖兜底映射（ERP 定制菜单后不静默失效）
        erp = _FunPermErp()
        erp.functions = [{"id": 9001, "url": "/bill/sale_order"}]
        m = perms.fetch_function_url_map(erp, force=True)
        self.assertEqual(m[9001], "/bill/sale_order")
        self.assertEqual(m[33], "/bill/purchase_in")   # 兜底仍在
        perms.invalidate_permissions()

    def test_member_domain_btn_codes_from_url(self):
        erp = _FunPermErp(btn='[{"funId":33,"btnStr":"1,2"}]')
        ctx = perms.resolve_permissions(erp=erp, login="alice", uid=88, role="member", force=True)
        self.assertEqual(ctx.domain_btn_codes.get("purchase"), {"1", "2"})
        self.assertNotIn("sales", ctx.domain_btn_codes)
        self.assertTrue(ctx.has_btn("2", domain="purchase"))
        self.assertFalse(ctx.has_btn("2", domain="sales"))
        # 无 funId 的旧 mock：回落全局 btn_codes（向后兼容）
        legacy = perms.PermissionContext(login="m", role="member", btn_codes={"1", "2"})
        self.assertTrue(legacy.has_btn("2", domain="sales"))

    def test_cross_menu_button_escalation_denied(self):
        erp = _FunPermErp(btn='[{"funId":33,"btnStr":"1,2"}]')
        ctx = perms.resolve_permissions(erp=erp, login="alice", uid=88, role="member", force=True)
        cfg = {"domains": ["workflow", "purchase", "sales"], "write_levels": ["L1", "L2"], "allow_l3_admin": True}
        ok_buy, _ = perms.check_action_allowed(
            {"kind": "bill.audit", "risk": "L2", "payload": {"number": "CGRK001"}}, ctx, cfg)
        ok_sale, msg = perms.check_action_allowed(
            {"kind": "bill.audit", "risk": "L2", "payload": {"number": "XSCK001"}}, ctx, cfg)
        self.assertTrue(ok_buy)
        self.assertFalse(ok_sale, "采购菜单按钮不得用于审核销售单")
        self.assertIn("sales", msg)

    def test_cache_ttl_is_15s(self):
        self.assertEqual(perms._CACHE_TTL, 15.0)

    def test_permission_revocation_blocks_l2_commit_within_zero_second(self):
        import tempfile
        from core import actions as actmod
        from core import config as cfgmod
        from core import gate as gatemod

        erp = _FunPermErp(btn='[{"funId":33,"btnStr":"1,2"}]')
        ctx = perms.resolve_permissions(erp=erp, login="alice", uid=88, role="member", force=True)
        cfg = {"enabled": True, "domains": ["workflow", "purchase", "sales"],
               "write_levels": ["L1", "L2"], "allow_l3_admin": True}
        act = actmod.resolve_action("bill.audit", {"number": "CGRK001", "to_status": "1", "reason": "复核"}, erp=erp)
        with tempfile.TemporaryDirectory() as td:
            old = cfgmod.DATA_DIR
            cfgmod.DATA_DIR = td
            gatemod._KEY_CACHE.clear()
            try:
                prep = actmod.prepare_action(act, perm_ctx=ctx, omni_cfg=cfg)
                self.assertTrue(prep["ok"], prep.get("message"))
                # 管理员回收审核按钮（ERP 侧立即生效）
                erp.btn = '[{"funId":33,"btnStr":"1"}]'
                res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=erp,
                                            role="member", perm_ctx=ctx, omni_cfg=cfg)
                self.assertFalse(res["ok"], "权限回收后 L2 提交必须立即被拒（0 秒撤销窗口）")
                self.assertEqual(erp.writes, 0)
            finally:
                cfgmod.DATA_DIR = old
                gatemod._KEY_CACHE.clear()
                perms.invalidate_permissions()

    def test_three_sql_dimension_constructors(self):
        mem = perms.PermissionContext(login="m", role="member", depot_flag=True, customer_flag=True,
                                      allowed_depots={1, 3}, allowed_customers={20}, degraded=False)
        adm = perms.PermissionContext(login="a", role="admin")
        self.assertEqual(perms.sql_depot_item_clause(adm), "")
        self.assertEqual(perms.sql_depot_item_clause(mem), " AND di.depot_id IN (1,3)")
        both = perms.sql_depot_item_clause(mem, item_alias="i2", include_another=True)
        self.assertIn("i2.depot_id IN (1,3)", both)
        self.assertIn("i2.another_depot_id IS NULL OR i2.another_depot_id IN (1,3)", both)
        head = perms.sql_depot_head_clause(mem, head_alias="h")
        self.assertIn("EXISTS (SELECT 1 FROM jsh_depot_item _di", head)
        self.assertIn("_di.depot_id IN (1,3)", head)
        # 客户维度：严格只约束客户，不误杀供应商/采购
        self.assertEqual(perms.sql_customer_clause(mem, "h.organ_id", "h.sub_type"),
                         " AND (h.sub_type NOT IN ('销售','销售订单','销售退货','零售','零售退货') OR h.organ_id IN (20))")
        self.assertEqual(perms.sql_customer_clause(mem, "s.id", "s.type", mode="supplier"),
                         " AND (s.type != '客户' OR s.id IN (20))")
        self.assertEqual(perms.sql_customer_clause(mem, "ah.organ_id", "ah.type", mode="account_head"),
                         " AND (ah.type NOT IN ('收款','收入','收预付款') OR ah.organ_id IN (20))")
        self.assertEqual(perms.sql_customer_clause(adm, "h.organ_id", "h.sub_type"), "")
        # 空白名单 fail-closed
        empty = perms.PermissionContext(login="m", role="member", depot_flag=True, customer_flag=True,
                                        allowed_depots=set(), allowed_customers=set(), degraded=False)
        self.assertEqual(perms.sql_depot_item_clause(empty), " AND 1=0")
        self.assertEqual(perms.sql_depot_head_clause(empty), " AND 1=0")
        self.assertEqual(perms.sql_customer_clause(empty, "h.organ_id", "h.sub_type"), " AND 1=0")

    def test_rest_params_clamp_and_row_filter(self):
        mem = perms.PermissionContext(login="m", role="member", depot_flag=True, customer_flag=True,
                                      allowed_depots={1}, allowed_customers={20}, degraded=False)
        adm = perms.PermissionContext(login="a", role="admin")
        self.assertTrue(perms.check_rest_params(adm, depot_id=9, organ_id=99, is_customer=True)[0])
        self.assertFalse(perms.check_rest_params(mem, depot_id=9)[0])
        self.assertTrue(perms.check_rest_params(mem, depot_id=1)[0])
        self.assertFalse(perms.check_rest_params(mem, organ_id=99, is_customer=True)[0])
        self.assertTrue(perms.check_rest_params(mem, organ_id=99, is_customer=False)[0])

        rows = [{"depotId": 1, "organId": 20, "n": "ok"},
                {"depotId": 2, "organId": 20, "n": "无权仓"},
                {"depotId": 1, "organId": 99, "n": "无权客户"},
                {"n": "无维度键"},
                "not-a-dict"]
        kept = perms.filter_rest_rows(rows, mem)
        self.assertEqual([r["n"] for r in kept], ["ok"])
        self.assertEqual(perms.filter_rest_rows(rows, adm), rows)
        self.assertEqual(len(perms.filter_rest_rows(rows, mem, depot_key=None, organ_key="organId")), 2)

    def test_restricted_member_cannot_use_free_sql_tools(self):
        from core.tools import ToolSpec
        cfg = {"domains": ["core"], "write_levels": ["L1"]}
        sp = ToolSpec("sql_query", "core", "d", {"type": "object", "properties": {}}, lambda a, c: None)
        sp2 = ToolSpec("db_schema", "core", "d", {"type": "object", "properties": {}}, lambda a, c: None)
        mem = perms.PermissionContext(login="m", role="member", depot_flag=True, allowed_depots={1}, degraded=False)
        free = perms.PermissionContext(login="m2", role="member", degraded=False, btn_codes={"1"})
        adm = perms.PermissionContext(login="a", role="admin")
        self.assertFalse(perms.check_tool_allowed(sp, mem, cfg)[0])
        self.assertFalse(perms.check_tool_allowed(sp2, mem, cfg)[0])
        self.assertTrue(perms.check_tool_allowed(sp, free, cfg)[0])
        self.assertTrue(perms.check_tool_allowed(sp, adm, cfg)[0])


if __name__ == "__main__":
    unittest.main()
