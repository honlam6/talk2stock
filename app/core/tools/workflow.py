#!/usr/bin/env python3
"""单据详情与系统日志只读工具（L2/L3 写操作将在 P3/P4 补充）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from . import register_tool


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


@register_tool(
    name="bill_detail", domain="workflow", risk="L0", read_only=True,
    desc="按单号查询单据完整表头、明细行、审核状态与金额",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "单据编号，如 XSCK20261201001"},
        },
        "required": ["number"],
    },
    examples=["查看单号 XSCK001 的明细", "这张单据现在是什么审核状态"],
)
def _bill_detail(args, ctx):
    num = str((args or {}).get("number") or "").strip()
    if not num:
        return {"error": "请提供单据编号 number"}, None
    t = ledgermod.tenant_subquery()
    try:
        heads = dbmod._run(
            "SELECT h.id, h.type, h.sub_type, h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d %H:%i:%s') AS oper_time, "
            "h.organ_id, IFNULL(s.supplier,'') AS party, h.account_id, h.pay_type, "
            "h.total_price, h.change_amount, h.discount_last_money, h.status, h.link_number, h.remark "
            "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
            f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.tenant_id={t} AND h.number='{_esc(num)}' LIMIT 1",
            limit=1,
        )["rows"]
        if heads:
            hd = heads[0]
            items = dbmod._run(
                "SELECT di.id, di.material_id, m.name AS material, di.material_unit AS unit, "
                "di.oper_number, di.basic_number, di.unit_price, di.all_price, di.depot_id, d.name AS depot "
                "FROM jsh_depot_item di LEFT JOIN jsh_material m ON m.id=di.material_id "
                "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
                f"WHERE IFNULL(di.delete_flag,'0')!='1' AND di.header_id={int(hd['id'])}",
                limit=200,
            )["rows"]
            return {"kind": "depot_bill", "head": hd, "items": items}, f"单据 {num}（{hd.get('sub_type')}，状态 {hd.get('status')}），共 {len(items)} 行明细。"
        fin_heads = dbmod._run(
            "SELECT ah.id, ah.type, ah.bill_no AS number, DATE_FORMAT(ah.bill_time,'%Y-%m-%d %H:%i:%s') AS bill_time, "
            "ah.organ_id, IFNULL(s.supplier,'') AS party, ah.account_id, ah.total_price, ah.change_amount, ah.status, ah.remark "
            "FROM jsh_account_head ah LEFT JOIN jsh_supplier s ON s.id=ah.organ_id "
            f"WHERE IFNULL(ah.delete_flag,'0')!='1' AND ah.tenant_id={t} AND ah.bill_no='{_esc(num)}' LIMIT 1",
            limit=1,
        )["rows"]
        if fin_heads:
            fh = fin_heads[0]
            items = dbmod._run(
                "SELECT ai.id, ai.account_id, ai.in_out_item_id, ai.bill_id, ai.each_amount, ai.remark "
                f"FROM jsh_account_item ai WHERE IFNULL(ai.delete_flag,'0')!='1' AND ai.header_id={int(fh['id'])}",
                limit=200,
            )["rows"]
            return {"kind": "financial_bill", "head": fh, "items": items}, f"财务单 {num}（{fh.get('type')}，状态 {fh.get('status')}），共 {len(items)} 行明细。"
    except Exception:
        pass
    erp = ctx.erp
    if erp is not None and hasattr(erp, "_req"):
        try:
            res = erp._req(f"/depotHead/getDetailByNumber?number={num}")
            if isinstance(res, dict) and res.get("code") == 200 and res.get("data"):
                return {"kind": "depot_bill", "head": res["data"], "items": []}, f"已查询单据 {num} 详情。"
        except Exception:
            pass
    return {"error": f"未找到单号 {num}"}, None


@register_tool(
    name="system_logs", domain="system", risk="L0", read_only=True,
    desc="查询 jshERP 最近系统操作日志",
    args_schema={
        "type": "object",
        "properties": {"limit": {"type": "integer", "description": "默认20"}},
    },
    examples=["查看系统操作日志", "谁最近登录或改过单据"],
)
def _system_logs(args, ctx):
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    sql = (
        "SELECT l.operation, l.content, DATE_FORMAT(l.create_time,'%Y-%m-%d %H:%i:%s') AS create_time, "
        "IFNULL(u.username,'') AS operator "
        "FROM jsh_log l LEFT JOIN jsh_user u ON u.id=l.user_id "
        f"WHERE l.tenant_id={t} ORDER BY l.create_time DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "logs": rows}, f"查到最近 {len(rows)} 条系统操作日志。"
    except Exception as e:
        return {"error": f"日志查询失败：{str(e)[:120]}"}, None


def _wrap_wf_draft(action, ctx):
    from .. import actions as actmod
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "流程草稿生成失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "diff": prep["action"]["diff"],
           "confirm_code": prep["action"].get("confirm_code") or "",
           "needs_user_confirm": True}
    return obs, f"已生成操作草稿（待人工确认）：{prep['action']['summary']}。", extra


@register_tool(
    name="draft_bill_audit", domain="workflow", risk="L2", read_only=False, permission="btn:2",
    desc="起草审核或反审核出入库单/财务单（L2 变更，带快照校验；只出预览绝不直接审核）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "单据编号"},
            "to_status": {"type": "string", "description": "'1'=审核, '0'=反审核"},
            "target_type": {"type": "string", "description": "bill（默认）或 financial"},
            "reason": {"type": "string", "description": "审核/反审核原因"},
        },
        "required": ["number", "to_status"],
    },
    examples=["把单据 XSCK001 审核通过", "反审核采购单 CGRK002"],
)
def _draft_bill_audit(args, ctx):
    from ..actions import workflow as wfact
    return _wrap_wf_draft(wfact.resolve_audit_action(args or {}, ctx.erp), ctx)


@register_tool(
    name="draft_bill_update", domain="workflow", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改未审核单据（仅 status='0' 可改，带 diff 对比；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "原单据编号"},
            "changes": {"type": "object", "description": "要修改的表头字段，如 remark"},
            "reason": {"type": "string", "description": "修改原因"},
        },
        "required": ["number", "changes"],
    },
    examples=["把未审核单据 CGRK001 的备注改成加急"],
)
def _draft_bill_update(args, ctx):
    from ..actions import bill as billact
    return _wrap_wf_draft(billact.resolve_bill_update(args or {}, ctx.erp), ctx)


@register_tool(
    name="draft_order_close", domain="workflow", risk="L2", read_only=False, permission="btn:2",
    desc="起草强制结案销售订单或采购订单（L2 变更；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "订单编号"},
            "order_kind": {"type": "string", "description": "sale 或 purchase"},
            "reason": {"type": "string", "description": "结案原因"},
        },
        "required": ["number"],
    },
    examples=["把采购订单 CGDD001 强制结案"],
)
def _draft_order_close(args, ctx):
    from ..actions import workflow as wfact
    return _wrap_wf_draft(wfact.resolve_order_close_action(args or {}, ctx.erp), ctx)


@register_tool(
    name="draft_bill_void", domain="workflow", risk="L3", read_only=False, permission="admin",
    desc="起草作废/删除未审核单据（L3 高危，仅管理员，需输入单号二次确认；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "单据编号"},
            "target_type": {"type": "string", "description": "bill（默认）或 financial"},
            "reason": {"type": "string", "description": "作废原因"},
        },
        "required": ["number"],
    },
    examples=["作废未审核单据 XSCK001", "删除财务草稿单 SK001"],
)
def _draft_bill_void(args, ctx):
    from ..actions import workflow as wfact
    return _wrap_wf_draft(wfact.resolve_void_action(args or {}, ctx.erp), ctx)

