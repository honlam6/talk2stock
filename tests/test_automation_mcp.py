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
        self.assertEqual(pending[0]["confirm_token"], "")

    def test_queue_refresh_issues_token_detects_change_and_commits(self):
        import server as srvmod
        from core import actions as actmod

        class _RefreshErp(_FakeSchedErp):
            def __init__(self):
                self.bills = {"XSCK1": {"id": 11, "number": "XSCK1", "status": "0", "totalPrice": 100, "remark": "old"}}
                self.price = 100
                self.committed = 0

            def bill_detail_by_number(self, num):
                h = self.bills.get(num)
                if not h:
                    return None
                h2 = dict(h, totalPrice=self.price)
                return {"head": h2, "items": []}

            def update_bill(self, hid, info, rows):
                self.committed += 1
                return {"ok": True, "id": hid, "number": "XSCK1"}

            def invalidate(self, prefix=""):
                pass

        erp = _RefreshErp()
        act = actmod.resolve_action("bill.update", {"number": "XSCK1", "changes": {"remark": "new"}, "reason": "改备注"}, erp=erp)
        item = schedmod.enqueue(act, source="test", confirm_token="SHOULD_BE_CLEARED")
        self.assertEqual(item["confirm_token"], "")

        omni_cfg = {"enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True, "domains": ["workflow"]}
        cfgmod.set_request_user("admin", "admin", "管理员", 1)
        try:
            # 模拟 ERP 侧金额/单价变更后 refresh -> changed 非空且新令牌可 commit
            erp.price = 150
            with mock.patch.object(srvmod, "_erp", lambda: erp), \
                 mock.patch.object(cfgmod, "omni_config", lambda cfg=None: omni_cfg):
                rf = srvmod.api_v2_tasks_refresh({}, {"task_id": item["task_id"]})
                self.assertTrue(rf["ok"], rf)
                self.assertTrue(rf["confirm_token"])
                self.assertTrue(rf["changed"], "Expected non-empty changed list after ERP price update")
                res = srvmod.api_v2_action_commit({}, {
                    "action": rf["task"]["action_draft"],
                    "confirm_token": rf["confirm_token"],
                    "task_id": item["task_id"],
                })
                self.assertTrue(res["ok"], res)
                self.assertEqual(erp.committed, 1)
        finally:
            cfgmod.set_request_user(None, "", "", None)

    def test_queue_expires_items_older_than_7_days(self):
        import time
        old_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 8 * 86400))
        it = schedmod.enqueue({"kind": "bill.create", "risk": "L1", "title": "旧任务"}, source="test")
        schedmod.update_item(it["task_id"], ts=old_ts)
        self.assertEqual(schedmod.list_pending("pending"), [])
        expired = schedmod.list_pending("expired")
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["task_id"], it["task_id"])

    def test_scheduler_per_job_interval_and_monthly_reconcile(self):
        import time
        erp = _FakeSchedErp()
        ran_jobs = []

        def fake_run(jid, erp=None):
            ran_jobs.append(jid)
            return {"ok": True, "job": jid}

        # 2026-12-01 10:00:00 (1st of month)
        t_day1 = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        # 2026-12-01 11:30:00 (+90 min -> only low_stock_restock due)
        t_day1_plus90m = t_day1 + 5400
        # 2026-12-02 11:30:00 (2nd of month -> monthly_reconcile must NOT run)
        t_day2 = t_day1 + 90000
        cfg = {"scheduler_jobs": list(schedmod.JOBS.keys())}

        with mock.patch.object(schedmod, "run_job_now", side_effect=fake_run):
            with mock.patch("core.scheduler.time.time", return_value=t_day1):
                r1 = schedmod.run_due_jobs(erp=erp, omni_cfg=cfg)
            self.assertEqual({x["job"] for x in r1}, set(schedmod.JOBS.keys()))

            ran_jobs.clear()
            with mock.patch("core.scheduler.time.time", return_value=t_day1_plus90m):
                r2 = schedmod.run_due_jobs(erp=erp, omni_cfg=cfg)
            self.assertEqual([x["job"] for x in r2], ["low_stock_restock"])

            ran_jobs.clear()
            with mock.patch("core.scheduler.time.time", return_value=t_day2):
                r3 = schedmod.run_due_jobs(erp=erp, omni_cfg=cfg)
            self.assertEqual({x["job"] for x in r3}, {"low_stock_restock", "overdue_debt_reminder", "daily_brief"})
            self.assertNotIn("monthly_reconcile", [x["job"] for x in r3])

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


class TestMcpLeastPrivilege(unittest.TestCase):
    """WP-2 T4：MCP 默认移除 sql_query/db_schema，遵守 omni.domains 与 write_levels。"""

    def setUp(self):
        from core import tools as toolsmod
        toolsmod.ensure_loaded()
        self.toolsmod = toolsmod

    def _names(self, cfg):
        with mock.patch.object(cfgmod, "omni_config", lambda _c=None: cfg):
            lst = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {t["name"] for t in lst["result"]["tools"]}

    def _call(self, name, cfg):
        with mock.patch.object(cfgmod, "omni_config", lambda _c=None: cfg):
            return mcp_server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": {}},
            })

    def test_sql_tools_not_exposed_by_default(self):
        cfg = {"domains": ["core", "inventory", "finance"], "write_levels": ["L1"]}
        names = self._names(cfg)
        self.assertNotIn("sql_query", names)
        self.assertNotIn("db_schema", names)
        self.assertIn("stock_query", names)
        for name in ("sql_query", "db_schema"):
            resp = self._call(name, cfg)
            self.assertIn("error", resp, name)
            self.assertIn("禁止", resp["error"]["message"])

    def test_sql_tools_exposed_only_with_explicit_admin_config(self):
        cfg = {"domains": ["core"], "write_levels": ["L1"],
               "mcp_allow_sql": True, "mcp_role": "admin"}
        names = self._names(cfg)
        self.assertIn("sql_query", names)
        self.assertIn("db_schema", names)
        # 仅开 mcp_allow_sql 但仍以 member 档案运行 → 仍不暴露
        cfg_member = dict(cfg, mcp_role="member")
        self.assertNotIn("sql_query", self._names(cfg_member))

    def test_read_only_and_write_levels_respected(self):
        base = {"domains": ["core", "finance", "inventory"], "write_levels": ["L1"]}
        self.assertIn("draft_finance", self._names(base))
        self.assertNotIn("draft_finance", self._names(dict(base, mcp_read_only=True)))
        self.assertNotIn("draft_finance", self._names(dict(base, write_levels=[])))
        # L2/L3 永久禁止
        self.assertNotIn("draft_bill_audit", self._names(dict(base, write_levels=["L1", "L2"])))

    def test_domains_gate_and_button_permissions(self):
        cfg = {"domains": ["inventory"], "write_levels": ["L1"]}
        names = self._names(cfg)
        self.assertIn("stock_query", names)
        self.assertNotIn("draft_finance", names)      # finance 域未开启
        self.assertNotIn("draft_master_create", names)  # 按钮权限未授予 MCP member 档案

    def test_call_side_matches_list_side(self):
        cfg = {"domains": ["inventory"], "write_levels": ["L1"]}
        resp = self._call("draft_finance", cfg)
        self.assertIn("error", resp)


if __name__ == "__main__":
    unittest.main()
