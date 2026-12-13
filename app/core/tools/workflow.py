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
