#!/usr/bin/env python3
"""系统域只读工具：系统操作日志、站内消息、当前用户权限摘要（C2）。"""
from .. import dbread as dbmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import register_tool


@register_tool(
    name="system_logs", domain="system", risk="L0", read_only=True,
    desc="查询 jshERP 系统审计操作日志（仅查登录与后台操作审计日志；查最近业务出入库单据请用 recent_bills 或 query_bills）",
    args_schema={
        "type": "object",
        "properties": {"limit": {"type": "integer", "description": "返回条数，默认 20，最大 100"}},
    },
    examples=["查看系统操作日志", "谁最近登录或改过单据", "拉最近 10 条 ERP 审计日志"],
    domains=["system", "analytics"],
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


@register_tool(
    name="system_messages", domain="system", risk="L0", read_only=True,
    desc="读取当前用户的 jshERP 站内消息与系统预警通知",
    args_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "1未读 / 2已读，可空查全部"},
            "limit": {"type": "integer", "description": "返回条数，默认 20"},
        },
    },
    examples=["查看我的站内消息", "有没有未读的系统通知", "最近 ERP 推送了什么预警消息"],
    domains=["system", "analytics"],
)
def _system_messages(args, ctx):
    status = str((args or {}).get("status") or "").strip()
    limit = min(max(int((args or {}).get("limit") or 20), 1), 100)
    t = ledgermod.tenant_subquery()
    conds = ["IFNULL(m.delete_flag,'0')!='1'", f"m.tenant_id={t}"]
    if status in ("1", "2"):
        conds.append(f"m.status='{status}'")
    pctx = getattr(ctx, "perm_ctx", None)
    if pctx and getattr(pctx, "uid", None) and not pctx.is_admin:
        conds.append(f"(m.user_id={int(pctx.uid)} OR m.user_id IS NULL)")
    sql = (
        "SELECT m.id, m.msg_title, m.msg_content, m.type, m.status, "
        "DATE_FORMAT(m.create_time,'%Y-%m-%d %H:%i:%s') AS create_time "
        "FROM jsh_msg m "
        f"WHERE {' AND '.join(conds)} ORDER BY m.create_time DESC LIMIT {limit}"
    )
    try:
        rows = dbmod._run(sql, limit=limit)["rows"]
        return {"count": len(rows), "messages": rows}, f"查到 {len(rows)} 条站内消息。"
    except Exception:
        erp = ctx.erp
        if erp is not None and hasattr(erp, "_req"):
            try:
                j = erp._req(f"/msg/list?currentPage=1&pageSize={limit}")
                data = (j or {}).get("data") or {}
                rows = data.get("rows") if isinstance(data, dict) else (j.get("rows") or [])
                return {"count": len(rows), "messages": rows[:limit]}, f"查到 {len(rows)} 条站内消息。"
            except Exception as e:
                return {"error": f"站内消息查询失败：{str(e)[:120]}"}, None
        return {"count": 0, "messages": []}, "当前暂无站内消息。"


@register_tool(
    name="my_permissions", domain="system", risk="L0", read_only=True,
    desc="查询当前登录账号在 jshERP 中的角色、可操作仓库、客户范围与审核/反审核按钮权限",
    args_schema={"type": "object", "properties": {}},
    examples=["我有哪些操作权限", "我能审核单据吗", "我可以操作哪些仓库和客户"],
    domains=["system", "analytics", "workflow", "core"],
)
def _my_permissions(args, ctx):
    pctx = getattr(ctx, "perm_ctx", None) or permsmod.resolve_permissions(erp=ctx.erp)
    info = pctx.to_dict()
    btn_map = {
        permsmod.BTN_EDIT: "新增/编辑",
        permsmod.BTN_AUDIT: "审核",
        permsmod.BTN_UNAUDIT: "反审核",
        permsmod.BTN_EXPORT: "导出/打印",
    }
    if pctx.is_admin:
        btns_desc = "管理员全功能按钮权限（新增/编辑、审核、反审核、导出）"
        depot_desc = "全部仓库"
        cus_desc = "全部客户"
    else:
        btns_desc = "、".join(btn_map.get(c, c) for c in sorted(pctx.btn_codes)) or "无显式按钮权限（仅限 L0/L1）"
        depot_desc = "全部仓库（未开启仓权限制）" if (not pctx.depot_flag or pctx.allowed_depots is None) else f"仓库 ID {sorted(pctx.allowed_depots)}"
        cus_desc = "全部客户（未开启客户权限限制）" if (not pctx.customer_flag or pctx.allowed_customers is None) else f"客户 ID {sorted(pctx.allowed_customers)}"
    summary = (
        f"当前账号 {pctx.login or '本地模式'}，角色：{pctx.role}；"
        f"仓库范围：{depot_desc}；客户范围：{cus_desc}；"
        f"按钮权限：{btns_desc}；"
        f"可审核：{'是' if pctx.has_btn(permsmod.BTN_AUDIT) else '否'}，"
        f"可反审核：{'是' if pctx.has_btn(permsmod.BTN_UNAUDIT) else '否'}。"
    )
    info["can_audit"] = pctx.has_btn(permsmod.BTN_AUDIT)
    info["can_unaudit"] = pctx.has_btn(permsmod.BTN_UNAUDIT)
    info["can_edit"] = pctx.has_btn(permsmod.BTN_EDIT)
    info["summary"] = summary
    return info, summary
