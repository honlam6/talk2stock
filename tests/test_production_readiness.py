#!/usr/bin/env python3
"""生产就绪核心能力单测：多单位加权成本核算、无截断聚合、O(1)流水、TCP直连与动态租户隔离、主数据索引检索。"""
import os
import sys
import threading
import unittest
from unittest.mock import patch

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import dbread as dbmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import ledger as ledgermod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import report as rptmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402
from core.tools import master as master_tool  # noqa: E402
from core.tools import report as report_tool  # noqa: E402


def _admin_ctx(erp=None):
    return toolsmod.ToolContext(
        erp=erp,
        perm_ctx=permsmod.PermissionContext(login="admin", role="admin"),
    )


class TestProductionReadiness(unittest.TestCase):
    def setUp(self):
        ledgermod._FORCE_CACHE.update({"at": 0.0, "val": None, "key": ""})

    def test_report_profit_multi_unit_and_tiered_cost_fallback(self):
        """验证多单位采购(箱->瓶)按基本单位折算成本，并按 Tier1->Tier2->Tier3->missing 回退。"""
        calls = []

        def fake_run(sql, limit=200):
            calls.append(sql)
            if "GROUP BY m.id, m.name, m.unit" in sql:
                return {
                    "rows": [
                        {"material_id": 101, "material": "可乐500ml", "unit": "瓶", "net_sell_qty": 36.0, "net_sell_amt": 126.0, "avg_buy_price": 24.0},
                        {"material_id": 102, "material": "期初矿泉水", "unit": "瓶", "net_sell_qty": 10.0, "net_sell_amt": 25.0, "avg_buy_price": 0.0},
                        {"material_id": 103, "material": "参考价抽纸", "unit": "包", "net_sell_qty": 5.0, "net_sell_amt": 20.0, "avg_buy_price": 0.0},
                        {"material_id": 104, "material": "无成本赠品", "unit": "件", "net_sell_qty": 2.0, "net_sell_amt": 10.0, "avg_buy_price": 0.0},
                    ]
                }
            if "h.sub_type='采购'" in sql:
                # 101 按 24 元/箱 (1箱=12瓶) 采购，基本单位成本 = 2.00 元/瓶
                return {"rows": [{"material_id": 101, "unit_cost": 2.0}]}
            if "FROM jsh_material_current_stock cs" in sql:
                # 102 无采购单，走 current_unit_price = 1.50
                return {"rows": [{"material_id": 102, "unit_cost": 1.5}]}
            if "FROM jsh_material_extend me" in sql:
                # 103 走参考进价折算后 = 1.20
                return {"rows": [{"material_id": 103, "unit_cost": 1.2}]}
            return {"rows": []}

        with patch.object(dbmod, "_run", side_effect=fake_run), \
             patch.object(ledgermod, "force_approval", return_value=True):
            res, note = report_tool._report_profit({"limit": 10}, _admin_ctx())

        items = {it["material_id"]: it for it in res["items"]}
        self.assertEqual(items[101]["cost_basis"], "purchase_wavg")
        self.assertAlmostEqual(items[101]["est_cost"], 72.0, places=2)
        self.assertAlmostEqual(items[101]["est_profit"], 54.0, places=2)
        self.assertEqual(items[102]["cost_basis"], "current_stock")
        self.assertAlmostEqual(items[102]["est_cost"], 15.0, places=2)
        self.assertEqual(items[103]["cost_basis"], "material_extend")
        self.assertAlmostEqual(items[103]["est_cost"], 6.0, places=2)
        self.assertEqual(items[104]["cost_basis"], "missing")
        self.assertAlmostEqual(items[104]["est_cost"], 0.0, places=2)
        self.assertEqual(res["missing_cost_materials"], ["无成本赠品"])
        self.assertIn("无成本赠品", note)
        self.assertAlmostEqual(res["total_revenue"], 181.0, places=2)
        self.assertAlmostEqual(res["total_est_cost"], 93.0, places=2)
        self.assertAlmostEqual(res["total_est_profit"], 88.0, places=2)

    def test_query_bills_unlimited_sql_aggregation(self):
        """验证 query_bills 在 >5000 张单据时先做无上限 SQL 汇总，再只取展示分页。"""
        seen_sqls = []

        def fake_q(sql, limit=5000):
            seen_sqls.append((sql, limit))
            if "COUNT(*) AS agg_n" in sql:
                return [
                    {"sub_type": "销售", "agg_n": 10000, "agg_total": 500000.0},
                    {"sub_type": "销售退货", "agg_n": 500, "agg_total": 10000.0},
                    {"sub_type": "采购", "agg_n": 2000, "agg_total": 200000.0},
                ]
            if "FROM jsh_depot_head h" in sql:
                return [
                    {"id": i, "number": f"S{i}", "d": "2026-12-01", "type": "出库",
                     "sub_type": "销售", "party": "客户A", "total": 50.0, "unpaid": 10.0}
                    for i in range(1, 21)
                ]
            if "FROM jsh_depot_item di" in sql:
                return []
            return []

        with patch.object(ledgermod, "_q", side_effect=fake_q), \
             patch.object(ledgermod, "force_approval", return_value=True):
            res = ledgermod.query_bills(limit=20)

        self.assertEqual(res["total_count"], 12500)
        self.assertEqual(res["count"], 20)
        self.assertTrue(res["truncated"])
        self.assertAlmostEqual(res["total_amount"], 710000.0, places=2)
        self.assertEqual(res["sale_count"], 10000)
        self.assertEqual(res["sale_return_count"], 500)
        self.assertAlmostEqual(res["sale_net_amount"], 490000.0, places=2)
        self.assertTrue(any("LIMIT 20" in s for s, _ in seen_sqls))

    def test_account_summary_keyset_pagination_past_5000(self):
        """验证 account_summary 多账户分摊突破 5000 行键游标分页，不发生静默截断。"""
        chunk_calls = [0]

        def fake_q(sql, limit=5000):
            if "FROM jsh_account" in sql:
                return [{"id": 1, "name": "现金", "init_amt": 1000.0}]
            if "AND h.id >" in sql:
                chunk_calls[0] += 1
                if chunk_calls[0] == 1:
                    return [
                        {"id": i, "st": "销售", "ot": "2026-12-01",
                         "account_id_list": "1", "account_money_list": "1.0"}
                        for i in range(1, 5001)
                    ]
                return [
                    {"id": 5001, "st": "销售", "ot": "2026-12-01",
                     "account_id_list": "1", "account_money_list": "25.0"}
                ]
            return []

        with patch.object(ledgermod, "_q", side_effect=fake_q), \
             patch.object(ledgermod, "force_approval", return_value=True):
            res = ledgermod.account_summary()

        self.assertEqual(chunk_calls[0], 2)
        self.assertAlmostEqual(res["current"], 1000.0 + 5000.0 + 25.0, places=2)

    def test_recent_bills_o1_sql_and_tie_breaker(self):
        """验证 recent_bills 默认使用 O(1) SQL（同秒按 id DESC 稳定），REST 回退亦确定排序。"""
        fake_bills = [
            {"id": 10, "number": "B010", "operTime": "2026-12-15 10:00:00", "totalPrice": 10, "deleteFlag": "0", "status": "1"},
            {"id": 30, "number": "B030", "operTime": "2026-12-15 10:00:00", "totalPrice": 30, "deleteFlag": "0", "status": "0"},
            {"id": 20, "number": "B020", "operTime": "2026-12-15 10:00:00", "totalPrice": 20, "deleteFlag": "0", "status": "1"},
        ]
        rest_sorted = rptmod.recent_bills(bills=fake_bills, limit=3)
        self.assertEqual([b["number"] for b in rest_sorted], ["B030", "B020", "B010"])

        erp_obj = erpmod.JshERP.__new__(erpmod.JshERP)
        sql_sample = [{"number": "SQL_TOP_1", "type": "出库·销售", "party": "甲客户", "total": 99.0, "debt": 0.0, "time": "2026-12-15", "status": "已审核"}]
        with patch.object(ledgermod, "recent_bills", return_value=sql_sample) as m_sql:
            out = rptmod.recent_bills(erp=erp_obj, limit=12)
        m_sql.assert_called_once_with(limit=12)
        self.assertEqual(out[0]["number"], "SQL_TOP_1")

    def test_dbread_tcp_mode_and_docker_fallback(self):
        """验证 dbread 支持直连 TCP mysql CLI（密码走环境变量）及 Docker 默认回退。"""
        env_tcp = {
            "T2S_DB_MODE": "tcp",
            "T2S_DB_HOST": "10.0.1.8",
            "T2S_DB_PORT": "3307",
            "T2S_DB_USER": "erp_ro",
            "T2S_DB_PASS": "s3cr3t",
            "T2S_DB_NAME": "prod_erp",
        }
        with patch.dict(os.environ, env_tcp, clear=False), \
             patch.object(dbmod.cfgmod, "load", return_value={"db": {}}):
            cmd, c = dbmod._mysql_cmd()
        self.assertEqual(cmd[0], "mysql")
        self.assertIn("-h", cmd)
        self.assertIn("10.0.1.8", cmd)
        self.assertIn("3307", cmd)
        self.assertFalse(any("s3cr3t" in arg for arg in cmd))
        self.assertEqual(c["password"], "s3cr3t")

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("T2S_DB_")}
        with patch.dict(os.environ, clean_env, clear=True), \
             patch.object(dbmod.cfgmod, "load", return_value={"db": {}}):
            cmd_dk, _ = dbmod._mysql_cmd()
        self.assertEqual(cmd_dk[:2], ["docker", "exec"])

    def test_tenant_scope_concurrency_and_force_cache_isolation(self):
        """验证 tenant_scope 按并发上下文隔离租户，且 force_approval 缓存按租户 key 隔离。"""
        results = {}

        def worker(tid):
            with ledgermod.tenant_scope(tenant_id=tid):
                results[tid] = ledgermod.tenant_subquery()

        t1 = threading.Thread(target=worker, args=(63,))
        t2 = threading.Thread(target=worker, args=(999999,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(results[63], "63")
        self.assertEqual(results[999999], "999999")

        seen_q = []

        def fake_q(sql, limit=5000):
            seen_q.append(sql)
            if "tenant_id=63" in sql:
                return [{"force_approval_flag": "1"}]
            return [{"force_approval_flag": "0"}]

        with patch.object(ledgermod, "_q", side_effect=fake_q):
            with ledgermod.tenant_scope(tenant_id=63):
                self.assertTrue(ledgermod.force_approval())
                self.assertTrue(ledgermod.force_approval())
            with ledgermod.tenant_scope(tenant_id=999999):
                self.assertFalse(ledgermod.force_approval())
        self.assertEqual(len(seen_q), 2)

    def test_master_search_sql_fast_path_and_scoping(self):
        """验证 master_search 在 JshERP 下走 SQL 索引检索，保留全量 count、行级权限与 REST 回退。"""
        erp_obj = erpmod.JshERP.__new__(erpmod.JshERP)
        sqls = []

        def fake_run(sql, limit=200):
            sqls.append(sql)
            if "SELECT COUNT(*) AS n FROM jsh_supplier" in sql:
                return {"rows": [{"n": 1}]}
            if "FROM jsh_supplier s" in sql:
                return {"rows": [{"id": 20, "supplier": "限定客户A", "type": "客户", "enabled": 1}]}
            return {"rows": []}

        restricted_ctx = toolsmod.ToolContext(
            erp=erp_obj,
            perm_ctx=permsmod.PermissionContext(
                login="sales1", role="member", customer_flag=True, allowed_customers=[20],
            ),
        )
        with patch.object(dbmod, "_run", side_effect=fake_run):
            out, _ = master_tool._master_search({"entity": "customer", "keyword": "限定"}, restricted_ctx)

        self.assertEqual(out["count"], 1)
        self.assertEqual(out["items"][0]["id"], 20)
        self.assertTrue(any("s.id IN (20)" in s for s in sqls))

        # DB 异常时透明回退 REST
        erp_obj.depots = lambda: [{"id": 1, "name": "主仓"}]
        with patch.object(dbmod, "_run", side_effect=dbmod.DbError("conn refused")):
            fb_out, _ = master_tool._master_search({"entity": "depot"}, _admin_ctx(erp_obj))
        self.assertEqual(fb_out["count"], 1)
        self.assertEqual(fb_out["items"][0]["name"], "主仓")


if __name__ == "__main__":
    unittest.main()
