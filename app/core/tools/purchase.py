#!/usr/bin/env python3
"""采购域工具（请购单、采购订单、订单履约查询；写草稿在 P3 补充）。"""
from .. import dbread as dbmod
from .. import erp as erpmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool, scope_rows, scoped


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
    domains=["purchase", "workflow"],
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
    # T2④：仓库维度（表头 EXISTS 明细）+ 客户维度（严格只约束客户，不误杀供应商）
    for clause in (permsmod.sql_depot_head_clause(ctx.perm_ctx, "h"),
                   permsmod.sql_customer_clause(ctx.perm_ctx, "h.organ_id", "h.sub_type")):
        if clause:
            conds.append(clause[5:] if clause.startswith(" AND ") else clause)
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
        # X04：SQL 不可达时退回 REST；受限成员必须先过行级过滤，无法按行拆仓则拒绝
        erp = ctx.erp
        if erp is not None and hasattr(erp, "bills"):
            subs = [sub] if sub in ("采购订单", "请购单") else ["采购订单", "请购单"]
            raw = []
            for st in subs:
                for r in (erp.bills(btype="其它", sub_type=st, page_size=limit) or []):
                    if party and party not in str(r.get("organName") or ""):
                        continue
                    if status and str(r.get("status")) != status:
                        continue
                    raw.append((st, r))
            if scoped(ctx):
                kept = [(st, r) for st, r in raw
                        if scope_rows([r], ctx, depot_key="depotId", organ_key=None)]
                if raw and not kept:
                    return {"error": "当前账号受仓库数据权限限制，REST 降级路径无法按行校验仓库归属，已拒绝返回"}, None
                raw = kept
            rows = [{
                "id": r.get("id"), "sub_type": st, "number": r.get("number"),
                "oper_time": r.get("operTimeStr") or r.get("operTime"),
                "party": r.get("organName") or "", "amount": r.get("totalPrice"),
                "status": r.get("status"),
            } for st, r in raw]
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
    domains=["purchase", "sales"],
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
        f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.sub_type='{otype}' AND h.tenant_id={t}{extra}"
        f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')}"
        f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'h.organ_id', 'h.sub_type')} "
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
    """写工具统一出口（澄清 → {"clarification": ...}，绝不输出 action_draft）。"""
    return draft_result(action, ctx, f"{desc_word}草稿")


@register_tool(
    name="draft_purchase_order", domain="purchase", risk="L1", read_only=False,
    desc="起草请购单或采购订单（支持订金与关联请购单号，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "biz": {"type": "string", "enum": ["purchase_apply", "purchase_order"],
                    "description": "purchase_apply（请购单）或 purchase_order（采购订单）"},
            "party": {"type": "string", "description": "供应商名称（采购订单必填，请购单可空）"},
            "depot": {"type": "string", "description": "仓库名，可空"},
            "deposit": {"type": "number", "description": "订金金额，可空"},
            "link_apply": {"type": "string", "description": "关联请购单号，可空"},
            "remark": {"type": "string", "description": "备注"},
            "items": {
                "type": "array",
                "description": "商品明细列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "商品名称或规格型号"},
                        "qty": {"type": "number", "description": "数量（缺省时由系统追问澄清）"},
                        "unit": {"type": "string", "description": "单位，可选"},
                        "price": {"type": "number", "description": "单价，可选"},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
            },
        },
        "required": ["items"],
    },
    examples=["向华南原料厂下采购订单 500 公斤 PET 颗粒", "新建一张请购单", "起草采购订单向供应商订货"],
    domains=["purchase"],
    aliases=["请购", "做一张", "下达订单", "下单", "订货", "补货"],
    terminal_on_draft=True,
)
def _draft_purchase_order(args, ctx):
    from .. import actions as actmod
    p = dict(args or {})
    if p.get("biz") not in ("purchase_apply", "purchase_order"):
        p["biz"] = "purchase_order" if p.get("party") else "purchase_apply"
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _draft_action_ret(action, ctx, action.get("title") or "采购订单")


