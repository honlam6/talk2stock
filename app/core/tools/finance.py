#!/usr/bin/env python3
"""财务域只读工具（财务单查询、客户/供应商对账单、待核销欠款单）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from . import register_tool


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="financial_bills", domain="finance", risk="L0", read_only=True,
    desc="查财务单据列表（收款、付款、收入、支出、转账、收预付款）",
    args_schema={
        "type": "object",
        "properties": {
            "ftype": {"type": "string", "description": "收款|付款|收入|支出|转账|收预付款，可空"},
            "party": {"type": "string", "description": "往来单位，可空"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["最近有哪些收款单", "查付款单记录", "本月转账记录"],

    domains=['finance', 'workflow'],)
def _financial_bills(args, ctx):
    ftype = str((args or {}).get("ftype") or "").strip()
    party = str((args or {}).get("party") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(ah.delete_flag,'0')!='1'", f"ah.tenant_id={t}"]
    if ftype in ("收款", "付款", "收入", "支出", "转账", "收预付款"):
        conds.append(f"ah.type='{_esc(ftype)}'")
    if party:
        conds.append(f"s.supplier LIKE '%{_esc(party)}%'")
    sql = (
        "SELECT ah.id, ah.type, ah.bill_no, DATE_FORMAT(ah.bill_time,'%Y-%m-%d %H:%i') AS bill_time, "
        "IFNULL(s.supplier,'') AS party, IFNULL(a.name,'') AS account, "
        "ABS(IFNULL(ah.total_price,0)) AS total_amount, ABS(IFNULL(ah.change_amount,0)) AS change_amount, "
        "ah.status, ah.remark "
        "FROM jsh_account_head ah "
        "LEFT JOIN jsh_supplier s ON s.id=ah.organ_id "
        "LEFT JOIN jsh_account a ON a.id=ah.account_id "
        f"WHERE {' AND '.join(conds)} ORDER BY ah.bill_time DESC, ah.id DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "bills": rows}, f"查到 {len(rows)} 张财务单据。"
    except Exception as e:
        return {"error": f"财务单查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="party_statement", domain="finance", risk="L0", read_only=True,
    desc="查客户或供应商对账单（期初应收/应付、期间单据总额、期间实收/付及核销、当前欠款）",
    args_schema={
        "type": "object",
        "properties": {
            "party": {"type": "string", "description": "客户或供应商名称"},
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
        },
        "required": ["party"],
    },
    examples=["拉一份永辉超市的对账单", "和华南原料厂对账", "会员预付款余额有多少", "查客户预付款和对账单"],

    domains=['finance', 'sales'],)
def _party_statement(args, ctx):
    party = str((args or {}).get("party") or "").strip()
    if not party:
        return {"error": "请指定客户或供应商名称"}, None
    bdate = str((args or {}).get("begin_date") or "").strip()
    edate = str((args or {}).get("end_date") or "").strip()
    t = ledgermod.tenant_subquery()
    try:
        sup_rows = dbmod._run(
            "SELECT id, supplier, type, IFNULL(begin_need_get,0) AS begin_get, "
            "IFNULL(begin_need_pay,0) AS begin_pay, IFNULL(advance_in,0) AS advance_in "
            f"FROM jsh_supplier WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id={t} "
            f"AND supplier LIKE '%{_esc(party)}%' LIMIT 5",
            limit=5,
        )["rows"]
        if not sup_rows:
            return {"error": f"未找到往来单位：{party}"}, None
        sp = sup_rows[0]
        oid = int(sp["id"])
        date_cond = ""
        if bdate:
            date_cond += f" AND h.oper_time >= '{_esc(bdate)} 00:00:00'"
        if edate:
            date_cond += f" AND h.oper_time <= '{_esc(edate)} 23:59:59'"
        bills = dbmod._run(
            "SELECT h.number, h.sub_type, DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS oper_date, "
            f"{ledgermod._gross_expr('h')} AS amount, ABS(IFNULL(h.change_amount,0)) AS settled_now "
            "FROM jsh_depot_head h "
            f"WHERE {ledgermod._posted_where('h')} AND h.organ_id={oid}{date_cond} "
            "ORDER BY h.oper_time DESC LIMIT 50",
            limit=50,
        )["rows"]
        unpaid = [r for r in ledgermod._unpaid_rows() if int(r.get("organ_id") or 0) == oid]
        unpaid_total = round(sum(float(r.get("unpaid") or 0) for r in unpaid), 2)
        data = {
            "party": sp.get("supplier"), "type": sp.get("type"),
            "begin_need_get": float(sp.get("begin_get") or 0),
            "begin_need_pay": float(sp.get("begin_pay") or 0),
            "advance_in": float(sp.get("advance_in") or 0),
            "bill_count": len(bills),
            "current_unpaid": unpaid_total,
            "bills": bills[:20],
        }
        return data, f"{sp.get('supplier')}（{sp.get('type')}）共 {len(bills)} 张业务单，当前未结清欠款 {unpaid_total} 元。"
    except Exception as e:
        return {"error": f"对账单生成失败：{str(e)[:120]}"}, None


@register_tool(
    name="unpaid_bills", domain="finance", risk="L0", read_only=True,
    desc="查未结清的应收或应付明细单（按单号列出欠款金额，可用于收付款核销参考）",
    args_schema={
        "type": "object",
        "properties": {
            "party": {"type": "string", "description": "往来单位，可空"},
        },
    },
    examples=["永辉超市哪几张单没付清", "有哪些待核销的采购欠款单", "查看未结清的应收应付单据明细"],

    domains=['finance'],)
def _unpaid_bills(args, ctx):
    party = str((args or {}).get("party") or "").strip()
    try:
        rows = ledgermod._unpaid_rows()
        if party:
            rows = [r for r in rows if party in str(r.get("organ_name") or "")]
        tot = round(sum(float(r.get("unpaid") or 0) for r in rows), 2)
        return {"count": len(rows), "total_unpaid": tot, "rows": rows[:30]}, f"共 {len(rows)} 张未结清欠款单，合计 {tot} 元。"
    except Exception as e:
        return {"error": f"欠款明细查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="draft_finance", domain="finance", risk="L1", read_only=False,
    desc="起草 6 类财务单据（收款/付款/收入/支出/转账/收预付款，支持按单号核销；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "ftype": {"type": "string", "description": "money_in|money_out|item_in|item_out|giro|advance_in"},
            "party": {"type": "string", "description": "客户/供应商/会员名称（转账可空）"},
            "account": {"type": "string", "description": "主结算账户名称"},
            "amount": {"type": "number", "description": "金额（正数）"},
            "target_bill_no": {"type": "string", "description": "核销关联的出入库单号，可空"},
            "source_number": {"type": "string", "description": "核销源单号（与 target_bill_no 等价），校验不超过未结金额"},
            "to_account_id": {"type": "integer", "description": "转账/收预付款的转入账户ID"},
            "in_out_item_id": {"type": "integer", "description": "收支项目ID"},
            "discount_money": {"type": "number", "description": "优惠金额，可空"},
            "remark": {"type": "string"},
            "rows": {"type": "array", "description": "多行财务明细，可选"},
        },
        "required": ["ftype"],
    },
    examples=["收永辉超市货款 500 元", "给华南原料厂付 1000 元货款", "从基本户转账 2000 到微信账户", "记一笔水电费支出 300 元"],

    domains=['finance'],
    aliases=['收款', '付款', '转账', '核销'],
    terminal_on_draft=True,)
def _draft_finance(args, ctx):
    from .. import actions as actmod
    from ..actions import finance as finact
    action = finact.resolve_finance_create(args or {}, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "财务单起草失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "warnings": prep["action"]["warnings"],
           "needs_user_confirm": True}
    return obs, f"已生成财务草稿（待人工确认）：{prep['action']['summary']}。", extra


@register_tool(
    name="draft_finance_update", domain="finance", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改未审核财务单（仅 status='0' 可改，带 before/after diff；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "财务单编号，如 SK001"},
            "changes": {"type": "object", "description": "要修改的表头字段，如 remark"},
            "reason": {"type": "string", "description": "修改原因"},
        },
        "required": ["number", "changes"],
    },
    examples=["修改未审核收款单 SK001 的备注", "调整财务单 SK002 摘要说明", "更改草稿付款单 FK001 备注"],

    domains=['finance', 'workflow'],
    aliases=['改财务单', '修改收款单'],
    terminal_on_draft=True,)
def _draft_finance_update(args, ctx):
    from .. import actions as actmod
    from ..actions import finance as finact
    action = finact.resolve_finance_update(args or {}, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "财务改单起草失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "diff": prep["action"]["diff"],
           "needs_user_confirm": True}
    return obs, f"已生成财务改单草稿（待人工确认）：{prep['action']['summary']}。", extra

