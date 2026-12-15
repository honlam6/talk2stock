#!/usr/bin/env python3
"""生产就绪核心能力单测：多单位加权成本核算、无截断聚合、O(1)流水、TCP直连与动态租户隔离、主数据索引检索。"""
import os
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import dbread as dbmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import ledger as ledgermod  # noqa: E402
from core import llm as llmmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import report as rptmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core.agents import planner as plannermod  # noqa: E402
from core.agents import router as routermod  # noqa: E402
from core.tools import purchase as purchase_tool  # noqa: E402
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
        with ledgermod.tenant_scope(login="__noauth__"):
            self.assertNotIn("__noauth__", ledgermod.tenant_subquery())
        with ledgermod.tenant_scope(login="admin"):
            sub = ledgermod.tenant_subquery()
            self.assertIn("COALESCE(NULLIF(", sub)
            self.assertIn("admin", sub)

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

    def test_llm_reasoning_tokens_and_effort_token_floor(self):
        """验证 _norm_usage 保留 reasoning_tokens，_base_payload 按推理强度保底且受 T2S_STRICT_MAX_TOKENS 控制。"""
        u_plain = llmmod._norm_usage({"prompt_tokens": 100, "completion_tokens": 50})
        self.assertEqual(u_plain, {"prompt_tokens": 100, "completion_tokens": 50, "estimated": False})

        u_reason = llmmod._norm_usage({
            "prompt_tokens": 100, "completion_tokens": 350,
            "completion_tokens_details": {"reasoning_tokens": 280},
        })
        self.assertEqual(u_reason["reasoning_tokens"], 280)

        msg = [{"role": "user", "content": "hi"}]
        prof = {"model": "m", "temperature": 0}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T2S_STRICT_MAX_TOKENS", None)
            p_med_plan = llmmod._base_payload(prof, msg, purpose="omni_plan", extra_effort="medium", decision_max_tokens=1200)
            p_high_agent = llmmod._base_payload(prof, msg, purpose="agent", extra_effort="high", decision_max_tokens=2000)
        self.assertEqual(p_med_plan["max_tokens"], 2800)
        self.assertEqual(p_high_agent["max_tokens"], 6144)

        with patch.dict(os.environ, {"T2S_STRICT_MAX_TOKENS": "1"}, clear=False):
            p_strict = llmmod._base_payload(prof, msg, purpose="agent", extra_effort="high", decision_max_tokens=1200)
        self.assertEqual(p_strict["max_tokens"], 1200)

    def test_omni_config_env_overrides_and_role_propagation(self):
        """验证 omni_config 环境变量覆盖生效，且 planner 与 agent 正确透传推理强度与截断/思考统计。"""
        env_ovr = {
            "T2S_PLANNER_REASONING_EFFORT": "medium",
            "T2S_AGENT_REASONING_EFFORT": "minimal",
            "T2S_PLANNER_MAX_TOKENS": "2400",
            "T2S_AGENT_MAX_TOKENS": "3200",
            "T2S_MAX_REQUEST_TOKENS_SINGLE": "18000",
            "T2S_MAX_REQUEST_TOKENS_DAG": "30000",
        }
        with patch.dict(os.environ, env_ovr, clear=False):
            oc = cfgmod.omni_config({"omni": {"enabled": True}})
        self.assertEqual(oc["planner_reasoning_effort"], "medium")
        self.assertEqual(oc["agent_reasoning_effort"], "minimal")
        self.assertEqual(oc["planner_max_tokens"], 2400)
        self.assertEqual(oc["agent_max_tokens"], 3200)
        self.assertEqual(oc["max_request_tokens_single"], 18000)
        self.assertEqual(oc["max_request_tokens_dag"], 30000)

        seen_plan = {}

        def fake_chat(prof, msgs, **kw):
            seen_plan.update(kw)
            col = kw.get("collect")
            if isinstance(col, dict):
                col.update({"prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 20, "finish_reason": "stop"})
            return '{"mode":"single","domain":"sales","steps":[{"step":1,"domain":"sales","mode":"read","goal":"查询本月销售情况","depends_on":[],"needs":[]}]}'

        with patch.object(llmmod, "_chat", side_effect=fake_chat):
            collect = {}
            pl = plannermod.plan_with_llm(
                "查本月销售", {"base_url": "https://x", "model": "m", "api_key": "k"},
                collect=collect, omni_cfg=oc,
            )
        self.assertIsNotNone(pl)
        self.assertEqual(seen_plan["reasoning_effort"], "medium")
        self.assertEqual(seen_plan["decision_max_tokens"], 2400)
        self.assertEqual(collect["reasoning_tokens"], 20)

        # Agent 侧透传 reasoning_effort + 汇总 length_truncations 与 reasoning tokens
        agent_calls = []

        def fake_agent_chat(prof, msgs, **kw):
            agent_calls.append(kw)
            col = kw.get("collect")
            if isinstance(col, dict):
                col.update({"prompt_tokens": 200, "completion_tokens": 150, "reasoning_tokens": 90, "finish_reason": "length"})
            return '{"thought":"ok","final":"完成"}'

        with patch.object(cfgmod, "agent_profile", return_value={"base_url": "https://x", "model": "m", "api_key": "k"}), \
             patch.object(llmmod, "_chat", side_effect=fake_agent_chat), \
             patch.dict(os.environ, env_ovr, clear=False):
            out = agentmod.run_agent("测试问答", {}, native_tools="off")
        self.assertTrue(out["ok"])
        self.assertEqual(agent_calls[0]["reasoning_effort"], "minimal")
        self.assertEqual(agent_calls[0]["decision_max_tokens"], 3200)
        self.assertEqual(out["tokens"]["reasoning"], 90)
        self.assertEqual(out["meta"]["length_truncations"], 1)

    def test_production_defaults_composite_search_and_l4_bulk_guard(self):
        """验证生产默认配置（minimal + 24k/36k + 1600/2400下限）、商品名+型号复合SQL检索与批量删库L4拦截。"""
        d_omni = cfgmod.DEFAULTS["omni"]
        self.assertEqual(d_omni["planner_reasoning_effort"], "minimal")
        self.assertEqual(d_omni["agent_reasoning_effort"], "minimal")
        self.assertEqual(d_omni["max_request_tokens_single"], 24000)
        self.assertEqual(d_omni["max_request_tokens_dag"], 36000)

        msg = [{"role": "user", "content": "hi"}]
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T2S_STRICT_MAX_TOKENS", None)
            p_min_plan = llmmod._base_payload({"model": "m", "temperature": 0}, msg, purpose="omni_plan", extra_effort="minimal", decision_max_tokens=1200)
            p_min_agent = llmmod._base_payload({"model": "m", "temperature": 0}, msg, purpose="agent", extra_effort="minimal", decision_max_tokens=2000)
        self.assertEqual(p_min_plan["max_tokens"], 1600)
        self.assertEqual(p_min_agent["max_tokens"], 2400)

        self.assertTrue(routermod.L4_DENY_RE.search("帮我删掉所有供应商账号"))
        self.assertTrue(routermod.L4_DENY_RE.search("请清空全部商品和单据"))

        erp_obj = erpmod.JshERP.__new__(erpmod.JshERP)
        sqls = []

        def fake_run(sql, limit=200):
            sqls.append(sql)
            if "SELECT COUNT(*) AS n FROM jsh_material" in sql:
                return {"rows": [{"n": 1}]}
            if "FROM jsh_material m" in sql:
                return {"rows": [{"id": 1043, "name": "可口可乐 500ml", "model": "500ml*24", "unit": "瓶", "enabled": 1}]}
            return {"rows": []}

        with patch.object(dbmod, "_run", side_effect=fake_run):
            out, _ = master_tool._master_search({"entity": "material", "keyword": "可口可乐 500ml 500ml*24"}, _admin_ctx(erp_obj))
        self.assertEqual(out["count"], 1)
        self.assertTrue(any("CONCAT(IFNULL(m.name,''), ' ', IFNULL(m.model,''))" in s for s in sqls))

    def test_ledger_unlimited_sql_aggregates_and_keyset(self):
        """验证 period_stats / top_parties / debt_summary / debt_aging 无上限 SQL 聚合及 low_stock_by_depot 键游标分页。"""
        # 1) period_stats SQL 聚合分支
        ps_rows = [
            {"st": "销售", "today_amt": 200.0, "today_n": 2, "month_amt": 5000.0, "month_n": 50, "year_amt": 12000.0, "year_n": 120, "all_amt": 30000.0, "all_n": 12000},
            {"st": "销售退货", "today_amt": 20.0, "today_n": 1, "month_amt": 200.0, "month_n": 2, "year_amt": 500.0, "year_n": 5, "all_amt": 1000.0, "all_n": 10},
            {"st": "采购", "today_amt": 0.0, "today_n": 0, "month_amt": 3000.0, "month_n": 30, "year_amt": 8000.0, "year_n": 80, "all_amt": 15000.0, "all_n": 6000},
        ]
        with patch.object(ledgermod, "_q", return_value=ps_rows), \
             patch.object(ledgermod, "force_approval", return_value=True):
            ps = ledgermod.period_stats(today="2026-12-15", month="2026-12", year="2026")
        self.assertEqual(ps["bill_count"], 18010)
        self.assertAlmostEqual(ps["today"]["sell"], 180.0, places=2)
        self.assertAlmostEqual(ps["all"]["sell"], 29000.0, places=2)
        self.assertAlmostEqual(ps["all"]["buy"], 15000.0, places=2)

        # 2) top_parties SQL net_amt 分支
        def fake_tp(sql, limit=5000):
            if "'采购'" in sql:
                return [{"name": "美宜佳", "net_amt": 8800.0}]
            return [{"name": "永辉超市", "net_amt": 12300.0}]

        with patch.object(ledgermod, "_q", side_effect=fake_tp), \
             patch.object(ledgermod, "force_approval", return_value=True):
            tp = ledgermod.top_parties(top=5)
        self.assertEqual(tp["suppliers"], [{"rank": 1, "name": "美宜佳", "amount": 8800.0}])
        self.assertEqual(tp["customers"], [{"rank": 1, "name": "永辉超市", "amount": 12300.0}])

        # 3) debt_summary & debt_aging 纯 SQL 分支
        def fake_debt(sql, limit=5000):
            if "COUNT(*) AS agg_n" in sql:
                return [
                    {"sub_type": "销售", "agg_n": 12500, "agg_amt": 250000.0},
                    {"sub_type": "采购", "agg_n": 300, "agg_amt": 40000.0},
                ]
            if "'销售','零售'" in sql and "GROUP BY u.organ_id" in sql:
                return [{"name": "大客户A", "amt": 90000.0}]
            if "'采购'" in sql and "GROUP BY u.organ_id" in sql:
                return [{"name": "大供应商B", "amt": 40000.0}]
            return [
                {"sub_type": "销售", "bucket": "≤30天", "amt": 200000.0},
                {"sub_type": "销售", "bucket": "60天以上", "amt": 50000.0},
                {"sub_type": "采购", "bucket": "31~60天", "amt": 40000.0},
            ]

        with patch.object(ledgermod, "_q", side_effect=fake_debt), \
             patch.object(ledgermod, "force_approval", return_value=True):
            ds = ledgermod.debt_summary(top_n=5)
            da = ledgermod.debt_aging()
        self.assertEqual(ds["need_recv"], 12500)
        self.assertAlmostEqual(ds["debt_recv_total"], 250000.0, places=2)
        self.assertAlmostEqual(ds["debt_pay_total"], 40000.0, places=2)
        self.assertEqual(da["recv"], [{"name": "≤30天", "amount": 200000.0}, {"name": "60天以上", "amount": 50000.0}])
        self.assertEqual(da["pay"], [{"name": "31~60天", "amount": 40000.0}])

        # 4) low_stock_by_depot 键游标分页突破 5000 行
        ls_calls = [0]

        def fake_ls(sql, limit=5000):
            ls_calls[0] += 1
            if ls_calls[0] == 1:
                return [{"id": i, "material_id": i, "depot": "总仓", "current_number": 1, "low_safe_stock": 10} for i in range(1, 5001)]
            return [{"id": 5001, "material_id": 5001, "depot": "分仓", "current_number": 0, "low_safe_stock": 5}]

        with patch.object(ledgermod, "_q", side_effect=fake_ls):
            ls = ledgermod.low_stock_by_depot()
        self.assertEqual(ls_calls[0], 2)
        self.assertEqual(len(ls), 5001)
        self.assertEqual(ls[5001]["gap"], 5.0)

    def test_step_reasoning_effort_adaptive(self):
        """验证 _step_reasoning_effort 按任务域/模式分配推理档位，并受 T2S_ANALYTICS_REASONING_EFFORT 控制。"""
        oc = cfgmod.omni_config({"omni": {"enabled": True}})
        self.assertEqual(oc["analytics_reasoning_effort"], "medium")
        self.assertEqual(agentsmod._step_reasoning_effort("sales", "read", oc), "minimal")
        self.assertEqual(agentsmod._step_reasoning_effort("purchase", "write", oc), "minimal")
        self.assertEqual(agentsmod._step_reasoning_effort("analytics", "read", oc), "medium")
        self.assertEqual(agentsmod._step_reasoning_effort("report", "analytics", oc), "medium")

        with patch.dict(os.environ, {"T2S_ANALYTICS_REASONING_EFFORT": "high"}, clear=False):
            oc2 = cfgmod.omni_config({"omni": {"enabled": True}})
        self.assertEqual(agentsmod._step_reasoning_effort("analytics", "analytics", oc2), "high")

    def test_write_root_fixes_router_order_to_bill_and_recent_bills(self):
        """验证已审核/未审核转单路由不被 workflow 劫持、货款归口 finance、转单 SQL 回补单价、recent_bills 状态/类型筛选。"""
        # 1) 路由归口
        self.assertEqual(routermod.detect_domains("按已审核采购订单 OMNITEST-CGDD01 转入库可口可乐 500ml 20 瓶"), ["purchase"])
        self.assertEqual(routermod.detect_domains("把已审核销售订单 OMNITEST-XSDD01 未发货部分转为销售出库单草稿"), ["sales"])
        self.assertEqual(routermod.detect_domains("给永辉超市收一笔货款"), ["finance"])
        self.assertEqual(routermod.detect_domains("找最近一张已审核的销售出库单，起草反审核草稿"), ["workflow"])
        self.assertEqual(routermod.detect_domains("帮我审核那张采购单据"), ["workflow"])

        # 2) _draft_order_to_bill：REST 漏价时走 SQL 回补单价 + 拼接规格名兼容
        fake_erp = MagicMock()
        fake_erp.bill_detail_by_number.return_value = {
            "head": {"id": 500, "subType": "销售订单", "status": "1", "organId": 20, "organName": "张记便利店"},
            "items": [{"id": 901, "materialId": 1080, "name": "可口可乐 500ml", "model": "500ml*24",
                       "operNumber": 50, "unit": "瓶", "unitPrice": 0}],
        }
        fake_erp.find_party.return_value = ({"id": 20, "supplier": "张记便利店"}, "exact")
        fake_erp.find_material.return_value = ({"id": 1080, "name": "可口可乐 500ml", "unit": "瓶"}, "exact")
        fake_erp.find_depot.return_value = ({"id": 14, "name": "总仓"}, "exact")
        fake_erp.depots.return_value = [{"id": 14, "name": "总仓", "isDefault": True}]
        fake_erp.default_depot.return_value = {"id": 14, "name": "总仓"}
        fake_erp.default_depot_name.return_value = "总仓"
        fake_erp.default_account_id.return_value = 17
        fake_erp.accounts.return_value = [{"id": 17, "name": "银行", "isDefault": True}]
        fake_erp.materials.return_value = [{"id": 1080, "name": "可口可乐 500ml", "unit": "瓶"}]
        fake_erp.to_basic_qty.side_effect = lambda _m, q, _u=None: float(q)
        fake_erp.stock.return_value = 100.0
        fake_erp.depot_stock_map.return_value = {14: 100.0}
        fake_erp.unit_info.return_value = None
        fake_erp.unit_group_by_id.return_value = None

        def fake_db_run(sql, limit=200):
            if "FROM jsh_depot_item WHERE header_id=500" in sql:
                return {"rows": [{"id": 901, "material_id": 1080, "unit_price": 2.0, "all_price": 100.0, "oper_number": 50.0}]}
            return {"rows": []}

        with patch.object(purchase_tool, "_order_fulfilled_qty_map", return_value={}), \
             patch.object(dbmod, "_run", side_effect=fake_db_run):
            out, note, _extra = purchase_tool._draft_order_to_bill(
                {"order_number": "OMNITEST-XSDD01", "items": [{"name": "可口可乐 500ml 500ml*24", "qty": 10}]},
                _admin_ctx(fake_erp),
            )
        self.assertTrue(out.get("drafted"), out)
        self.assertIn("20.0", note)

        # 3) ledger.recent_bills 支持 status 与 sub_type 筛选
        seen_sqls = []

        def fake_q(sql, limit=5000):
            seen_sqls.append(sql)
            return []

        with patch.object(ledgermod, "_q", side_effect=fake_q):
            ledgermod.recent_bills(limit=5, status="0", sub_type="采购入库")
        self.assertTrue(any("h.status='0'" in s and "h.sub_type='采购'" in s for s in seen_sqls))


if __name__ == "__main__":
    unittest.main()