def _order_fulfilled_qty_map(order_number, down_sub, erp):
    """查询指定订单已转下游单据的履约数量映射 {material_id_or_name: fulfilled_qty}。"""
    if hasattr(erp, "order_fulfilled_map"):
        return erp.order_fulfilled_map(order_number, down_sub) or {}
    t = ledgermod.tenant_subquery()
    sql = (
        "SELECT di.material_id, m.name AS material, "
        "SUM(IFNULL(di.oper_number, 0)) AS done_qty "
        "FROM jsh_depot_head h "
        "JOIN jsh_depot_item di ON di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
        "LEFT JOIN jsh_material m ON m.id=di.material_id "
        f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.tenant_id={t} "
        f"AND h.sub_type='{_esc(down_sub)}' AND h.link_number='{_esc(order_number)}' "
        "GROUP BY di.material_id, m.name"
    )
    out = {}
    try:
        for r in dbmod._run(sql, limit=200)["rows"]:
            q = float(r.get("done_qty") or 0)
            if r.get("material_id") is not None:
                out[int(r["material_id"])] = q
            if r.get("material"):
                out[str(r["material"]).strip()] = q
    except Exception:
        pass
    return out


@register_tool(
    name="draft_order_to_bill", domain="purchase", risk="L1", read_only=False,
    desc="按已审核采购订单转采购入库单，或按已审核销售订单转销售出库单（自动扣减已履约数量并校验不超转，带 link_number；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "order_number": {"type": "string", "description": "上游采购订单号或销售订单号"},
            "items": {
                "type": "array",
                "description": "可选：指定本次转换明细；省略则按全部未履约数量转换",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "商品名称"},
                        "qty": {"type": "number", "description": "本次转换数量"},
                        "unit": {"type": "string", "description": "单位，可选"},
                        "price": {"type": "number", "description": "单价，可选"},
                    },
                    "required": ["name"],
                    "additionalProperties": True,
                },
            },
            "depot": {"type": "string", "description": "出入库仓库，可选"},
            "remark": {"type": "string", "description": "备注，可选"},
        },
        "required": ["order_number"],
    },
    examples=[
        "把采购订单 CGDD001 剩余未到货商品转为采购入库单",
        "按销售订单 XSDD001 转销售出库草稿",
        "订单 CGDD002 部分到货转入库 50 瓶",
    ],
    domains=["purchase", "sales"],
    aliases=["转单", "转入库", "转出库", "按订单转"],
    terminal_on_draft=True,
)
def _draft_order_to_bill(args, ctx):
    from .. import actions as actmod
    a = args or {}
    order_no = str(a.get("order_number") or "").strip()
    if not order_no:
        return {"error": "请提供上游订单编号 order_number"}, None
    erp = ctx.erp
    det = erp.bill_detail_by_number(order_no) if (erp and hasattr(erp, "bill_detail_by_number")) else None
    if not det or not det.get("head"):
        return {"error": f"未找到订单 {order_no}"}, None
    head = det["head"]
    sub_type = str(head.get("subType") or head.get("sub_type") or "").strip()
    if sub_type == "采购订单":
        target_biz, down_sub = "purchase_in", "采购"
    elif sub_type == "销售订单":
        target_biz, down_sub = "sale_out", "销售"
    else:
        return {"error": f"单据 {order_no} 类型为「{sub_type}」，仅采购订单或销售订单支持转单"}, None

    st = str(head.get("status") or "")
    if st not in ("1", "3"):
        return {"error": f"订单 {order_no} 当前状态为 {st}，仅已审核（status=1）或部分完成（status=3）的订单可转入库/出库"}, None

    ord_items = list(det.get("items") or [])
    if not ord_items:
        return {"error": f"订单 {order_no} 没有可转换的商品明细"}, None

    # REST /depotItem/getDetailList 默认只返回当前单价或遗漏 unitPrice，缺价时直查 jsh_depot_item 回补单价
    sql_price_by_item_id = {}
    sql_price_by_mid = {}
    if head.get("id") and any(float(it.get("unitPrice") or it.get("price") or 0) <= 0 for it in ord_items):
        try:
            prows = dbmod._run(
                "SELECT id, material_id, unit_price, all_price, oper_number "
                f"FROM jsh_depot_item WHERE header_id={int(head['id'])} AND IFNULL(delete_flag,'0')!='1'",
                limit=max(len(ord_items), 50),
            )["rows"]
            for pr in prows:
                up = float(pr.get("unit_price") or 0)
                if up <= 0:
                    on = float(pr.get("oper_number") or 0)
                    ap = abs(float(pr.get("all_price") or 0))
                    if on > 0 and ap > 0:
                        up = round(ap / on, 4)
                if up > 0:
                    if pr.get("id") is not None:
                        sql_price_by_item_id[int(pr["id"])] = up
                    if pr.get("material_id") is not None:
                        sql_price_by_mid[int(pr["material_id"])] = up
        except Exception:
            pass

    done_map = _order_fulfilled_qty_map(order_no, down_sub, erp)
    pending_list = []
    default_items = []
    for it in ord_items:
        name = str(it.get("name") or it.get("materialName") or it.get("material") or "").strip()
        model = str(it.get("model") or "").strip()
        mid = it.get("materialId") or it.get("material_id")
        iid = it.get("id")
        ord_qty = float(it.get("operNumber") or it.get("qty") or 0)
        done_qty = float(done_map.get(int(mid), done_map.get(name, 0.0))) if mid is not None else float(done_map.get(name, 0.0))
        rem = round(max(ord_qty - done_qty, 0.0), 3)
        unit = str(it.get("unit") or it.get("materialUnit") or "个").strip()
        price = float(it.get("unitPrice") or it.get("price") or 0)
        if price <= 0 and iid is not None:
            price = float(sql_price_by_item_id.get(int(iid), 0))
        if price <= 0 and mid is not None:
            price = float(sql_price_by_mid.get(int(mid), 0))
        pending_list.append({
            "name": name, "model": model,
            "norm_name": erpmod._norm_text(name),
            "norm_comp": erpmod._norm_text(f"{name}{model}"),
            "pending": rem, "unit": unit, "price": price, "depot": it.get("depotName") or "",
        })
        if rem > 0:
            default_items.append({"name": name, "qty": rem, "unit": unit, "price": price})

    def _match_ord_item(rname):
        for p in pending_list:
            if p["name"] == rname:
                return p
        rn = erpmod._norm_text(rname)
        for key in ("norm_name", "norm_comp"):
            hits = [p for p in pending_list if p[key] == rn]
            if len(hits) == 1:
                return hits[0]
        if rn:
            sub_hits = [p for p in pending_list if rn in p["norm_comp"] or p["norm_comp"] in rn or rn in p["norm_name"]]
            if len(sub_hits) == 1:
                return sub_hits[0]
        return None

    req_items = a.get("items")
    final_items = []
    if req_items:
        for req in req_items:
            rname = str(req.get("name") or "").strip()
            rqty = float(req.get("qty") or 0)
            info = _match_ord_item(rname)
            if not info:
                return {"error": f"商品「{rname}」不在订单 {order_no} 明细中"}, None
            if rqty <= 0:
                return {"error": f"商品「{rname}」转换数量必须大于 0"}, None
            if rqty > info["pending"] + 1e-6:
                return {"error": f"商品「{rname}」转换数量 {rqty} 超过订单未履约数量 {info['pending']}"}, None
            final_items.append({
                "name": info["name"],
                "qty": rqty,
                "unit": str(req.get("unit") or info["unit"]),
                "price": float(req["price"]) if req.get("price") is not None else info["price"],
            })
    else:
        final_items = default_items

    if not final_items:
        return {"error": f"订单 {order_no} 已全部履约完成，无可转剩余数量"}, None

    party = str(head.get("organName") or head.get("party") or "").strip()
    if not party and head.get("organId") and hasattr(erp, "suppliers"):
        ptype = "供应商" if target_biz == "purchase_in" else "客户"
        for s in (erp.suppliers(ptype) or []):
            if str(s.get("id")) == str(head.get("organId")):
                party = str(s.get("supplier") or "")
                break
    payload = {
        "biz": target_biz,
        "party": party,
        "depot": str(a.get("depot") or "").strip(),
        "link_number": order_no,
        "remark": str(a.get("remark") or f"由订单 {order_no} 转单生成"),
        "items": final_items,
    }
    action = actmod.resolve_action("bill.create", payload, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _draft_action_ret(action, ctx, f"订单转{action.get('title') or '单据'}")


