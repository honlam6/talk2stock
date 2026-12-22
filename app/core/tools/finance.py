#!/usr/bin/env python3
"""财务域只读工具（财务单查询、客户/供应商对账单、待核销欠款单）。"""
from ..actions.finance import FTYPE_ENUM as _FTYPE_ENUM  # 单一事实来源
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool, scoped


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


def _unpaid_rows_scoped(ctx):
    """未结清欠款行；受限成员走带 3 维度过滤的隔离 SQL 路径（不改 ledger 口径）。"""
    if not scoped(ctx):
        return ledgermod._unpaid_rows()
    pctx = getattr(ctx, "perm_ctx", None)
    sql = (
        "SELECT h.id, h.number, h.sub_type, h.organ_id, IFNULL(s.supplier,'（未填单位）') AS organ_name, "
        "DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS d, "
        "DATEDIFF(CURDATE(), DATE(h.oper_time)) AS age_days, "
        f"GREATEST(({ledgermod._gross_expr('h')} + IFNULL(h.other_money,0) - IFNULL(h.deposit,0) "
        "- ABS(IFNULL(h.change_amount,0)) - IFNULL(fin.settled,0)), 0) AS unpaid "
        "FROM jsh_depot_head h "
        "LEFT JOIN jsh_supplier s ON s.id = h.organ_id "
        "LEFT JOIN ("
        "  SELECT ai.bill_id, SUM(ABS(IFNULL(ai.each_amount,0))) AS settled "
        "  FROM jsh_account_item ai "
        "  JOIN jsh_account_head ah ON ah.id = ai.header_id "
        "  WHERE ai.bill_id IS NOT NULL "
        f"    AND IFNULL(ai.delete_flag,'0')!='1' AND {ledgermod._fin_posted_where('ah')} "
        "  GROUP BY ai.bill_id"
        ") fin ON fin.bill_id = h.id "
        f"WHERE {ledgermod._posted_where('h')} AND h.sub_type IN ('采购','销售','零售')"
        f"{permsmod.sql_depot_head_clause(pctx, 'h')}"
        f"{permsmod.sql_customer_clause(pctx, 'h.organ_id', 'h.sub_type')} "
        "HAVING unpaid > 0.005"
    )
    return dbmod._run(sql, limit=10000)["rows"]


@register_tool(
    name="financial_bills", domain="finance", risk="L0", read_only=True,
    desc="查财务单据列表（收款、付款、收入、支出、转账、收预付款）",
    args_schema={
        "type": "object",
        "properties": {
            "ftype": {"type": "string", "description": "收款|付款|收入|支出|转账|收预付款，可空"},
            "party": {"type": "string", "description": "往来单位，可空"},
            "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
            "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
            "status": {"type": "string", "description": "0=草稿；1=已审核；空=全部"},
            "limit": {"type": "integer", "description": "默认20"},
        },
    },
    examples=["最近有哪些收款单", "查付款单记录", "本月转账记录"],
    domains=["finance", "workflow"],
)
def _financial_bills(args, ctx):
    a = args or {}
    ftype = str(a.get("ftype") or "").strip()
    party = str(a.get("party") or "").strip()
    bdate = str(a.get("begin_date") or "").strip()
    edate = str(a.get("end_date") or "").strip()
    status = str(a.get("status") or "").strip()
    limit = min(max(int(a.get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(ah.delete_flag,'0')!='1'", f"ah.tenant_id={t}"]
    if ftype in ("收款", "付款", "收入", "支出", "转账", "收预付款"):
        conds.append(f"ah.type='{_esc(ftype)}'")
    if party:
        conds.append(f"s.supplier LIKE '%{_esc(party)}%'")
    if bdate:
        conds.append(f"ah.bill_time >= '{_esc(bdate)} 00:00:00'")
    if edate:
        conds.append(f"ah.bill_time <= '{_esc(edate)} 23:59:59'")
    if status in ("0", "1"):
        conds.append(f"ah.status='{status}'")
    fin_clause = permsmod.sql_customer_clause(ctx.perm_ctx, "ah.organ_id", "ah.type", mode="account_head")
    if fin_clause:
        conds.append(fin_clause[5:] if fin_clause.startswith(" AND ") else fin_clause)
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
    domains=["finance", "sales", "purchase", "core", "analytics"],
)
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
            f"AND supplier LIKE '%{_esc(party)}%'"
            f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'id', 'type', mode='supplier')} LIMIT 5",
            limit=5,
        )["rows"]
        if not sup_rows:
            return {"error": f"未找到往来单位：{party}"}, None
        if len(sup_rows) > 1:
            options = [
                {
                    "label": f"{r.get('supplier')}（{r.get('type')}）",
                    "value": str(r.get("supplier") or ""),
                    "hint": f"类型：{r.get('type')} · ID {r.get('id')}",
                }
                for r in sup_rows
            ]
            q = f"「{party}」匹配到 {len(sup_rows)} 个往来单位，请问你要对账哪一个？"
            clar = {
                "question": q,
                "field": "party",
                "options": options,
                "allow_custom": True,
                "multi_select": False,
                "source": "party_statement",
            }
            return (
                {
                    "status": "needs_clarification",
                    "clarification": clar,
                    "candidates": options,
                },
                q,
                {"clarification": clar},
            )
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
            f"WHERE {ledgermod._posted_where('h')} AND h.organ_id={oid}{date_cond}"
            f"{permsmod.sql_depot_head_clause(ctx.perm_ctx, 'h')}"
            f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'h.organ_id', 'h.sub_type')} "
            "ORDER BY h.oper_time DESC LIMIT 50",
            limit=50,
        )["rows"]
        unpaid = [r for r in _unpaid_rows_scoped(ctx) if int(r.get("organ_id") or 0) == oid]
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
        note = f"{sp.get('supplier')}（{sp.get('type')}）共 {len(bills)} 张业务单，当前未结清欠款 {unpaid_total} 元。"
        if bills:
            recent = []
            for r in bills[:3]:
                recent.append("%s（%s，%s，%s 元）" % (
                    r.get("number"), r.get("sub_type"), r.get("oper_date"), r.get("amount")))
            note += "最近单据：" + "；".join(recent) + "。"
        return data, note
    except Exception as e:
        return {"error": f"对账单生成失败：{str(e)[:120]}"}, None


