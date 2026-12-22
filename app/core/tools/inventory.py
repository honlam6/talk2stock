#!/usr/bin/env python3
"""仓储域只读工具（调拨、组装拆卸、批次/序列号/单品流水、按仓预警明细）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="allocation_records", domain="inventory", risk="L0", read_only=True,
    desc="查仓库调拨出库记录（调出仓、调入仓、商品、数量、时间）",
    args_schema={
        "type": "object",
        "properties": {
            "material": {"type": "string", "description": "商品名，可空"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["最近有哪些仓库调拨记录", "查调拨明细", "看仓库之间的移库调拨单"],
    domains=["inventory"],
)
def _allocation_records(args, ctx):
    mat = str((args or {}).get("material") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(h.delete_flag,'0')!='1'", "h.sub_type='调拨'", f"h.tenant_id={t}"]
    if mat:
        conds.append(f"m.name LIKE '%{_esc(mat)}%'")
    # T2④：调拨单调出仓与调入仓都必须在授权范围（include_another=True）
    dep_clause = permsmod.sql_depot_item_clause(ctx.perm_ctx, "di", include_another=True)
    if dep_clause:
        conds.append(dep_clause[5:] if dep_clause.startswith(" AND ") else dep_clause)
    sql = (
        "SELECT h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i') AS oper_time, "
        "m.name AS material, IFNULL(di.basic_number, di.oper_number) AS qty, "
        "d1.name AS from_depot, d2.name AS to_depot, h.status "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "LEFT JOIN jsh_material m ON m.id=di.material_id "
        "LEFT JOIN jsh_depot d1 ON d1.id=di.depot_id "
        "LEFT JOIN jsh_depot d2 ON d2.id=di.another_depot_id "
        f"WHERE {' AND '.join(conds)} ORDER BY h.oper_time DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "rows": rows}, f"查到 {len(rows)} 条调拨记录。"
    except Exception as e:
        return {"error": f"调拨查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="assemble_records", domain="inventory", risk="L0", read_only=True,
    desc="查组装单与拆卸单记录（含组合件与普通子件明细）",
    args_schema={
        "type": "object",
        "properties": {
            "sub_type": {"type": "string", "description": "组装单 或 拆卸单，可空查两类"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["最近有没有组装单", "查拆卸单记录", "看礼盒组装和拆卸单据"],
    domains=["inventory"],
)
def _assemble_records(args, ctx):
    sub = str((args or {}).get("sub_type") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    sub_filter = f"h.sub_type='{_esc(sub)}'" if sub in ("组装单", "拆卸单") else "h.sub_type IN ('组装单','拆卸单')"
    sql = (
        "SELECT h.sub_type, h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i') AS oper_time, "
        "m.name AS material, di.material_type AS m_type, "
        "IFNULL(di.basic_number, di.oper_number) AS qty, d.name AS depot, h.status "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "LEFT JOIN jsh_material m ON m.id=di.material_id "
        "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
        f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.tenant_id={t} AND {sub_filter}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')} "
        f"ORDER BY h.oper_time DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "rows": rows}, f"查到 {len(rows)} 条组装/拆卸明细。"
    except Exception as e:
        return {"error": f"组装/拆卸查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="stock_trace", domain="inventory", risk="L0", read_only=True,
    desc="查某商品出入库流水或按批次号/序列号追溯单据",
    args_schema={
        "type": "object",
        "properties": {
            "material": {"type": "string", "description": "商品名，可空"},
            "sn_or_batch": {"type": "string", "description": "序列号或批次号，可空"},
            "limit": {"type": "integer", "description": "默认25"},
        },
    },
    examples=["追溯可乐的出入库流水", "查序列号 SN001 去向", "按批号查库存去向"],
    domains=["inventory"],
)
def _stock_trace(args, ctx):
    mat = str((args or {}).get("material") or "").strip()
    sn_batch = str((args or {}).get("sn_or_batch") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 25), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(h.delete_flag,'0')!='1'", "IFNULL(di.delete_flag,'0')!='1'", f"h.tenant_id={t}"]
    if mat:
        conds.append(f"m.name LIKE '%{_esc(mat)}%'")
    if sn_batch:
        e = _esc(sn_batch)
        conds.append(f"(di.sn_list LIKE '%{e}%' OR di.batch_number LIKE '%{e}%')")
    for clause in (permsmod.sql_depot_item_clause(ctx.perm_ctx, "di"),
                   permsmod.sql_customer_clause(ctx.perm_ctx, "h.organ_id", "h.sub_type")):
        if clause:
            conds.append(clause[5:] if clause.startswith(" AND ") else clause)
    sql = (
        "SELECT h.number, h.type, h.sub_type, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i') AS oper_time, "
        "IFNULL(s.supplier,'') AS party, m.name AS material, d.name AS depot, "
        "IFNULL(di.basic_number, di.oper_number) AS qty, di.unit_price, di.sn_list, di.batch_number "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id "
        "LEFT JOIN jsh_material m ON m.id=di.material_id "
        "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
        "LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
        f"WHERE {' AND '.join(conds)} ORDER BY h.oper_time DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "rows": rows}, f"查到 {len(rows)} 条库存追溯流水。"
    except Exception as e:
        return {"error": f"库存追溯失败：{str(e)[:120]}"}, None


@register_tool(
    name="stock_warning_detail", domain="inventory", risk="L0", read_only=True,
    desc="按仓库查当前库存与安全库存上下限对比（含低于下限与高于上限预警）",
    args_schema={"type": "object", "properties": {}},
    examples=["各仓库安全库存上下限预警明细", "哪些货超出安全库存上限", "查看按仓超储与缺货预警"],
    domains=["inventory"],
)
def _stock_warning_detail(args, ctx):
    t = ledgermod.tenant_subquery()
    sql = (
        "SELECT m.name AS material, d.name AS depot, "
        "IFNULL(cs.current_number,0) AS stock, "
        "IFNULL(mis.low_safe_stock,0) AS low_safe, "
        "IFNULL(mis.high_safe_stock,0) AS high_safe "
        "FROM jsh_material_initial_stock mis "
        "JOIN jsh_material m ON m.id=mis.material_id AND IFNULL(m.delete_flag,'0')!='1' "
        "JOIN jsh_depot d ON d.id=mis.depot_id AND IFNULL(d.delete_flag,'0')!='1' "
        "LEFT JOIN jsh_material_current_stock cs ON cs.material_id=mis.material_id AND cs.depot_id=mis.depot_id AND IFNULL(cs.delete_flag,'0')!='1' "
        f"WHERE IFNULL(mis.delete_flag,'0')!='1' AND mis.tenant_id={t}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'mis')} "
        "AND ((IFNULL(mis.low_safe_stock,0)>0 AND IFNULL(cs.current_number,0)<mis.low_safe_stock) "
        "  OR (IFNULL(mis.high_safe_stock,0)>0 AND IFNULL(cs.current_number,0)>mis.high_safe_stock)) "
        "ORDER BY (IFNULL(cs.current_number,0) - IFNULL(mis.low_safe_stock,0)) ASC LIMIT 200"
    )
    try:
        rows = dbmod._run(sql, limit=200)["rows"]
        below_low, above_high = [], []
        for r in rows:
            stock = float(r.get("stock") or 0)
            low_safe = float(r.get("low_safe") or 0)
            high_safe = float(r.get("high_safe") or 0)
            item = dict(r)
            if low_safe > 0 and stock < low_safe:
                item["level"] = "below_low"
                item["gap"] = round(low_safe - stock, 2)
                below_low.append(item)
            if high_safe > 0 and stock > high_safe:
                item["level"] = "above_high"
                item["excess"] = round(stock - high_safe, 2)
                above_high.append(item)
        parts = [f"按仓安全线预警共 {len(rows)} 项"]
        if below_low:
            parts.append(f"低于安全下限 {len(below_low)} 项")
        if above_high:
            parts.append(f"高于安全上限 {len(above_high)} 项")
        note = "（".join([parts[0], "、".join(parts[1:]) + "）"]) if len(parts) > 1 else parts[0] + "。"
        return {
            "count": len(rows),
            "below_low_count": len(below_low),
            "above_high_count": len(above_high),
            "below_low": below_low,
            "above_high": above_high,
            "rows": rows,
        }, note
    except Exception as e:
        return {"error": f"预警明细查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="draft_transfer", domain="inventory", risk="L1", read_only=False,
    desc="起草仓库调拨单（把商品从调出仓调拨到调入仓，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "depot": {"type": "string", "description": "调出仓库"},
            "to_depot": {"type": "string", "description": "调入仓库"},
            "remark": {"type": "string"},
            "items": {
                "type": "array",
                "description": "调拨明细列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "商品名称"},
                        "qty": {"type": "number", "description": "数量"},
                        "unit": {"type": "string", "description": "单位，可选"},
                        "price": {"type": "number", "description": "单价，可选"},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
            },
        },
        "required": ["depot", "to_depot", "items"],
    },
    examples=["把 20 瓶可乐从原料仓调拨到成品仓", "新建调拨出库单", "从总仓移库 30 瓶到门店仓"],
    domains=["inventory"],
    aliases=["调拨", "移库"],
    terminal_on_draft=True,
)
def _draft_transfer(args, ctx):
    from .. import actions as actmod
    p = dict(args or {}, biz="allocation_out")
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "调拨草稿")


@register_tool(
    name="draft_assemble", domain="inventory", risk="L1", read_only=False,
    desc="起草组装单或拆卸单（含组合件与普通子件明细，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "biz": {"type": "string", "enum": ["assemble", "disassemble"],
                    "description": "assemble（组装单）或 disassemble（拆卸单）"},
            "depot": {"type": "string", "description": "仓库"},
            "remark": {"type": "string"},
            "items": {
                "type": "array",
                "description": "组装/拆卸明细列表（第1行为组合件，其余为普通子件）",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "商品名称"},
                        "qty": {"type": "number", "description": "数量"},
                        "unit": {"type": "string", "description": "单位，可选"},
                        "price": {"type": "number", "description": "单价，可选"},
                        "m_type": {"type": "string", "enum": ["组合件", "普通子件"], "description": "组合件或普通子件"},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
            },
        },
        "required": ["biz", "items"],
    },
    examples=["开一张组装单把零件组装成礼盒", "新建拆卸单", "把 10 盒礼盒拆成普通子件"],
    domains=["inventory"],
    aliases=["组装", "拆卸"],
    terminal_on_draft=True,
)
def _draft_assemble(args, ctx):
    from .. import actions as actmod
    p = dict(args or {})
    if p.get("biz") not in ("assemble", "disassemble"):
        p["biz"] = "assemble"
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "组装/拆卸草稿")


@register_tool(
    name="draft_stocktake", domain="inventory", risk="L1", read_only=False,
    desc="起草盘点录入单（两段式盘点第一阶段：记录仓库各商品实盘数量，自动对比账面库存提示盘盈盘亏；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "depot": {"type": "string", "description": "盘点仓库名称（必填）"},
            "items": {
                "type": "array",
                "description": "盘点明细列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "商品名"},
                        "actual_qty": {"type": "number", "description": "实盘数量"},
                        "qty": {"type": "number", "description": "实盘数量别名（可选）"},
                        "unit": {"type": "string", "description": "单位，可选"},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
            },
            "remark": {"type": "string", "description": "盘点备注"},
        },
        "required": ["depot", "items"],
    },
    examples=["盘点总仓，可乐实盘 70 瓶", "录入门店仓盘点单，雪碧实盘 20 瓶", "起草仓库库存盘点录入草稿"],
    domains=["inventory"],
    aliases=["盘点", "实盘"],
    terminal_on_draft=True,
)
def _draft_stocktake(args, ctx):
    from .. import actions as actmod
    p = dict(args or {}, biz="stocktake")
    if isinstance(p.get("items"), list):
        p["items"] = [
            ({**it, "actual_qty": it["qty"]} if isinstance(it, dict) and it.get("actual_qty") is None and it.get("qty") is not None else it)
            for it in p["items"]
        ]
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "盘点录入草稿",
                        obs_extra={"reverse_hint": action.get("reverse_hint", "")})


