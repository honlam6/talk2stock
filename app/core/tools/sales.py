#!/usr/bin/env python3
"""销售与零售域只读工具。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from . import register_tool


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

    domains=['sales', 'workflow'],)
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
        erp = ctx.erp
        if erp is not None and hasattr(erp, "bills"):
            rows = erp.bills(btype="其它", sub_type="销售订单", page_size=limit) or []
            out = [r for r in rows if (not party or party in str(r.get("organName") or "")) and (not status or str(r.get("status")) == status)]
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

    domains=['retail', 'sales', 'report'],)
def _retail_summary(args, ctx):
    month = str((args or {}).get("month") or "").strip()
    member = str((args or {}).get("member") or "").strip()
    cond = [ledgermod._posted_where("h"), "h.sub_type IN ('零售','零售退货')"]
    if month:
        cond.append(f"DATE_FORMAT(h.oper_time,'%Y-%m')='{_esc(month)}'")
    if member:
        cond.append(f"s.supplier LIKE '%{_esc(member)}%'")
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
    desc="起草销售订单、零售出库单或零售退货单（支持订单转销售出库 link_number；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "biz": {"type": "string", "description": "sale_order | retail_out | retail_back | sale_out"},
            "party": {"type": "string", "description": "客户或会员名称（零售散客可空）"},
            "depot": {"type": "string", "description": "仓库名，可空"},
            "account": {"type": "string", "description": "收款账户名称（零售/销售可选）"},
            "account_id": {"type": "integer", "description": "收款账户ID，可选"},
            "deposit": {"type": "number", "description": "定金，可空"},
            "link_number": {"type": "string", "description": "关联销售订单号，可空"},
            "pay_type": {"type": "string", "description": "现收/预付款/挂账"},
            "remark": {"type": "string"},
            "items": {"type": "array", "description": "[{name, qty, unit, price}]"},
        },
        "required": ["items"],
    },
    examples=[
        "给永辉下销售订单 100 瓶可乐",
        "会员张三零售购买 2 瓶可乐，微信账户收款",
        "开一张零售退货单，会员退回 1 瓶矿泉水",
        "按销售订单 XSDD001 转销售出库",
    ],

    domains=['sales'],
    aliases=['下达订单', '开单', '卖货', '销售单'],
    terminal_on_draft=True,)
def _draft_sales_order(args, ctx):
    from .. import actions as actmod
    from ..actions import bill as billact
    p = dict(args or {})
    if p.get("biz") not in ("sale_order", "retail_out", "retail_back", "sale_out"):
        p["biz"] = "sale_order"
    action = billact.resolve_bill_create(p, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "起草校验失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "warnings": prep["action"]["warnings"],
           "needs_user_confirm": True}
    return obs, f"已生成草稿（待人工确认）：{prep['action']['summary']}。", extra

