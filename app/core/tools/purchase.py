#!/usr/bin/env python3
"""采购域工具（请购单、采购订单、订单履约查询；写草稿在 P3 补充）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from . import register_tool


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="purchase_orders", domain="purchase", risk="L0", read_only=True,
    desc="查请购单或采购订单列表与进度（未审核/已审核/部分采购/已完成）",
    args_schema={
        "type": "object",
        "properties": {
            "sub_type": {"type": "string", "description": "采购订单 或 请购单，可空查两类"},
            "party": {"type": "string", "description": "供应商名称，可空"},
            "status": {"type": "string", "description": "0未审核/1已审核/2已完成/3部分完成，可空"},
            "limit": {"type": "integer", "description": "返回上限，默认20"},
        },
    },
    examples=["有哪些未完成的采购订单", "查请购单进度", "某供应商的采购订单"],
)
def _purchase_orders(args, ctx):
    sub = str((args or {}).get("sub_type") or "").strip()
    party = str((args or {}).get("party") or "").strip()
    status = str((args or {}).get("status") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = [f"IFNULL(h.delete_flag,'0')!='1'", f"h.tenant_id={t}"]
    if sub in ("采购订单", "请购单"):
        conds.append(f"h.sub_type='{_esc(sub)}'")
    else:
        conds.append("h.sub_type IN ('采购订单','请购单')")
    if party:
        conds.append(f"s.supplier LIKE '%{_esc(party)}%'")
    if status in ("0", "1", "2", "3"):
        conds.append(f"h.status='{status}'")
    sql = (
        "SELECT h.id, h.sub_type, h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i') AS oper_time, "
        "IFNULL(s.supplier,'') AS party, ABS(IFNULL(h.total_price,0)) AS amount, "
        "ABS(IFNULL(h.deposit,0)) AS deposit, h.status, h.purchase_status, h.link_apply, h.remark "
        "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
        f"WHERE {' AND '.join(conds)} ORDER BY h.oper_time DESC, h.id DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        data = {"count": len(rows), "orders": rows}
        return data, f"查到 {len(rows)} 张采购订单/请购单。"
    except Exception:
        # SQL 不可达时退回 REST
        erp = ctx.erp
        if erp is not None and hasattr(erp, "bills"):
            subs = [sub] if sub in ("采购订单", "请购单") else ["采购订单", "请购单"]
            rows = []
            for st in subs:
                for r in (erp.bills(btype="其它", sub_type=st, page_size=limit) or []):
                    if party and party not in str(r.get("organName") or ""):
                        continue
                    if status and str(r.get("status")) != status:
                        continue
                    rows.append({
                        "id": r.get("id"), "sub_type": st, "number": r.get("number"),
                        "oper_time": r.get("operTimeStr") or r.get("operTime"),
                        "party": r.get("organName") or "", "amount": r.get("totalPrice"),
                        "status": r.get("status"),
                    })
            return {"count": len(rows[:limit]), "orders": rows[:limit]}, f"查到 {len(rows[:limit])} 张采购订单/请购单。"
        return {"count": 0, "orders": [], "error": "无法读取订单列表"}, None


@register_tool(
    name="order_fulfillment", domain="purchase", risk="L0", read_only=True,
    desc="查采购订单或销售订单的履约情况（订单数、已入/出库数、未到货/未发货差额）",
    args_schema={
        "type": "object",
        "properties": {
            "order_type": {"type": "string", "description": "采购订单 或 销售订单，默认采购订单"},
            "number": {"type": "string", "description": "订单编号，可空"},
        },
    },
    examples=["采购订单到货进度", "订单还差多少没交货", "销售订单履约率"],
)
def _order_fulfillment(args, ctx):
    otype = str((args or {}).get("order_type") or "采购订单").strip()
    if otype not in ("采购订单", "销售订单"):
        otype = "采购订单"
    num = str((args or {}).get("number") or "").strip()
    down_sub = "采购" if otype == "采购订单" else "销售"
    t = ledgermod.tenant_subquery()
    extra = f" AND h.number='{_esc(num)}'" if num else ""
    sql = (
        "SELECT h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS oper_date, "
        "IFNULL(s.supplier,'') AS party, h.status, "
        "SUM(IFNULL(di.basic_number, di.oper_number)) AS ordered_qty, "
        "IFNULL(done.done_qty, 0) AS fulfilled_qty "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
        "LEFT JOIN ("
        "  SELECT h2.link_number, SUM(IFNULL(i2.basic_number, i2.oper_number)) AS done_qty "
        "  FROM jsh_depot_head h2 JOIN jsh_depot_item i2 ON i2.header_id=h2.id "
        f"  WHERE IFNULL(h2.delete_flag,'0')!='1' AND IFNULL(i2.delete_flag,'0')!='1' "
        f"    AND h2.sub_type='{down_sub}' AND h2.tenant_id={t} "
        "  GROUP BY h2.link_number"
        ") done ON done.link_number=h.number "
        f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.sub_type='{otype}' AND h.tenant_id={t}{extra} "
        "GROUP BY h.id, h.number, oper_date, party, h.status, done.done_qty "
        "ORDER BY h.oper_time DESC LIMIT 30"
    )
    try:
        rows = dbmod._run(sql, limit=30)["rows"]
        for r in rows:
            oq = float(r.get("ordered_qty") or 0)
            fq = float(r.get("fulfilled_qty") or 0)
            r["pending_qty"] = round(max(oq - fq, 0.0), 3)
        return {"order_type": otype, "count": len(rows), "rows": rows}, f"查到 {len(rows)} 张{otype}的履约进度。"
    except Exception as e:
        return {"error": f"履约查询失败：{str(e)[:120]}"}, None


def _draft_action_ret(action, ctx, desc_word):
    from .. import actions as actmod
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "起草校验失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "warnings": prep["action"]["warnings"],
           "needs_user_confirm": True}
    return obs, f"已生成{desc_word}草稿（待人工确认）：{prep['action']['summary']}。", extra


@register_tool(
    name="draft_purchase_order", domain="purchase", risk="L1", read_only=False,
    desc="起草请购单或采购订单（支持订金与关联请购单号，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "biz": {"type": "string", "description": "purchase_apply（请购单）或 purchase_order（采购订单）"},
            "party": {"type": "string", "description": "供应商名称（采购订单必填，请购单可空）"},
            "depot": {"type": "string", "description": "仓库名，可空"},
            "deposit": {"type": "number", "description": "订金金额，可空"},
            "link_apply": {"type": "string", "description": "关联请购单号，可空"},
            "remark": {"type": "string", "description": "备注"},
            "items": {"type": "array", "description": "[{name, qty, unit, price}]"},
        },
        "required": ["items"],
    },
    examples=["向华南原料厂下采购订单 500 公斤 PET 颗粒", "新建一张请购单"],
)
def _draft_purchase_order(args, ctx):
    from ..actions import bill as billact
    p = dict(args or {})
    if p.get("biz") not in ("purchase_apply", "purchase_order"):
        p["biz"] = "purchase_order" if p.get("party") else "purchase_apply"
    action = billact.resolve_bill_create(p, ctx.erp)
    return _draft_action_ret(action, ctx, action["title"])

