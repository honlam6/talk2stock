#!/usr/bin/env python3
"""HTTP /api/v2/* 路由及防路径穿越、L2/L3 闸门集成单测。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import server as srvmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import export as exportmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import scheduler as schedmod  # noqa: E402


class _FakeServerErp(object):
    def __init__(self):
        self.bills = {"XSCK001": {"id": 11, "number": "XSCK001", "status": "0", "totalPrice": 100, "remark": "a"}}
        self.deleted = []

    def ensure_login(self):
        return True

    def bill_detail_by_number(self, num):
        h = self.bills.get(num)
        return {"head": dict(h), "items": []} if h else None

    def delete_bill(self, hid):
        self.deleted.append(hid)
        return {"ok": True, "id": hid}

    def set_bill_status(self, ids, status):
        return {"ok": True, "ids": ids, "status": status}

    def invalidate(self, prefix=""):
        pass


class TestServerV2(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        cfgmod.set_request_user("admin", "admin", "管理员", 1)

    def tearDown(self):
        cfgmod.set_request_user(None, "", "", None)
        cfgmod.DATA_DIR = self._old
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_v2_status_and_tools(self):
        st = srvmod.api_v2_omni_status({}, {})
        self.assertTrue(st["ok"])
        self.assertGreaterEqual(st["tool_count"], 40)
        self.assertEqual(st["facade_tool_count"], 23)

        tl = srvmod.api_v2_tools({"domain": ["finance"]}, {})
        self.assertTrue(tl["ok"])
        self.assertTrue(all(x["domain"] == "finance" for x in tl["tools"]))

    def test_v2_action_resolve_and_commit_l3_with_task_queue(self):
        erp = _FakeServerErp()
        with mock.patch.object(srvmod, "_erp", lambda: erp), \
             mock.patch.object(cfgmod, "omni_config", lambda: {
                 "enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
                 "domains": ["workflow"], "max_tools_injected": 16,
             }):
            resv = srvmod.api_v2_action_resolve({}, {"kind": "bill.void", "number": "XSCK001", "reason": "误录"})
            self.assertTrue(resv["ok"], resv.get("message"))
            item = schedmod.enqueue(resv["action"], source="test", confirm_token=resv["confirm_token"])

            # 缺 confirm_code 被拒
            bad = srvmod.api_v2_action_commit({}, {
                "action": resv["action"], "confirm_token": resv["confirm_token"],
                "confirm_code": "", "task_id": item["task_id"],
            })
            self.assertFalse(bad["ok"])
            self.assertEqual(erp.deleted, [])

            # 正确 confirm_code 放行，任务状态同步变为 committed
            ok = srvmod.api_v2_action_commit({}, {
                "action": resv["action"], "confirm_token": resv["confirm_token"],
                "confirm_code": "XSCK001", "task_id": item["task_id"],
            })
            self.assertTrue(ok["ok"], ok.get("message"))
            self.assertEqual(erp.deleted, [11])
            self.assertEqual(schedmod.get_item(item["task_id"])["status"], "committed")

    def test_v2_tasks_run_requires_admin(self):
        cfgmod.set_request_user("bob", "member", "普通成员", 2)
        res = srvmod.api_v2_tasks_run({}, {"job_id": "daily_brief"})
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("need_admin"))

    def test_export_path_guard(self):
        out = exportmod.export_xlsx(["A"], [[1]], "demo.xlsx")
        self.assertEqual(exportmod.safe_export_path(out["filename"]), out["path"])
        self.assertIsNone(exportmod.safe_export_path("../../etc/passwd"))

    def test_config_omni_and_events(self):
        bad_l4 = srvmod.api_config_omni({}, {"write_levels": ["L1", "L4"]})
        self.assertFalse(bad_l4["ok"])
        self.assertIn("L4", bad_l4["message"])

        with mock.patch.object(cfgmod, "CONFIG_PATH", os.path.join(self._td.name, "cfg.json")):
            ok = srvmod.api_config_omni({}, {"enabled": True, "write_levels": ["L1", "L2"], "max_tools_injected": 20})
            self.assertTrue(ok["ok"])
            self.assertTrue(ok["omni"]["enabled"])
            self.assertEqual(ok["omni"]["max_tools_injected"], 20)

        cfgmod.set_request_user("bob", "member", "普通成员", 2)
        denied = srvmod.api_config_omni({}, {"enabled": False})
        self.assertFalse(denied["ok"])
        self.assertTrue(denied.get("need_admin"))

        evs = srvmod.api_v2_events({}, {})
        self.assertTrue(evs["ok"])
        self.assertIn("events", evs)


if __name__ == "__main__":
    unittest.main()
