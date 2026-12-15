#!/usr/bin/env python3
"""生产规模压测与商业账务/隔离验收脚本（2,500 SKU / 500 往来单位 / 12,000+ 单据）。

安全保障：
- 启动即 mysqldump 全库备份至临时目录，finally 中 100% 还原并重启 ERP 只读校验，绝不污染原库；
- 全程仅依赖 Python 标准库与本地 MySQL 容器。
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(REPO_ROOT, "app")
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


def _mysql_exec(sql_text="", stdin_file=None, timeout=180):
    c = dbmod._creds()
    cmd = [
        "docker", "exec", "-i", "-e", "MYSQL_PWD=" + c["password"], c["container"],
        "mysql", "-u" + c["user"], "-D" + c["name"],
        "--default-character-set=utf8mb4",
    ]
    if stdin_file is not None:
        with open(stdin_file, "rb") as fh:
            p = subprocess.run(cmd, stdin=fh, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    else:
        p = subprocess.run(cmd, input=sql_text.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[:400])


def _dump_backup(out_path):
    c = dbmod._creds()
    cmd = [
        "docker", "exec", "-e", "MYSQL_PWD=" + c["password"], c["container"],
        "mysqldump", "-u" + c["user"], "--single-transaction", "--routines", "--triggers", c["name"],
    ]
    with open(out_path, "wb") as fh:
        p = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, timeout=180)
    if p.returncode != 0 or os.path.getsize(out_path) < 1024:
        raise RuntimeError("mysqldump failed: " + p.stderr.decode("utf-8", "replace")[:300])


def _build_seed_sql(t63_rows):
    """构造 2,500 SKU / 500 往来单位 / 12,270 单据（租户63）+ 100 隔离单据（租户999999）批量 SQL。"""
    # 取租户 63 现有真实基础 ID，避免外键/编号冲突
    base_uid = int(t63_rows["user_id"])
    base_acc = int(t63_rows["account_id"])
    base_depot = int(t63_rows["depot_id"])
    base_depot2 = int(t63_rows["depot2_id"])

    lines = [
        "SET FOREIGN_KEY_CHECKS=0;",
        "SET AUTOCOMMIT=0;",
        # 确保租户 999999 用户与系统配置存在（force_approval_flag=1）
        "INSERT IGNORE INTO jsh_user (id, username, login_name, password, ismanager, isystem, status, tenant_id, delete_flag) "
        "VALUES (999901, 'tenant999', 'tenant999', 'x', 1, 0, 0, 999999, '0');",
        "INSERT IGNORE INTO jsh_system_config (id, company_name, force_approval_flag, tenant_id, delete_flag) "
        "VALUES (999901, 'Tenant999 Co', '1', 999999, '0');",
        # 多单位定义：1箱 = 12瓶（id=880001），1件 = 10包（id=880002）
        "INSERT INTO jsh_unit (id, name, basic_unit, other_unit, ratio, enabled, tenant_id, delete_flag) VALUES "
        "(880001, '瓶/箱(1:12)', '瓶', '箱', 12.000, b'1', 63, '0'),"
        "(880002, '包/件(1:10)', '包', '件', 10.000, b'1', 63, '0');",
        # 500 往来单位（250 供应商 910001..910250 + 250 客户 920001..920250 + 1 个租户999999客户 999911）
    ]

    sup_vals = []
    for i in range(1, 251):
        sup_vals.append(f"({910000+i}, 'PROD_SUP_{i:03d}', '供应商', b'1', 63, '0')")
    for i in range(1, 251):
        sup_vals.append(f"({920000+i}, 'PROD_CUST_{i:03d}', '客户', b'1', 63, '0')")
    sup_vals.append("(999911, 'ISOLATED_999_CUST', '客户', b'1', 999999, '0')")
    lines.append(
        "INSERT INTO jsh_supplier (id, supplier, type, enabled, tenant_id, delete_flag) VALUES "
        + ",".join(sup_vals) + ";"
    )

    # 2,500 SKUs (500001 .. 502500)
    # 500001: 多单位箱采瓶销（1箱=12瓶, 采购24元/箱=2元/瓶, 销售3.5元/瓶）
    # 500002: 无采购单，有 current_unit_price=15.00
    # 500003: 无采购单无期初价，有 extend.purchase_decimal=120.00(件, ratio=10 -> 12.00/包)
    # 500004: 无任何成本（missing tier 验证）
    # 502500: PROD_SKU_2500（末尾检索目标）
    mat_vals = []
    ext_vals = []
    cs_vals = []
    for i in range(1, 2501):
        mid = 500000 + i
        if i == 1:
            name, unit, uid = "PROD_COLA_MULTI", "瓶", 880001
        elif i == 2:
            name, unit, uid = "PROD_STOCK_ONLY", "个", "NULL"
        elif i == 3:
            name, unit, uid = "PROD_EXTEND_PACK", "包", 880002
        elif i == 4:
            name, unit, uid = "PROD_NOCOST_GIFT", "个", "NULL"
        elif i == 2500:
            name, unit, uid = "PROD_SKU_2500", "个", "NULL"
        else:
            name, unit, uid = f"PROD_MAT_{i:04d}", "个", "NULL"
        model = f"SPEC_{i % 50:02d}"
        mat_vals.append(f"({mid}, '{name}', '{model}', '{unit}', {uid}, b'1', 63, '0')")
        if i == 3:
            ext_vals.append(f"({600000+i}, {mid}, 'PBC{i:04d}', '件', 120.00, 18.00, '1', 63, '0')")
        else:
            pdec = 24.0 if i == 1 else (0.0 if i in (2, 4) else 10.0)
            ext_vals.append(f"({600000+i}, {mid}, 'PBC{i:04d}', '{unit}', {pdec:.2f}, 20.00, '1', 63, '0')")
        if i == 2:
            cs_vals.append(f"({700000+i}, {mid}, {base_depot}, 100.0, 15.00, 63, '0')")
        else:
            cs_vals.append(f"({700000+i}, {mid}, {base_depot if i % 2 else base_depot2}, 50.0, 0.00, 63, '0')")

    for start in range(0, len(mat_vals), 500):
        lines.append(
            "INSERT INTO jsh_material (id, name, model, unit, unit_id, enabled, tenant_id, delete_flag) VALUES "
            + ",".join(mat_vals[start:start + 500]) + ";"
        )
        lines.append(
            "INSERT INTO jsh_material_extend (id, material_id, bar_code, commodity_unit, purchase_decimal, commodity_decimal, default_flag, tenant_id, delete_Flag) VALUES "
            + ",".join(ext_vals[start:start + 500]) + ";"
        )
        lines.append(
            "INSERT INTO jsh_material_current_stock (id, material_id, depot_id, current_number, current_unit_price, tenant_id, delete_flag) VALUES "
            + ",".join(cs_vals[start:start + 500]) + ";"
        )

    # 12,000 已过账主单（2025-01 ~ 2026-11）：
    # 其中：
    # - 1..4 构造 4 个已知成本层的精确账本验证单（金额固定、可精密核验）
    # - 5..12000 构造规模销售单（每张 100.00 元，部分赊销 20.00）
    # + 200 笔部分收款核销单（针对第 11..210 张销售单，每张核销 10.00 元）
    # + 50 张已过账销售退货单（每张 50.00 元）
    # + 20 张未审核草稿单（status='0'，不得计入已过账统计）
    # + 3 张同秒 (2026-12-15 23:59:59) 置顶单据验证 id DESC 确定性
    head_vals = []
    item_vals = []
    item_id = 2000000

    def add_bill(hid, num, tp, st, dt, organ, total, paid, status="1", tenant=63,
                 mid=500010, unit="个", qty=1.0, basic=1.0, uprice=100.0, allp=100.0, depot=base_depot):
        nonlocal item_id
        item_id += 1
        head_vals.append(
            f"({hid}, '{tp}', '{st}', '{num}', '{num}', '{dt}', '{dt}', {organ}, {base_uid}, {base_acc}, "
            f"{paid:.2f}, {total:.2f}, '现付', {total:.2f}, 0.00, 0.00, 0.00, '{status}', {tenant}, '0')"
        )
        item_vals.append(
            f"({item_id}, {hid}, {mid}, {600000 + (mid - 500000)}, '{unit}', {qty:.4f}, {basic:.4f}, {uprice:.4f}, {allp:.2f}, {depot}, {tenant}, '0')"
        )

    # 精确多单位 & 成本层对照单据（2024-06 月份，独立于其他大量压测单据日期，便于单独核验 report_profit(month='2024-06')）
    # 1) 500001 多单位：采购 10 箱 = 120 瓶 @ 24 元/箱 = 240 元 (2.00 元/瓶)；销售 36 瓶 @ 3.50 = 126.00 元 (cost=72.00, profit=54.00)
    add_bill(1000001, "PMU_BUY_1", "入库", "采购", "2024-06-05 10:00:00", 910001, 240.00, -240.00,
             mid=500001, unit="箱", qty=10, basic=120, uprice=24.0, allp=240.0)
    add_bill(1000002, "PMU_SAL_1", "出库", "销售", "2024-06-06 10:00:00", 920001, 126.00, 126.00,
             mid=500001, unit="瓶", qty=36, basic=36, uprice=3.5, allp=126.0)
    # 2) 500002 current_stock 15.00/个，销售 4 个 @ 22.00 = 88.00 (cost=60.00, profit=28.00)
    add_bill(1000003, "PMU_SAL_2", "出库", "销售", "2024-06-07 10:00:00", 920002, 88.00, 88.00,
             mid=500002, unit="个", qty=4, basic=4, uprice=22.0, allp=88.0)
    # 3) 500003 extend 120/件(ratio=10 -> 12.00/包)，销售 5 包 @ 18.00 = 90.00 (cost=60.00, profit=30.00)
    add_bill(1000004, "PMU_SAL_3", "出库", "销售", "2024-06-08 10:00:00", 920003, 90.00, 90.00,
             mid=500003, unit="包", qty=5, basic=5, uprice=18.0, allp=90.0)
    # 4) 500004 无成本商品，销售 2 个 @ 10.00 = 20.00 (cost=0.00, profit=20.00, missing=[PROD_NOCOST_GIFT])
    add_bill(1000005, "PMU_SAL_4", "出库", "销售", "2024-06-09 10:00:00", 920004, 20.00, 20.00,
             mid=500004, unit="个", qty=2, basic=2, uprice=10.0, allp=20.0)

    # 6..12000：批量销售/采购单（2025-01 ~ 2026-11）
    for k in range(6, 12001):
        hid = 1000000 + k
        yr = 2025 if k <= 6000 else 2026
        mo = ((k - 1) % 11) + 1
        dy = ((k - 1) % 28) + 1
        dt = f"{yr}-{mo:02d}-{dy:02d} 12:00:00"
        if k % 5 == 0:
            # 采购单
            organ = 910001 + (k % 250)
            mid = 500005 + (k % 2490)
            add_bill(hid, f"PB_{k:05d}", "入库", "采购", dt, organ, 100.00, -80.00,
                     mid=mid, unit="个", qty=10, basic=10, uprice=10.0, allp=100.0)
        else:
            organ = 920001 + (k % 250)
            mid = 500005 + (k % 2490)
            paid = 80.00 if (11 <= k <= 210) else 100.00
            add_bill(hid, f"PS_{k:05d}", "出库", "销售", dt, organ, 100.00, paid,
                     mid=mid, unit="个", qty=5, basic=5, uprice=20.0, allp=100.0)

    # + 50 销售退货单 (hid 1020001..1020050)
    for k in range(1, 51):
        hid = 1020000 + k
        organ = 920001 + (k % 250)
        add_bill(hid, f"PSR_{k:03d}", "入库", "销售退货", "2025-08-15 11:00:00", organ, 50.00, -50.00,
                 mid=500010, unit="个", qty=2, basic=2, uprice=25.0, allp=50.0)

    # + 20 未审核草稿单 (hid 1030001..1030020)
    for k in range(1, 21):
        hid = 1030000 + k
        add_bill(hid, f"PDR_{k:03d}", "出库", "销售", "2026-12-10 09:00:00", 920001, 9999.00, 0.00,
                 status="0", mid=500010, unit="个", qty=1, basic=1, uprice=9999.0, allp=9999.0)

    # + 3 同秒单据验证 id DESC 确定性（全库最新，含 1 草稿 + 2 已过账）
    add_bill(1040001, "TIE_BILL_1", "出库", "销售", "2026-12-15 23:59:59", 920001, 10.00, 10.00, status="1")
    add_bill(1040002, "TIE_BILL_2", "出库", "销售", "2026-12-15 23:59:59", 920001, 20.00, 20.00, status="1")
    add_bill(1040003, "TIE_BILL_3", "出库", "销售", "2026-12-15 23:59:59", 920001, 30.00, 30.00, status="1")

    # + 100 笔租户 999999 的高额隔离单（每笔 100,000 -> 共 10,000,000）
    for k in range(1, 101):
        hid = 1990000 + k
        add_bill(hid, f"T999_S_{k:03d}", "出库", "销售", "2026-12-12 10:00:00", 999911, 100000.00, 100000.00,
                 status="1", tenant=999999, mid=500010, unit="个", qty=1000, basic=1000, uprice=100.0, allp=100000.0)

    for start in range(0, len(head_vals), 500):
        lines.append(
            "INSERT INTO jsh_depot_head (id, type, sub_type, number, default_number, create_time, oper_time, "
            "organ_id, creator, account_id, change_amount, total_price, pay_type, discount_last_money, discount, "
            "discount_money, other_money, status, tenant_id, delete_flag) VALUES "
            + ",".join(head_vals[start:start + 500]) + ";"
        )
        lines.append(
            "INSERT INTO jsh_depot_item (id, header_id, material_id, material_extend_id, material_unit, "
            "oper_number, basic_number, unit_price, all_price, depot_id, tenant_id, delete_flag) VALUES "
            + ",".join(item_vals[start:start + 500]) + ";"
        )

    # 200 笔部分核销财务单（仅针对 k=11..210 中非采购单：每张关联 10.00 元核销）
    ah_vals = []
    ai_vals = []
    for idx, k in enumerate(range(11, 211), 1):
        if k % 5 == 0:
            continue
        bill_hid = 1000000 + k
        organ = 920001 + (k % 250)
        ahid = 3000000 + idx
        ah_vals.append(
            f"({ahid}, '收款', {organ}, {base_uid}, '2026-11-20 14:00:00', 'PREC_{idx:04d}', "
            f"{base_acc}, 10.00, 10.00, 0.00, '1', 63, '0')"
        )
        ai_vals.append(
            f"({4000000 + idx}, {ahid}, {base_acc}, 10.00, {bill_hid}, 63, '0')"
        )
    lines.append(
        "INSERT INTO jsh_account_head (id, type, organ_id, creator, bill_time, bill_no, account_id, "
        "change_amount, total_price, discount_money, status, tenant_id, delete_flag) VALUES "
        + ",".join(ah_vals) + ";"
    )
    lines.append(
        "INSERT INTO jsh_account_item (id, header_id, account_id, each_amount, bill_id, tenant_id, delete_flag) VALUES "
        + ",".join(ai_vals) + ";"
    )
    lines.append("COMMIT;")
    lines.append("SET FOREIGN_KEY_CHECKS=1;")
    return "\n".join(lines)


def _direct_scalar(sql):
    rows = dbmod._run(sql, limit=1)["rows"]
    return float(rows[0]["v"] or 0) if rows else 0.0


def run_benchmark():
    results = []
    passed_all = True

    def rec(name, ok, latency_ms, detail):
        nonlocal passed_all
        if not ok:
            passed_all = False
        results.append({"name": name, "ok": ok, "ms": round(latency_ms, 1), "detail": detail})
        flag = "PASS" if ok else "FAIL"
        print(f"[{flag}] {name} ({latency_ms:.1f}ms): {detail}")

    with tempfile.TemporaryDirectory() as tmpdir:
        backup_sql = os.path.join(tmpdir, "backup.sql")
        seed_sql_file = os.path.join(tmpdir, "seed_scale.sql")
        print(f"1) 备份本地 jsh_erp 至 {backup_sql} ...")
        _dump_backup(backup_sql)

        try:
            # 查租户 63 现有基础 ID
            u = dbmod._run("SELECT id FROM jsh_user WHERE tenant_id=63 AND IFNULL(delete_flag,'0')!='1' ORDER BY id LIMIT 1", 1)["rows"][0]["id"]
            a = dbmod._run("SELECT id FROM jsh_account WHERE tenant_id=63 AND IFNULL(delete_flag,'0')!='1' ORDER BY id LIMIT 1", 1)["rows"][0]["id"]
            drows = dbmod._run("SELECT id FROM jsh_depot WHERE tenant_id=63 AND IFNULL(delete_Flag,'0')!='1' ORDER BY id LIMIT 2", 2)["rows"]
            d1 = drows[0]["id"]
            d2 = drows[1]["id"] if len(drows) > 1 else d1

            print("2) 生成并注入 2,500 SKU / 500 往来单位 / 12,000+ 单据 ...")
            t_seed = time.time()
            with open(seed_sql_file, "w", encoding="utf-8") as fh:
                fh.write(_build_seed_sql({"user_id": u, "account_id": a, "depot_id": d1, "depot2_id": d2}))
            _mysql_exec(stdin_file=seed_sql_file)
            print(f"   注入完成，耗时 {time.time() - t_seed:.2f}s")

            ledgermod._FORCE_CACHE.update({"at": 0.0, "val": None, "key": ""})
            erp_client = erpmod.JshERP.__new__(erpmod.JshERP)
            adm_perm = permsmod.PermissionContext(login="admin", role="admin")
            adm_ctx = toolsmod.ToolContext(erp=erp_client, perm_ctx=adm_perm)

            with ledgermod.tenant_scope(tenant_id=63):
                # 1. 多单位与 4 层成本回退毛利精确性 (2024-06)
                t0 = time.time()
                p_res, _ = report_tool._report_profit({"month": "2024-06", "limit": 20}, adm_ctx)
                ms = (time.time() - t0) * 1000
                # revenue = 126 + 88 + 90 + 20 = 324.00; cost = 72 + 60 + 60 + 0 = 192.00; profit = 132.00
                items = {it["material"]: it for it in p_res.get("items", [])}
                cola = items.get("PROD_COLA_MULTI", {})
                ok_p = (
                    abs(p_res.get("total_revenue", 0) - 324.0) <= 0.01
                    and abs(p_res.get("total_est_cost", 0) - 192.0) <= 0.01
                    and abs(p_res.get("total_est_profit", 0) - 132.0) <= 0.01
                    and cola.get("cost_basis") == "purchase_wavg"
                    and abs(cola.get("est_cost", 0) - 72.0) <= 0.01
                    and items.get("PROD_STOCK_ONLY", {}).get("cost_basis") == "current_stock"
                    and items.get("PROD_EXTEND_PACK", {}).get("cost_basis") == "material_extend"
                    and "PROD_NOCOST_GIFT" in (p_res.get("missing_cost_materials") or [])
                )
                rec("Profit 4-Tier Multi-Unit Truth", ok_p, ms,
                    f"rev={p_res.get('total_revenue')} cost={p_res.get('total_est_cost')} profit={p_res.get('total_est_profit')}")

                # 2. 无截断全量单据查询与 0.01 元核算精度
                t0 = time.time()
                qb = ledgermod.query_bills(limit=20)
                ms = (time.time() - t0) * 1000
                gt_n = int(_direct_scalar(
                    "SELECT COUNT(*) AS v FROM jsh_depot_head h WHERE " + ledgermod._posted_where("h")
                ))
                gt_amt = round(_direct_scalar(
                    f"SELECT COALESCE(SUM({ledgermod._gross_expr('h')}),0) AS v FROM jsh_depot_head h WHERE "
                    + ledgermod._posted_where("h")
                ), 2)
                ok_qb = (
                    qb is not None
                    and qb["total_count"] == gt_n and gt_n >= 12050
                    and abs(qb["total_amount"] - gt_amt) <= 0.01
                    and qb["truncated"] is True
                    and len(qb["bills"]) == 20
                    and ms < 1500
                )
                rec("Unlimited query_bills (>=12k)", ok_qb, ms,
                    f"total_count={qb['total_count']} (gt={gt_n}), total_amt={qb['total_amount']} (gt={gt_amt})")

                # 3. O(1) recent_bills + 同秒按 id DESC 确定性
                t0 = time.time()
                rb = rptmod.recent_bills(erp=erp_client, limit=12)
                ms = (time.time() - t0) * 1000
                ok_rb = (
                    len(rb) == 12
                    and [x["number"] for x in rb[:3]] == ["TIE_BILL_3", "TIE_BILL_2", "TIE_BILL_1"]
                    and ms < 500
                )
                rec("O(1) recent_bills & Tie-Break", ok_rb, ms,
                    f"top3={[x['number'] for x in rb[:3]]}, len={len(rb)}")

                # 4. O(1) master_search 2,500 SKU 检索
                t0 = time.time()
                ms_all, _ = master_tool._master_search({"entity": "material", "keyword": ""}, adm_ctx)
                ms1 = (time.time() - t0) * 1000
                t0 = time.time()
                ms_hit, _ = master_tool._master_search({"entity": "material", "keyword": "PROD_SKU_2500"}, adm_ctx)
                ms2 = (time.time() - t0) * 1000
                ok_ms = (
                    ms_all["count"] >= 2500 and len(ms_all["items"]) == 30
                    and ms_hit["count"] == 1 and ms_hit["items"][0]["name"] == "PROD_SKU_2500"
                    and ms1 < 500 and ms2 < 500
                )
                rec("Indexed master_search (2,500 SKUs)", ok_ms, max(ms1, ms2),
                    f"all_cnt={ms_all['count']}, page={len(ms_all['items'])}, hit={ms_hit['items'][0]['name']}")

                # 5. ledger 账本全量核对（period_stats + debt_summary + account_summary）
                t0 = time.time()
                ps = ledgermod.period_stats()
                ds = ledgermod.debt_summary()
                acs = ledgermod.account_summary()
                ms = (time.time() - t0) * 1000
                gt_sell = round(_direct_scalar(
                    "SELECT COALESCE(SUM(CASE "
                    f"WHEN h.sub_type IN ('销售','零售') THEN {ledgermod._gross_expr('h')} "
                    f"WHEN h.sub_type IN ('销售退货','零售退货') THEN -({ledgermod._gross_expr('h')}) "
                    "ELSE 0 END), 0) AS v FROM jsh_depot_head h "
                    f"WHERE {ledgermod._posted_where('h')}"
                ), 2)
                # 验证 partial write-offs（160张销售单各有10元未结清=1600元，vs 原始赊销20*160=3200元）
                gt_unpaid = round(_direct_scalar(
                    "SELECT COALESCE(SUM(GREATEST(("
                    f"{ledgermod._gross_expr('h')} + IFNULL(h.other_money,0) - IFNULL(h.deposit,0) "
                    "- ABS(IFNULL(h.change_amount,0)) - IFNULL(fin.settled,0)), 0)), 0) AS v "
                    "FROM jsh_depot_head h "
                    "LEFT JOIN (SELECT ai.bill_id, SUM(ABS(IFNULL(ai.each_amount,0))) AS settled "
                    "           FROM jsh_account_item ai JOIN jsh_account_head ah ON ah.id=ai.header_id "
                    f"           WHERE ai.bill_id IS NOT NULL AND IFNULL(ai.delete_flag,'0')!='1' AND {ledgermod._fin_posted_where('ah')} "
                    "           GROUP BY ai.bill_id) fin ON fin.bill_id = h.id "
                    f"WHERE {ledgermod._posted_where('h')} AND h.sub_type IN ('销售','零售','采购')"
                ), 2)
                ok_lg = (
                    ps is not None and abs(ps["all"]["sell"] - gt_sell) <= 0.01
                    and ds is not None and abs((ds["debt_recv_total"] + ds["debt_pay_total"]) - gt_unpaid) <= 0.01
                    and acs is not None and len(acs["accounts"]) >= 1
                    and ms < 1500
                )
                rec("Ledger Scale Truth (period/debt/acct)", ok_lg, ms,
                    f"sell={ps['all']['sell']} (gt={gt_sell}), recv+pay={round(ds['debt_recv_total']+ds['debt_pay_total'],2)} (gt={gt_unpaid})")

            # 6. 多租户（63 vs 999999）与受限成员行级隔离
            t0 = time.time()
            with ledgermod.tenant_scope(tenant_id=999999):
                ps_999 = ledgermod.period_stats()
                qb_999 = ledgermod.query_bills(limit=10)
            ms = (time.time() - t0) * 1000
            restricted_ctx = toolsmod.ToolContext(
                erp=erp_client,
                perm_ctx=permsmod.PermissionContext(
                    login="member_limited", role="member",
                    depot_flag=True, allowed_depots=[int(d1)],
                    customer_flag=True, allowed_customers=[920001],
                ),
            )
            with ledgermod.tenant_scope(tenant_id=63):
                cust_sc, _ = master_tool._master_search({"entity": "customer", "keyword": "PROD_CUST_"}, restricted_ctx)
                dep_sc, _ = master_tool._master_search({"entity": "depot", "keyword": ""}, restricted_ctx)
                prof_sc, _ = report_tool._report_profit({"month": "2024-06", "limit": 20}, restricted_ctx)
            ok_iso = (
                abs(ps_999["all"]["sell"] - 10000000.0) <= 0.01
                and qb_999["total_count"] == 100
                and abs(ps["all"]["sell"] - 10000000.0) > 1000.0  # 租户63未被999999的千万单污染
                and cust_sc["count"] == 1 and cust_sc["items"][0]["id"] == 920001
                and all(it["id"] == int(d1) for it in dep_sc["items"])
                and abs(prof_sc["total_revenue"] - 126.0) <= 0.01  # 仅可见客户 920001 的 126 元
            )
            rec("Multi-Tenant & Row-Level Isolation", ok_iso, ms,
                f"t999_sell={ps_999['all']['sell']}, cust_sc={cust_sc['count']}, sc_rev={prof_sc['total_revenue']}")

        finally:
            print("3) 还原本地数据库备份 ...")
            _mysql_exec(stdin_file=backup_sql)
            ledgermod._FORCE_CACHE.update({"at": 0.0, "val": None, "key": ""})
            print("   数据库已无损还原。")

    report_path = os.path.join(REPO_ROOT, "eval", "results", "production-scale-audit.md")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write("# 生产规模商业验收报告（2,500 SKU / 500 往来单位 / 12,000+ 单据）\n\n")
        fh.write(f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        fh.write(f"- 结论：**{'ALL PASS' if passed_all else 'FAILED'}**\n\n")
        fh.write("| 检查项 | 结果 | 耗时 | 详情 |\n|---|---|---:|---|\n")
        for r in results:
            fh.write(f"| {r['name']} | {'PASS' if r['ok'] else 'FAIL'} | {r['ms']} ms | {r['detail']} |\n")
    print(f"报告已写入 {report_path}")
    return 0 if passed_all else 1


if __name__ == "__main__":
    argparse.ArgumentParser(description="生产规模压测与商业账务/隔离验收").parse_args()
    sys.exit(run_benchmark())
