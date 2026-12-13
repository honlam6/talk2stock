#!/usr/bin/env python3
"""报表与零依赖导出工具（L0 只读）。"""
from .. import dbread as dbmod
from .. import export as exportmod
from .. import ledger as ledgermod
from . import register_tool


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="report_profit", domain="report", risk="L0", read_only=True,
    desc="统计销售收入、采购参考成本与毛利情况（按商品汇总）",
    args_schema={
        "type": "object",
        "properties": {
            "month": {"type": "string", "description": "YYYY-MM，可空查全部"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["本月销售毛利多少", "哪个商品利润最高"],
)
def _report_profit(args, ctx):
    month = str((args or {}).get("month") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    m_cond = f" AND DATE_FORMAT(h.oper_time,'%Y-%m')='{_esc(month)}'" if month else ""
    sql = (
        "SELECT m.name AS material, "
        "SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN IFNULL(di.basic_number, di.oper_number) "
        "     WHEN h.sub_type IN ('销售退货','零售退货') THEN -IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS net_sell_qty, "
        "SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN ABS(IFNULL(di.all_price,0)) "
        "     WHEN h.sub_type IN ('销售退货','零售退货') THEN -ABS(IFNULL(di.all_price,0)) ELSE 0 END) AS net_sell_amt, "
        "AVG(CASE WHEN h.sub_type='采购' AND IFNULL(di.unit_price,0)>0 THEN di.unit_price ELSE NULL END) AS avg_buy_price "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "JOIN jsh_material m ON m.id=di.material_id "
        f"WHERE {ledgermod._posted_where('h')} AND h.sub_type IN ('销售','零售','销售退货','零售退货','采购'){m_cond} "
        f"GROUP BY m.id, m.name HAVING net_sell_qty > 0 ORDER BY net_sell_amt DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        tot_rev, tot_cost = 0.0, 0.0
        for r in rows:
            qty = float(r.get("net_sell_qty") or 0)
            rev = float(r.get("net_sell_amt") or 0)
            cost_unit = float(r.get("avg_buy_price") or 0)
            # 销售明细单位可能是副单位或主单位；avg_buy_price 为主/采购行均价，缺失或明显异常时按 0 记并由 notes 提示
            est_cost = round(qty * cost_unit, 2)
            profit = round(rev - est_cost, 2)
            r["net_sell_qty"] = round(qty, 2)
            r["net_sell_amt"] = round(rev, 2)
            r["avg_buy_price"] = round(cost_unit, 2)
            r["est_cost"] = est_cost
            r["est_profit"] = profit
            tot_rev += rev
            tot_cost += est_cost
        tot_profit = round(tot_rev - tot_cost, 2)
        return {
            "month": month or "全部", "total_revenue": round(tot_rev, 2),
            "total_est_cost": round(tot_cost, 2), "total_est_profit": tot_profit,
            "items": rows,
        }, f"净销售收入 {round(tot_rev,2)} 元，估算成本 {round(tot_cost,2)} 元，估算毛利 {tot_profit} 元。"
    except Exception as e:
        return {"error": f"毛利报表统计失败：{str(e)[:120]}"}, None


@register_tool(
    name="report_inout_summary", domain="report", risk="L0", read_only=True,
    desc="按商品汇总期间入库量、出库量与当前结存（进销存汇总表口径）",
    args_schema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "默认25"},
        },
    },
    examples=["拉一份进销存汇总表", "各商品入库出库结存统计"],
)
def _report_inout_summary(args, ctx):
    limit = min(max(int((args or {}).get("limit") or 25), 1), 100)
    t = ledgermod.tenant_subquery()
    sql = (
        "SELECT m.name AS material, "
        "SUM(CASE WHEN h.type='入库' THEN IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS in_qty, "
        "SUM(CASE WHEN h.type='出库' THEN IFNULL(di.basic_number, di.oper_number) ELSE 0 END) AS out_qty, "
        "IFNULL(st.cur_stock, 0) AS current_stock "
        "FROM jsh_material m "
        "LEFT JOIN jsh_depot_item di ON di.material_id=m.id AND IFNULL(di.delete_flag,'0')!='1' "
        f"LEFT JOIN jsh_depot_head h ON h.id=di.header_id AND {ledgermod._posted_where('h')} "
        "LEFT JOIN (SELECT material_id, SUM(current_number) AS cur_stock FROM jsh_material_current_stock "
        f"  WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id={t} GROUP BY material_id) st ON st.material_id=m.id "
        f"WHERE IFNULL(m.delete_flag,'0')!='1' AND m.tenant_id={t} "
        f"GROUP BY m.id, m.name, st.cur_stock ORDER BY (in_qty + out_qty) DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "rows": rows}, f"进销存汇总返回 {len(rows)} 种商品。"
    except Exception as e:
        return {"error": f"进销存汇总失败：{str(e)[:120]}"}, None


@register_tool(
    name="report_party_rank", domain="report", risk="L0", read_only=True,
    desc="按累计采购净额/销售净额输出供应商和客户排行榜",
    args_schema={
        "type": "object",
        "properties": {"top": {"type": "integer", "description": "默认10"}},
    },
    examples=["大客户销售排行榜", "主要供应商采购排行"],
)
def _report_party_rank(args, ctx):
    top = min(max(int((args or {}).get("top") or 10), 1), 30)
    res = ledgermod.top_parties(top=top)
    if res is None:
        return {"error": "排行榜查询失败"}, None
    return res, f"已统计前 {top} 位客户与供应商净额排行。"


@register_tool(
    name="export_report", domain="report", risk="L0", read_only=True,
    desc="把指定表格数据导出成 Excel (.xlsx) 或 CSV 文件并返回下载链接",
    args_schema={
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "文件名，如 销售毛利报表.xlsx"},
            "format": {"type": "string", "description": "xlsx 或 csv"},
            "headers": {"type": "array", "items": {"type": "string"}, "description": "表头列名"},
            "rows": {"type": "array", "description": "数据行（二维数组或对象数组）"},
        },
        "required": ["headers", "rows"],
    },
    examples=["导出成 Excel 表格", "把报表导出为 xlsx 下载"],
)
def _export_report(args, ctx):
    headers = list((args or {}).get("headers") or [])
    rows = list((args or {}).get("rows") or [])
    fmt = str((args or {}).get("format") or "xlsx").lower()
    fname = str((args or {}).get("filename") or f"erp_report.{fmt}")
    if fmt == "csv":
        out = exportmod.export_csv(headers, rows, filename=fname)
    else:
        out = exportmod.export_xlsx(headers, rows, filename=fname)
    return out, f"报表已导出为 {out['filename']}（共 {out['rows']} 行），下载地址：{out['download_url']}。"
