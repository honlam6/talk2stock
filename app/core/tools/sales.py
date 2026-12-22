#!/usr/bin/env python3
"""销售与零售域只读工具。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool, scope_rows, scoped


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="sales_orders", domain="sales", risk="L0", read_only=True,
    desc="查销售订单列表与状态（未审核/已审核/部分发货/已完成）",
    args_schema={
        "type": "object",
        "properties": {
            "party": {"type": "string", "description": "客户名称，可空"},
            "status": {"type": "string", "description": "0/1/2/3，可空"},
            "limit": {"type": "integer", "description": "返回上限，默认20"},
        },
    },
    examples=["有哪些未发货的销售订单", "查永辉的销售订单", "查看已审核销售订单列表"],
    domains=["sales", "workflow"],
)
def _sales_orders(args, ctx):
    party = str((args or {}).get("party") or "").strip()
    status = str((args or {}).get("status") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(h.delete_flag,'0')!='1'", "h.sub_type='销售订单'", f"h.tenant_id={t}"]
    if party:
        conds.append(f"s.supplier LIKE '%{_esc(party)}%'")
    if status in ("0", "1", "2", "3"):
        conds.append(f"h.status='{status}'")
    # T2④：仓库维度（表头 EXISTS 明细）+ 客户维度（销售订单恒为客户单）
    for clause in (permsmod.sql_depot_head_clause(ctx.perm_ctx, "h"),
                   permsmod.sql_customer_clause(ctx.perm_ctx, "h.organ_id", "h.sub_type")):
        if clause:
            conds.append(clause[5:] if clause.startswith(" AND ") else clause)
    sql = (
        "SELECT h.id, h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i') AS oper_time, "
        "IFNULL(s.supplier,'') AS customer, ABS(IFNULL(h.total_price,0)) AS amount, "
        "ABS(IFNULL(h.deposit,0)) AS deposit, h.status, h.remark "
        "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
        f"WHERE {' AND '.join(conds)} ORDER BY h.oper_time DESC, h.id DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "orders": rows}, f"查到 {len(rows)} 张销售订单。"
    except Exception:
        # X04：REST 降级必须先过行级过滤（仓库 + 客户双维度）
        erp = ctx.erp
        if erp is not None and hasattr(erp, "bills"):
            rows = erp.bills(btype="其它", sub_type="销售订单", page_size=limit) or []
            out = [r for r in rows if (not party or party in str(r.get("organName") or ""))
                   and (not status or str(r.get("status")) == status)]
            if scoped(ctx):
                kept = scope_rows(out, ctx, depot_key="depotId", organ_key="organId")
                if out and not kept:
                    return {"error": "当前账号受仓库/客户数据权限限制，REST 降级路径无法按行校验归属，已拒绝返回"}, None
                out = kept
            return {"count": len(out[:limit]), "orders": out[:limit]}, f"查到 {len(out[:limit])} 张销售订单。"
        return {"error": "无法查询销售订单"}, None


@register_tool(
    name="retail_summary", domain="retail", risk="L0", read_only=True,
    desc="查零售出库与零售退货汇总及会员消费明细",
    args_schema={
        "type": "object",
        "properties": {
            "month": {"type": "string", "description": "YYYY-MM，可空查全部"},
            "member": {"type": "string", "description": "会员名称，可空"},
        },
    },
    examples=["本月零售卖了多少钱", "零售退货有多少", "会员零售消费记录"],
    domains=["retail", "sales", "report"],
)
def _retail_summary(args, ctx):
    month = str((args or {}).get("month") or "").strip()
    member = str((args or {}).get("member") or "").strip()
    cond = [ledgermod._posted_where("h"), "h.sub_type IN ('零售','零售退货')"]
    if month:
        cond.append(f"DATE_FORMAT(h.oper_time,'%Y-%m')='{_esc(month)}'")
    if member:
        cond.append(f"s.supplier LIKE '%{_esc(member)}%'")
    # T2④：零售/零售退货恒为客户单，仓库与客户两个维度都要约束
    for clause in (permsmod.sql_depot_head_clause(ctx.perm_ctx, "h"),
                   permsmod.sql_customer_clause(ctx.perm_ctx, "h.organ_id", "h.sub_type")):
        if clause:
            cond.append(clause[5:] if clause.startswith(" AND ") else clause)
    sql = (
        "SELECT h.sub_type, COUNT(*) AS bill_count, "
        f"SUM({ledgermod._gross_expr('h')}) AS amount "
        "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
        f"WHERE {' AND '.join(cond)} GROUP BY h.sub_type"
    )
    try:
        rows = dbmod._run(sql, limit=20)["rows"]
        out_amt = sum(float(r.get("amount") or 0) for r in rows if r.get("sub_type") == "零售")
        back_amt = sum(float(r.get("amount") or 0) for r in rows if r.get("sub_type") == "零售退货")
        out_n = sum(int(r.get("bill_count") or 0) for r in rows if r.get("sub_type") == "零售")
        back_n = sum(int(r.get("bill_count") or 0) for r in rows if r.get("sub_type") == "零售退货")
        net = round(out_amt - back_amt, 2)
        data = {
            "retail_out_count": out_n, "retail_out_amount": round(out_amt, 2),
            "retail_back_count": back_n, "retail_back_amount": round(back_amt, 2),
            "retail_net_amount": net,
        }
        return data, f"零售出库 {out_n} 张（{data['retail_out_amount']} 元），退货 {back_n} 张（{data['retail_back_amount']} 元），净额 {net} 元。"
    except Exception as e:
        return {"error": f"零售统计失败：{str(e)[:120]}"}, None


@register_tool(
    name="draft_sales_order", domain="sales", risk="L1", read_only=False,
    desc="起草销售订单、零售出库单或零售退货单（只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "biz": {"type": "string", "enum": ["sale_order", "retail_out", "retail_back", "sale_out"],
                    "description": "sale_order | retail_out | retail_back | sale_out"},
            "party": {"type": "string", "description": "客户或会员名称（零售散客可空）"},
            "depot": {"type": "string", "description": "仓库名，可空"},
            "account": {"type": "string", "description": "收款账户名称（零售/销售可选）"},
            "account_id": {"type": "integer", "description": "收款账户ID，可选"},
            "deposit": {"type": "number", "description": "定金，可空"},
            "link_number": {"type": "string", "description": "关联销售订单号，可空"},
            "pay_type": {"type": "string", "description": "现收/预付款/挂账"},
            "remark": {"type": "string"},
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
    examples=[
        "给永辉下销售订单 100 瓶可乐",
        "会员张三零售购买 2 瓶可乐，微信账户收款",
        "开一张零售退货单，会员退回 1 瓶矿泉水",
    ],
    domains=["sales"],
    aliases=["下达订单", "开单", "卖货", "销售单"],
    terminal_on_draft=True,
)
def _draft_sales_order(args, ctx):
    from .. import actions as actmod
    p = dict(args or {})
    if p.get("biz") not in ("sale_order", "retail_out", "retail_back", "sale_out"):
        p["biz"] = "sale_order"
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "销售草稿")

