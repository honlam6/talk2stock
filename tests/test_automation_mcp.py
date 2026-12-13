#!/usr/bin/env python3
"""事件总线、通知分发、巡检调度队列与 stdio MCP Server 单测。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import events as eventsmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import mcp_server  # noqa: E402
from core import notify as notifymod  # noqa: E402
from core import scheduler as schedmod  # noqa: E402


class _FakeSchedErp(object):
    def materials(self):
        return [{"id": 1, "name": "可乐", "unit": "瓶"}]

    def suppliers(self, ptype=None):
        return [{"id": 5, "supplier": "美宜佳"}]

    def depots(self):
        return [{"id": 1, "name": "原料仓"}]

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def find_depot(self, name):
        return {"id": 1, "name": name}, "exact"

    def find_material(self, name):
        return {"id": 1, "name": name, "unit": "瓶"}, "exact"

    def default_depot_name(self, d="in"):
        return "原料仓"

    def stock(self, mid, did=None):
        return 1

    def send_msg(self, title, content, **kw):
        return {"ok": True}


class TestAutomationAndMcp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        eventsmod.clear_subscribers()

    def tearDown(self):
        eventsmod.clear_subscribers()
        cfgmod.DATA_DIR = self._old
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_event_bus_and_notify(self):
        got = []
        eventsmod.subscribe("bill.committed", got.append)
        eventsmod.emit("bill.committed", {"number": "XSCK001"})
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["payload"]["number"], "XSCK001")
        self.assertEqual(len(eventsmod.recent_events()), 1)

        rec = notifymod.dispatch("测试标题", "测试内容", erp=_FakeSchedErp(), webhooks=[])
        self.assertIn("local", rec["channels"])
        self.assertIn("erp_msg", rec["channels"])

    def test_scheduler_enqueues_only_never_commits(self):
        erp = _FakeSchedErp()
        fake_suggest = {
            "ok": True,
            "items": [{"material_id": 1, "name": "可乐", "unit": "瓶", "suggest_qty": 20, "supplier_name": "美宜佳", "last_price": 2.5}],
        }
        fake_drafts = [{
            "biz": "purchase_in", "party": "美宜佳", "depot": "原料仓",
            "items": [{"name": "可乐", "qty": 20, "unit": "瓶", "price": 2.5}],
        }]
        with mock.patch("core.procurement.suggest", return_value=fake_suggest), \
             mock.patch("core.procurement.to_drafts", return_value=fake_drafts), \
             mock.patch.object(cfgmod, "omni_config", lambda: {"enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True, "domains": ["purchase"], "webhooks": []}):
            out = schedmod.run_job_now("low_stock_restock", erp=erp)
        self.assertTrue(out["ok"])
        self.assertEqual(out["queued"], 1)
        pending = schedmod.list_pending("pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["action_draft"]["kind"], "bill.create")
        self.assertTrue(pending[0]["confirm_token"])

    def test_mcp_server_exposes_only_l0_l1_and_blocks_l2_l3(self):
        init = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "talk2stock-omni-erp")

        lst = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in lst["result"]["tools"]}
        self.assertIn("stock_query", tool_names)
        self.assertIn("draft_finance", tool_names)
        self.assertNotIn("draft_bill_audit", tool_names)
        self.assertNotIn("draft_bill_void", tool_names)

        # 强行调用 L2/L3 工具必须被拒绝
        bad = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "draft_bill_void", "arguments": {"number": "XSCK001"}},
        })
        self.assertIn("error", bad)


if __name__ == "__main__":
    unittest.main()