@register_tool(
    name="unpaid_bills", domain="finance", risk="L0", read_only=True,
    desc="查未结清的应收或应付明细单（按欠款金额降序列出单号与汇总，可用于收付款核销参考）",
    args_schema={
        "type": "object",
        "properties": {
            "party": {"type": "string", "description": "往来单位，可空"},
            "type": {"type": "string", "description": "应收|应付，可空查全部"},
            "limit": {"type": "integer", "description": "返回明细上限，默认50，最大200"},
        },
    },
    examples=["永辉超市哪几张单没付清", "有哪些待核销的采购欠款单", "查看未结清的应收应付单据明细"],
    domains=["finance", "sales", "purchase"],
)
def _unpaid_bills(args, ctx):
    a = args or {}
    party = str(a.get("party") or "").strip()
    type_raw = str(a.get("type") or "").strip()
    try:
        limit = min(max(int(a.get("limit") or 50), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    try:
        rows = _unpaid_rows_scoped(ctx)
        if party:
            rows = [r for r in rows if party in str(r.get("organ_name") or "")]
        if type_raw in ("应收", "receivable", "销售"):
            rows = [r for r in rows if str(r.get("sub_type") or "") in ("销售", "零售")]
        elif type_raw in ("应付", "payable", "采购"):
            rows = [r for r in rows if str(r.get("sub_type") or "") == "采购"]
        recv_rows = [r for r in rows if str(r.get("sub_type") or "") in ("销售", "零售")]
        pay_rows = [r for r in rows if str(r.get("sub_type") or "") == "采购"]
        recv_tot = round(sum(float(r.get("unpaid") or 0) for r in recv_rows), 2)
        pay_tot = round(sum(float(r.get("unpaid") or 0) for r in pay_rows), 2)
        tot = round(sum(float(r.get("unpaid") or 0) for r in rows), 2)
        rows.sort(key=lambda r: float(r.get("unpaid") or 0), reverse=True)
        shown = rows[:limit]
        truncated = len(rows) > limit
        note = (
            f"共 {len(rows)} 张未结清欠款单，合计 {tot} 元"
            f"（应收 {len(recv_rows)} 张 {recv_tot} 元，应付 {len(pay_rows)} 张 {pay_tot} 元）"
            + (f"，已按欠款金额降序返回前 {len(shown)} 张。" if truncated else "，已按欠款金额降序排列。")
        )
        if shown:
            top = []
            for r in shown[:3]:
                top.append("%s（%s，%s，未结 %s 元）" % (
                    r.get("number") or r.get("bill_no") or "",
                    r.get("sub_type") or "", r.get("organ_name") or r.get("party") or "",
                    r.get("unpaid")))
            note += "金额最大：" + "；".join(top) + "。"
        return {
            "count": len(shown),
            "total_count": len(rows),
            "truncated": truncated,
            "total_unpaid": tot,
            "receivable_count": len(recv_rows),
            "receivable_total": recv_tot,
            "payable_count": len(pay_rows),
            "payable_total": pay_tot,
            "rows": shown,
        }, note
    except Exception as e:
        return {"error": f"欠款明细查询失败：{str(e)[:120]}"}, None


@register_tool(
    name="draft_finance", domain="finance", risk="L1", read_only=False,
    desc="起草 6 类财务单据（收款/付款/收入/支出/转账/收预付款，支持按单号核销；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "ftype": {"type": "string", "enum": _FTYPE_ENUM,
                      "description": "收款=money_in 付款=money_out 收入=item_in 支出=item_out 转账=giro 预付=advance_in"},
            "party": {"type": "string", "description": "客户/供应商/会员名称（转账可空）"},
            "account": {"type": "string", "description": "主结算账户名称"},
            "amount": {"type": "number", "description": "金额（正数）"},
            "target_bill_no": {"type": "string", "description": "核销关联的出入库单号，可空"},
            "source_number": {"type": "string", "description": "核销源单号（与 target_bill_no 等价），校验不超过未结金额"},
            "to_account": {"type": "string", "description": "转账/收预付款的转入账户名称（与 to_account_id 二选一）"},
            "to_account_id": {"type": "integer", "description": "转账/收预付款的转入账户ID"},
            "in_out_item_id": {"type": "integer", "description": "收支项目ID（与 in_out_item 二选一）"},
            "in_out_item": {"type": "string", "description": "收支项目名称，如 水电费/快递费/房租收入"},
            "discount_money": {"type": "number", "description": "优惠金额，可空"},
            "oper_time": {"type": "string", "description": "业务日期YYYY-MM-DD"},
            "replace_slot": {"type": "integer", "description": "原地替换槽位号"},
            "remark": {"type": "string"},
            "rows": {"type": "array", "description": "多行财务明细，可选"},
        },
        "required": ["ftype"],
    },
    examples=["收永辉超市货款 500 元", "给华南原料厂付 1000 元货款", "从基本户转账 2000 到微信账户", "记一笔水电费支出 300 元"],
    domains=["finance"],
    aliases=["收款", "付款", "转账", "核销"],
    terminal_on_draft=True,
)
def _draft_finance(args, ctx):
    from .. import actions as actmod
    p = dict(args or {})
    if p.get("oper_time") and not p.get("bill_time"):
        p["bill_time"] = p["oper_time"]
    action = actmod.resolve_action("finance.create", p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    # replace_slot 已在 actions.base.make_action_draft 阶段写入 meta（签名前），
    # 这里绝不能在 prepare_action 签发令牌之后改写 action/payload（否则 gate 内容哈希不匹配）。
    return draft_result(action, ctx, "财务草稿")


@register_tool(
    name="draft_finance_update", domain="finance", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改未审核财务单（仅 status='0' 可改，带 before/after diff；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "财务单编号，如 SK001（也可用 bill_no）"},
            "bill_no": {"type": "string", "description": "财务单编号别名，与 number 等价"},
            "changes": {"type": "object", "additionalProperties": True, "description": "要修改的表头字段，如 remark"},
            "header_ops": {"type": "array", "description": "结构化表头变更，可选"},
            "item_ops": {"type": "array", "description": "结构化行级变更（绑定 account_item.id），可选"},
            "reason": {"type": "string", "description": "修改原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["number", "changes", "reason"],
    },
    examples=["修改未审核收款单 SK001 的备注", "调整财务单 SK002 摘要说明", "更改草稿付款单 FK001 备注"],
    domains=["finance", "workflow"],
    aliases=["改财务单", "修改收款单"],
    terminal_on_draft=True,
)
def _draft_finance_update(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("finance.update", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "财务改单草稿", obs_extra={"diff": action.get("diff") or []})

