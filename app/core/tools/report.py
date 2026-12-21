#!/usr/bin/env python3
"""报表与零依赖导出工具（L0 只读）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import clamp_rest_args, register_tool, scope_rows, scoped


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="report_profit", domain="report", risk="L0", read_only=True,
    desc="统计销售收入、采购参考成本与毛利情况（按商品汇总）",
    args_schema={
        "type": "object",
        "properties": {
            "month": {"type": "string", "description": "YYYY-MM，可空查全部"},
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["本月销售毛利多少", "哪个商品利润最高", "算一下各商品的销售成本和毛利"],
    domains=["report"],
)
def _report_profit(args, ctx):
    a = args or {}
    month = str(a.get("month") or "").strip()
    bdate = str(a.get("begin_date") or "").strip()
    edate = str(a.get("end_date") or "").strip()
    limit = min(max(int(a.get("limit") or 20), 1), 100)
    m_cond = ""
    if bdate or edate:
        if bdate:
            m_cond += f" AND h.oper_time >= '{_esc(bdate)} 00:00:00'"
        if edate:
            m_cond += f" AND h.oper_time <= '{_esc(edate)} 23:59:59'"
    elif month:
        m_cond = f" AND DATE_FORMAT(h.oper_time,'%Y-%m')='{_esc(month)}'"
    sql = (
        "SELECT m.id AS material_id, m.name AS material, IFNULL(m.unit,'') AS unit, "
        "SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN IFNULL(di.basic_number, di.oper_number) "
        "     WHEN h.sub_type IN ('销售退货','零售退货') THEN -IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS net_sell_qty, "
        "SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN ABS(IFNULL(di.all_price,0)) "
        "     WHEN h.sub_type IN ('销售退货','零售退货') THEN -ABS(IFNULL(di.all_price,0)) ELSE 0 END) AS net_sell_amt, "
        "AVG(CASE WHEN h.sub_type='采购' AND IFNULL(di.unit_price,0)>0 THEN di.unit_price ELSE NULL END) AS avg_buy_price "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "JOIN jsh_material m ON m.id=di.material_id "
        f"WHERE {ledgermod._posted_where('h')} AND h.sub_type IN ('销售','零售','销售退货','零售退货','采购'){m_cond}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')}"
        f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'h.organ_id', 'h.sub_type')} "
        f"GROUP BY m.id, m.name, m.unit HAVING net_sell_qty > 0 ORDER BY net_sell_amt DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        mat_ids = [int(r["material_id"]) for r in rows if r.get("material_id") is not None]
        # 按基本单位口径逐层回退成本：
        # Tier 1: 已过账采购单加权均价 SUM(all_price) / SUM(IFNULL(basic_number, oper_number))
        # Tier 2: jsh_material_current_stock.current_unit_price（加权移动平均成本，已换算至基本单位）
        # Tier 3: jsh_material_extend.purchase_decimal（主单位参考进价，副单位按 ratio 折算）
        # Tier 4: 0 记账并在 missing_cost_materials 与 note 中显式警示
        cost_map = {}
        if mat_ids:
            id_csv = ",".join(str(i) for i in mat_ids)
            p_rows = dbmod._run(
                "SELECT di.material_id, "
                "SUM(ABS(IFNULL(di.all_price,0))) / NULLIF(SUM(IFNULL(di.basic_number, di.oper_number)), 0) AS unit_cost "
                "FROM jsh_depot_head h "
                "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
                f"WHERE {ledgermod._posted_where('h')} AND h.sub_type='采购' "
                f"AND di.material_id IN ({id_csv}) "
                "AND IFNULL(di.basic_number, di.oper_number) > 0 "
                "AND IFNULL(di.all_price, 0) > 0"
                f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')} "
                "GROUP BY di.material_id",
                limit=len(mat_ids),
            )["rows"]
            for pr in p_rows:
                mid = pr.get("material_id")
                uc = float(pr.get("unit_cost") or 0)
                if mid is not None and uc > 0:
                    cost_map[int(mid)] = (uc, "purchase_wavg")

            rem = [i for i in mat_ids if i not in cost_map]
            if rem:
                rem_csv = ",".join(str(i) for i in rem)
                cs_rows = dbmod._run(
                    "SELECT cs.material_id, "
                    "CASE WHEN SUM(CASE WHEN IFNULL(cs.current_number,0) > 0 THEN cs.current_number ELSE 0 END) > 0 "
                    "     THEN SUM(CASE WHEN IFNULL(cs.current_number,0) > 0 THEN cs.current_number * cs.current_unit_price ELSE 0 END) "
                    "          / SUM(CASE WHEN IFNULL(cs.current_number,0) > 0 THEN cs.current_number ELSE 0 END) "
                    "     ELSE AVG(cs.current_unit_price) END AS unit_cost "
                    "FROM jsh_material_current_stock cs "
                    f"WHERE cs.material_id IN ({rem_csv}) AND IFNULL(cs.delete_flag,'0')!='1' "
                    "AND IFNULL(cs.current_unit_price, 0) > 0"
                    f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'cs')} "
                    "GROUP BY cs.material_id",
                    limit=len(rem),
                )["rows"]
                for cr in cs_rows:
                    mid = cr.get("material_id")
                    uc = float(cr.get("unit_cost") or 0)
                    if mid is not None and uc > 0 and int(mid) not in cost_map:
                        cost_map[int(mid)] = (uc, "current_stock")

            rem = [i for i in mat_ids if i not in cost_map]
            if rem:
                rem_csv = ",".join(str(i) for i in rem)
                me_rows = dbmod._run(
                    "SELECT me.material_id, "
                    "CASE WHEN IFNULL(u.ratio, 0) > 0 AND me.commodity_unit = u.other_unit "
                    "     THEN me.purchase_decimal / u.ratio "
                    "     WHEN IFNULL(u.ratio_two, 0) > 0 AND me.commodity_unit = u.other_unit_two "
                    "     THEN me.purchase_decimal / u.ratio_two "
                    "     WHEN IFNULL(u.ratio_three, 0) > 0 AND me.commodity_unit = u.other_unit_three "
                    "     THEN me.purchase_decimal / u.ratio_three "
                    "     ELSE me.purchase_decimal END AS unit_cost "
                    "FROM jsh_material_extend me "
                    "JOIN jsh_material m ON m.id = me.material_id "
                    "LEFT JOIN jsh_unit u ON u.id = m.unit_id "
                    f"WHERE me.material_id IN ({rem_csv}) AND IFNULL(me.delete_Flag,'0')!='1' "
                    "AND IFNULL(me.purchase_decimal, 0) > 0 "
                    "ORDER BY CASE WHEN me.commodity_unit = COALESCE(u.basic_unit, m.unit) THEN 0 "
                    "              WHEN me.default_flag='1' THEN 1 ELSE 2 END, me.id ASC",
                    limit=max(len(rem) * 4, 20),
                )["rows"]
                for er in me_rows:
                    mid = er.get("material_id")
                    uc = float(er.get("unit_cost") or 0)
                    if mid is not None and uc > 0 and int(mid) not in cost_map:
                        cost_map[int(mid)] = (uc, "material_extend")

        tot_rev, tot_cost = 0.0, 0.0
        missing_cost_materials = []
        for idx, r in enumerate(rows, 1):
            r["rank"] = idx
            qty = float(r.get("net_sell_qty") or 0)
            rev = float(r.get("net_sell_amt") or 0)
            mid = r.get("material_id")
            if mid is not None:
                cost_unit, basis = cost_map.get(int(mid), (0.0, "missing"))
                if basis == "missing":
                    missing_cost_materials.append(str(r.get("material") or mid))
            else:
                cost_unit = float(r.get("avg_buy_price") or 0)
                basis = "avg_buy_price" if cost_unit > 0 else "missing"
            est_cost = round(qty * cost_unit, 2)
            profit = round(rev - est_cost, 2)
            r["net_sell_qty"] = round(qty, 2)
            r["net_sell_amt"] = round(rev, 2)
            r["unit_cost"] = round(cost_unit, 4)
            r["avg_buy_price"] = round(cost_unit, 2)
            r["cost_basis"] = basis
            r["est_cost"] = est_cost
            r["est_profit"] = profit
            r["gross_margin_pct"] = round(profit / rev * 100, 1) if rev else 0.0
            tot_rev += rev
            tot_cost += est_cost
        tot_profit = round(tot_rev - tot_cost, 2)
        out = {
            "month": month or "全部", "total_revenue": round(tot_rev, 2),
            "total_est_cost": round(tot_cost, 2), "total_est_profit": tot_profit,
            "items": rows,
        }
        if missing_cost_materials:
            out["missing_cost_materials"] = missing_cost_materials
        note = f"净销售收入 {round(tot_rev,2)} 元，估算成本 {round(tot_cost,2)} 元，估算毛利 {tot_profit} 元。"
        if missing_cost_materials:
            note += f" 注意：{len(missing_cost_materials)} 种商品暂无采购成本或参考进价（{', '.join(missing_cost_materials[:5])}），成本按 0 估算。"
        return out, note
    except Exception as e:
        return {"error": f"毛利报表统计失败：{str(e)[:120]}"}, None


@register_tool(
    name="report_inout_summary", domain="report", risk="L0", read_only=True,
    desc="按商品汇总期间入库量、出库量与当前结存（进销存汇总表口径）",
    args_schema={
        "type": "object",
        "properties": {
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
            "limit": {"type": "integer", "description": "默认25"},
        },
    },
    examples=["拉一份进销存汇总表", "各商品入库出库结存统计", "查看期间入库出库数量汇总"],
    domains=["report"],
)
def _report_inout_summary(args, ctx):
    a = args or {}
    bdate = str(a.get("begin_date") or "").strip()
    edate = str(a.get("end_date") or "").strip()
    limit = min(max(int(a.get("limit") or 25), 1), 100)
    d_cond = ""
    if bdate:
        d_cond += f" AND h.oper_time >= '{_esc(bdate)} 00:00:00'"
    if edate:
        d_cond += f" AND h.oper_time <= '{_esc(edate)} 23:59:59'"
    t = ledgermod.tenant_subquery()
    sql = (
        "SELECT m.name AS material, "
        "SUM(CASE WHEN h.type='入库' THEN IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS in_qty, "
        "SUM(CASE WHEN h.type='出库' THEN IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS out_qty, "
        "IFNULL(st.cur_stock, 0) AS current_stock "
        "FROM jsh_material m "
        "LEFT JOIN jsh_depot_item di ON di.material_id=m.id AND IFNULL(di.delete_flag,'0')!='1' "
        f"LEFT JOIN jsh_depot_head h ON h.id=di.header_id AND {ledgermod._posted_where('h')}{d_cond} "
        "LEFT JOIN (SELECT material_id, SUM(current_number) AS cur_stock FROM jsh_material_current_stock "
        f"  WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id={t}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'jsh_material_current_stock')} "
        "  GROUP BY material_id) st ON st.material_id=m.id "
        f"WHERE IFNULL(m.delete_flag,'0')!='1' AND m.tenant_id={t}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')}"
        f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'h.organ_id', 'h.sub_type')} "
        f"GROUP BY m.id, m.name, st.cur_stock ORDER BY (in_qty + out_qty) DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "rows": rows}, f"进销存汇总返回 {len(rows)} 种商品。"
    except Exception as e:
        return {"error": f"进销存汇总失败：{str(e)[:120]}"}, None


def _top_parties_scoped(ctx, top, begin_date="", end_date=""):
    """往来单位净额排行；指定日期区间或受限成员走带过滤的 SQL 路径。"""
    try:
        top = max(1, min(int(top), 50))
    except (TypeError, ValueError):
        top = 10
    if not scoped(ctx) and not begin_date and not end_date:
        return ledgermod.top_parties(top=top)
    pctx = getattr(ctx, "perm_ctx", None)
    d_cond = ""
    if begin_date:
        d_cond += f" AND h.oper_time >= '{_esc(begin_date)} 00:00:00'"
    if end_date:
        d_cond += f" AND h.oper_time <= '{_esc(end_date)} 23:59:59'"
    sql = (
        "SELECT h.sub_type AS st, h.organ_id, IFNULL(s.supplier,'') AS name, "
        f"SUM({ledgermod._gross_expr('h')}) AS amt "
        "FROM jsh_depot_head h "
        "LEFT JOIN jsh_supplier s ON s.id = h.organ_id "
        f"WHERE {ledgermod._posted_where('h')} AND h.organ_id IS NOT NULL{d_cond}"
        f"{permsmod.sql_depot_head_clause(pctx, 'h')}"
        f"{permsmod.sql_customer_clause(pctx, 'h.organ_id', 'h.sub_type')} "
        "GROUP BY h.organ_id, s.supplier, h.sub_type"
    )
    rows = dbmod._run(sql, limit=5000)["rows"]
    sup, cus = {}, {}
    for r in rows:
        name = str(r.get("name") or "").strip()
        if not name:
            continue
        st = str(r.get("st") or "")
        try:
            amt = float(r.get("amt") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if st in ledgermod.BUY_SUBS:
            sup[name] = sup.get(name, 0.0) + amt
        elif st in ledgermod.BUY_BACK_SUBS:
            sup[name] = sup.get(name, 0.0) - amt
        elif st in ledgermod.SELL_SUBS:
            cus[name] = cus.get(name, 0.0) + amt
        elif st in ledgermod.SELL_BACK_SUBS:
            cus[name] = cus.get(name, 0.0) - amt

    def topn(d):
        return [{"rank": i, "name": k, "amount": round(v, 2)}
                for i, (k, v) in enumerate(sorted(d.items(), key=lambda x: -x[1])[:top], 1) if v > 0]

    return {"suppliers": topn(sup), "customers": topn(cus)}


@register_tool(
    name="report_party_rank", domain="report", risk="L0", read_only=True,
    desc="按累计采购净额/销售净额输出供应商和客户排行榜",
    args_schema={
        "type": "object",
        "properties": {
            "top": {"type": "integer", "description": "默认10"},
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
        },
    },
    examples=["大客户销售排行榜", "主要供应商采购排行", "按往来单位看销售额和采购额排名"],
    domains=["report", "purchase", "sales"],
)
def _report_party_rank(args, ctx):
    a = args or {}
    top = min(max(int(a.get("top") or 10), 1), 30)
    bdate = str(a.get("begin_date") or "").strip()
    edate = str(a.get("end_date") or "").strip()
    try:
        res = _top_parties_scoped(ctx, top, begin_date=bdate, end_date=edate)
    except Exception:
        res = None
    if res is None:
        return {"error": "排行榜查询失败"}, None
    return res, f"已统计前 {top} 位客户与供应商净额排行。"


@register_tool(
    name="report_official", domain="report", risk="L0", read_only=True,
    desc="调用 jshERP 官方 14 张标准业务报表（账户统计/调拨明细/采购统计/客户对账/供应商对账/入库明细/出库明细/入库汇总/出库汇总/进销存统计/商品库存/零售统计/销售统计/库存预警），返回前 50 行与汇总行",
    args_schema={
        "type": "object",
        "properties": {
            "report_key": {
                "type": "string",
                "enum": [
                    "account_balance_report", "allocation_detail", "buy_in",
                    "customer_statement", "supplier_statement",
                    "in_detail", "out_detail", "in_summary", "out_summary",
                    "in_out_stock", "material_stock", "retail_out", "sale_out", "stock_warning",
                ],
                "description": "官方报表标识 key",
            },
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可选"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可选"},
            "depot": {"type": "string", "description": "仓库名称，可选"},
            "party": {"type": "string", "description": "往来单位名称，可选"},
            "material": {"type": "string", "description": "商品关键词，可选"},
        },
        "required": ["report_key"],
    },
    examples=[
        "拉一份官方采购统计报表",
        "查官方销售统计和零售统计报表",
        "看 jshERP 官方入库明细和出库汇总报表",
        "查官方商品库存报表与库存预警报表",
        "拉官方账户统计和调拨明细报表",
        "查官方客户对账和供应商对账报表",
    ],
    domains=["report"],
)
def _report_official(args, ctx):
    a = args or {}
    rkey = str(a.get("report_key") or "").strip()
    erp = ctx.erp
    if erp is None or not hasattr(erp, "official_report"):
        return {"error": "ERP 客户端不支持官方报表查询"}, None
    # T2⑤：REST 旁路双层过滤 —— 请求前参数钳制
    ok_p, reason_p = clamp_rest_args(ctx, depot=str(a.get("depot") or "").strip(),
                                     party=str(a.get("party") or "").strip(),
                                     is_customer=rkey in ("customer_statement", "sale_out", "retail_out"))
    if not ok_p:
        return {"error": reason_p}, None
    res = erp.official_report(
        rkey,
        begin_date=str(a.get("begin_date") or "").strip(),
        end_date=str(a.get("end_date") or "").strip(),
        depot=str(a.get("depot") or "").strip(),
        party=str(a.get("party") or "").strip(),
        material=str(a.get("material") or "").strip(),
        page_size=50,
    )
    if not res.get("ok"):
        return {"error": res.get("error") or f"官方报表 {rkey} 查询失败"}, None
    rows = (res.get("rows") or [])[:50]
    if scoped(ctx):
        # 返回后行级过滤：无法按行拆出仓库/客户的官方聚合报表，受限成员一律拒绝
        kept = scope_rows(rows, ctx, depot_key="depotId", organ_key="organId")
        if rows and not kept:
            return {"error": f"当前账号受仓库/客户数据权限限制，官方报表 {rkey} 无法按行校验归属，已拒绝返回"}, None
        rows = kept
    out = {
        "report_key": rkey,
        "title": res.get("title", rkey),
        "total": res.get("total", len(rows)),
        "returned": len(rows),
        "rows": rows,
        "summary": res.get("summary") or {},
    }
    return out, f"官方报表「{out['title']}」共 {out['total']} 条记录（已返回前 {len(rows)} 行）。"

