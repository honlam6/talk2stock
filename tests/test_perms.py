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


if __name__ == "__main__":
    unittest.main()
