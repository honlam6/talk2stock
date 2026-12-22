#!/usr/bin/env python3
"""单据详情与系统日志只读工具（L2/L3 写操作将在 P3/P4 补充）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool, scope_rows, scoped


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
    examples=["查看单号 XSCK001 的明细", "这张单据现在是什么审核状态", "查一下单据详情和明细行"],
    domains=["workflow"],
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
            f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.tenant_id={t} AND h.number='{_esc(num)}'"
            f"{permsmod.sql_depot_head_clause(ctx.perm_ctx, 'h')}"
            f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'h.organ_id', 'h.sub_type')} LIMIT 1",
            limit=1,
        )["rows"]
        if heads:
            hd = heads[0]
            items = dbmod._run(
                "SELECT di.id, di.material_id, m.name AS material, di.material_unit AS unit, "
                "di.oper_number, di.basic_number, di.unit_price, di.all_price, di.depot_id, d.name AS depot "
                "FROM jsh_depot_item di LEFT JOIN jsh_material m ON m.id=di.material_id "
                "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
                f"WHERE IFNULL(di.delete_flag,'0')!='1' AND di.header_id={int(hd['id'])}"
                f"{permsmod.sql_depot_item_clause(ctx.perm_ctx, 'di')}",
                limit=200,
            )["rows"]
            return {"kind": "depot_bill", "head": hd, "items": items}, f"单据 {num}（{hd.get('sub_type')}，状态 {hd.get('status')}），共 {len(items)} 行明细。"
        fin_heads = dbmod._run(
            "SELECT ah.id, ah.type, ah.bill_no AS number, DATE_FORMAT(ah.bill_time,'%Y-%m-%d %H:%i:%s') AS bill_time, "
            "ah.organ_id, IFNULL(s.supplier,'') AS party, ah.account_id, ah.total_price, ah.change_amount, ah.status, ah.remark "
            "FROM jsh_account_head ah LEFT JOIN jsh_supplier s ON s.id=ah.organ_id "
            f"WHERE IFNULL(ah.delete_flag,'0')!='1' AND ah.tenant_id={t} AND ah.bill_no='{_esc(num)}'"
            f"{permsmod.sql_customer_clause(ctx.perm_ctx, 'ah.organ_id', 'ah.type', mode='account_head')} LIMIT 1",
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
                head = res["data"]
                items = list(head.get("rows") or head.get("items") or [])
                if scoped(ctx):
                    # X04：REST 降级必须先过行级过滤；表头无法证明仓库归属时直接拒绝
                    items = scope_rows(items, ctx, depot_key="depotId", organ_key=None)
                    if not items:
                        return {"error": f"当前账号受仓库数据权限限制，无法确认单据 {num} 的仓库归属，已拒绝返回"}, None
                return {"kind": "depot_bill", "head": head, "items": items}, f"已查询单据 {num} 详情。"
        except Exception:
            pass
    return {"error": f"未找到单号 {num}"}, None


def _wrap_wf_draft(action, ctx):
    """流程写工具统一出口（澄清 → {"clarification": ...}，绝不输出 action_draft）。"""
    return draft_result(action, ctx, "操作草稿", obs_extra={
        "diff": (action or {}).get("diff") or [],
        "confirm_code": (action or {}).get("confirm_code") or "",
    })


@register_tool(
    name="draft_bill_audit", domain="workflow", risk="L2", read_only=False, permission="btn:2",
    desc="起草审核或反审核出入库单/财务单（L2 变更，带快照校验；只出预览绝不直接审核）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "单据编号（推荐；可唯一定位并生成乐观锁快照）"},
            "numbers": {"type": "array", "items": {"type": "string"}, "description": "批量单据编号，可空"},
            "id": {"type": "integer", "description": "单据 ID（与 number 二选一；无快照时会被拒绝）"},
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "批量单据 ID，可空"},
            "to_status": {"type": "string", "enum": ["0", "1"],
                          "description": "'1'=审核，'0'=反审核（必填，缺失即拒绝）"},
            "target_type": {"type": "string", "description": "bill（默认）或 financial"},
            "reason": {"type": "string", "description": "审核/反审核原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["to_status", "reason"],
    },
    examples=["把单据 XSCK001 审核通过", "反审核采购单 CGRK002", "审核收款单 SK001"],
    domains=["workflow"],
    aliases=["审核", "反审核", "过账"],
    terminal_on_draft=True,
)
def _draft_bill_audit(args, ctx):
    from .. import actions as actmod
    from ..actions import workflow as wfact
    p = dict(args or {})
    raw_status = p.get("to_status")
    to_status = "" if raw_status is None or isinstance(raw_status, bool) else str(raw_status).strip()
    if to_status not in ("0", "1"):
        return _wrap_wf_draft(wfact.resolve_audit_action(p, ctx.erp), ctx)
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    kind = f"{'finance' if target_type == 'financial' else 'bill'}.{'audit' if to_status == '1' else 'unaudit'}"
    action = actmod.resolve_action(kind, p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _wrap_wf_draft(action, ctx)


@register_tool(
    name="draft_bill_update", domain="workflow", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改未审核单据（仅 status='0' 可改，带 diff 对比；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "原单据编号（单号即名称式定位，无需先查 ID）"},
            "changes": {"type": "object", "additionalProperties": True, "description": "要修改的表头字段，如 remark"},
            "header_ops": {"type": "array", "description": "结构化表头变更，可选"},
            "item_ops": {"type": "array", "description": "结构化行级变更（绑定 depot_item.id），可选"},
            "reason": {"type": "string", "description": "修改原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["number", "changes", "reason"],
    },
    examples=["把未审核单据 CGRK001 的备注改成加急", "修改草稿单据 XSCK001 的说明", "改一下未审核入库单备注"],
    domains=["workflow"],
    aliases=["改单", "修改单据", "备注改成"],
    terminal_on_draft=True,
)
def _draft_bill_update(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("bill.update", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _wrap_wf_draft(action, ctx)


@register_tool(
    name="draft_order_close", domain="workflow", risk="L2", read_only=False, permission="btn:2",
    desc="起草强制结案销售订单或采购订单（L2 变更；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "订单编号（推荐；可生成乐观锁快照）"},
            "numbers": {"type": "array", "items": {"type": "string"}, "description": "批量订单编号，可空"},
            "id": {"type": "integer", "description": "订单 ID（与 number 二选一；无快照时会被拒绝）"},
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "批量订单 ID，可空"},
            "order_kind": {"type": "string", "description": "sale 或 purchase"},
            "reason": {"type": "string", "description": "结案原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["reason"],
    },
    examples=["把采购订单 CGDD001 强制结案", "关闭销售订单 XSDD001", "订单不再发货强制结案"],
    domains=["workflow"],
    aliases=["结案", "关闭订单"],
    terminal_on_draft=True,
)
def _draft_order_close(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("order.close", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _wrap_wf_draft(action, ctx)


@register_tool(
    name="draft_bill_void", domain="workflow", risk="L3", read_only=False, permission="admin",
    desc="起草作废/删除未审核单据（L3 高危，仅管理员，需输入单号二次确认；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "number": {"type": "string", "description": "单据编号（推荐；可生成乐观锁快照）"},
            "numbers": {"type": "array", "items": {"type": "string"}, "description": "批量单据编号，可空"},
            "id": {"type": "integer", "description": "单据 ID（与 number 二选一；无快照时会被拒绝）"},
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "批量单据 ID，可空"},
            "target_type": {"type": "string", "description": "bill（默认）或 financial"},
            "reason": {"type": "string", "description": "作废原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["reason"],
    },
    examples=["作废未审核单据 XSCK001", "删除财务草稿单 SK001", "把误录的未审单据作废删掉"],
    domains=["workflow"],
    aliases=["作废", "删单", "删除单据"],
    terminal_on_draft=True,
)
def _draft_bill_void(args, ctx):
    from .. import actions as actmod
    p = dict(args or {})
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    kind = "finance.void" if target_type == "financial" else "bill.void"
    action = actmod.resolve_action(kind, p, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return _wrap_wf_draft(action, ctx)

