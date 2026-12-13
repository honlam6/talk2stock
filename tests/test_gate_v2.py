#!/usr/bin/env python3
"""Gate v2 令牌签发、乐观锁、L3 确认码与防篡改单测。"""
import os
import sys
import tempfile
import unittest

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import gate as gatemod  # noqa: E402


class TestGateV2(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()

    def tearDown(self):
        cfgmod.DATA_DIR = self._old
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_l4_rejected_at_issue(self):
        with self.assertRaises(ValueError):
            gatemod.issue_v2({"kind": "sys.user"}, risk="L4")

    def test_l1_issue_and_single_use(self):
        act = {"kind": "bill.create", "risk": "L1", "payload": {"qty": 10.0}}
        tok = gatemod.issue_v2(act, risk="L1")
        # JSON 数值类型漂移（10.0 vs 10）应被 _canon 吸收
        act_rt = {"kind": "bill.create", "risk": "L1", "payload": {"qty": 10}}
        ok, _, reason = gatemod.check_v2(tok, act_rt, role="member", allowed_levels=["L1", "L2"])
        self.assertTrue(ok, reason)
        # 重放同一令牌必须被拒绝
        ok2, _, reason2 = gatemod.check_v2(tok, act_rt, role="member", allowed_levels=["L1", "L2"])
        self.assertFalse(ok2)
        self.assertIn("已", reason2)

    def test_l2_optimistic_lock_detects_concurrent_edit(self):
        before = {"id": 1, "status": "0", "remark": "old"}
        act = {"kind": "bill.audit", "risk": "L2", "before": before, "payload": {"id": 1}}
        tok = gatemod.issue_v2(act, risk="L2", before_hash=gatemod.digest_of(before))
        # 提交时若 ERP 已变成 status="1"，乐观锁必须拦下
        live_changed = {"id": 1, "status": "1", "remark": "old"}
        ok, _, reason = gatemod.check_v2(tok, act, live_before=live_changed, role="admin", allowed_levels=["L1", "L2"])
        self.assertFalse(ok)
        self.assertIn("修改", reason)

        # 未变化时应通过
        ok2, _, reason2 = gatemod.check_v2(tok, act, live_before=before, role="admin", allowed_levels=["L1", "L2"])
        self.assertTrue(ok2, reason2)

    def test_l3_requires_admin_and_exact_confirm_code(self):
        before = {"id": 9, "number": "XSCK009", "status": "0"}
        act = {"kind": "bill.void", "risk": "L3", "confirm_code": "XSCK009", "before": before}
        tok = gatemod.issue_v2(act, risk="L3", before_hash=gatemod.digest_of(before),
                               required_role="admin", confirm_code="XSCK009")
        # 非管理员拒绝
        ok_m, _, _ = gatemod.check_v2(tok, act, live_before=before, role="member",
                                      confirm_code="XSCK009", allowed_levels=["L1", "L2", "L3"])
        self.assertFalse(ok_m)
        # 确认码错误拒绝
        ok_cc, _, _ = gatemod.check_v2(tok, act, live_before=before, role="admin",
                                       confirm_code="WRONG", allowed_levels=["L1", "L2", "L3"])
        self.assertFalse(ok_cc)
        # 管理员 + 正确确认码放行
        ok_a, _, reason = gatemod.check_v2(tok, act, live_before=before, role="admin",
                                          confirm_code="XSCK009", allowed_levels=["L1", "L2", "L3"])
        self.assertTrue(ok_a, reason)


if __name__ == "__main__":
    unittest.main()
