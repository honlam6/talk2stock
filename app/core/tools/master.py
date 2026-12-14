#!/usr/bin/env python3
"""主数据域只读工具。"""
from . import register_tool


@register_tool(
    name="master_search", domain="master", risk="L0", read_only=True,
    desc="按关键词检索主数据（商品/供应商/客户/会员/仓库/账户/经手人/收支项目/单位）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": "material|supplier|customer|member|depot|account|person|in_out_item|unit"},
            "keyword": {"type": "string", "description": "搜索关键词，可空"},
        },
        "required": ["entity"],
    },
    examples=["查一下所有仓库列表", "有哪些经手人", "找名称里带可乐的商品", "查找客户信息", "查询零售客户档案", "查会员信息"],

    domains=['master'],)
def _master_search(args, ctx):
    ent = str((args or {}).get("entity") or "material").strip().lower()
    kw = str((args or {}).get("keyword") or "").strip().lower()
    erp = ctx.erp
    if erp is None:
        return {"error": "ERP 客户端未连接"}, None
    rows = []
    if ent in ("material", "商品"):
        rows = erp.materials() or []
        key_fields = ("name", "model", "standard", "mBarCode")
    elif ent in ("supplier", "供应商"):
        rows = erp.suppliers("供应商") or []
        key_fields = ("supplier", "contacts", "telephone")
    elif ent in ("customer", "客户"):
        rows = erp.suppliers("客户") or []
        key_fields = ("supplier", "contacts", "telephone")
    elif ent in ("member", "会员"):
        rows = erp.suppliers("会员") or []
        key_fields = ("supplier", "contacts", "telephone")
    elif ent in ("depot", "仓库"):
        rows = erp.depots() or []
        key_fields = ("name", "address")
    elif ent in ("account", "账户"):
        rows = erp.accounts() or []
        key_fields = ("name", "serialNo")
    elif ent in ("person", "经手人"):
        rows = erp.list("/person/list", page_size=200) if hasattr(erp, "list") else []
        key_fields = ("name", "type")
    elif ent in ("in_out_item", "收支项目"):
        rows = erp.in_out_items() or []
        key_fields = ("name", "type")
    elif ent in ("unit", "单位"):
        rows = erp.units() or []
        key_fields = ("name",)
    else:
        return {"error": f"不支持的主数据类型：{ent}"}, None

    if kw:
        rows = [r for r in rows if any(kw in str(r.get(f) or "").lower() for f in key_fields)]
    slim = []
    for r in rows[:30]:
        slim.append({k: r.get(k) for k in ("id", "name", "supplier", "model", "unit", "mBarCode", "type", "serialNo", "enabled") if r.get(k) not in (None, "")})
    return {"entity": ent, "count": len(rows), "items": slim}, f"共匹配到 {len(rows)} 条{ent}记录。"


@register_tool(
    name="draft_master_create", domain="master", risk="L1", read_only=False, permission="btn:1",
    desc="起草新建主数据档案（商品/供应商/客户/会员/仓库/账户/经手人/收支项目/单位/分类；只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": "material|supplier|depot|account|person|in_out_item|unit|category"},
            "fields": {"type": "object", "description": "主数据字段字典"},
        },
        "required": ["entity", "fields"],
    },
    examples=["新建一个客户叫天河商贸", "添加一个新仓库叫冷链仓", "新建商品雪碧 330ml"],

    domains=['master'],
    aliases=['建档', '新增档案'],
    terminal_on_draft=True,)
def _draft_master_create(args, ctx):
    from .. import actions as actmod
    from ..actions import master as mact
    action = mact.resolve_master_create(args or {}, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "新建主数据起草失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "needs_user_confirm": True}
    return obs, f"已生成主数据草稿（待人工确认）：{prep['action']['summary']}。", extra


@register_tool(
    name="draft_master_update", domain="master", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改已有主数据档案（带 before/after diff 与原因，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": "material|supplier|depot|account|person|in_out_item|unit|category"},
            "id": {"type": "integer", "description": "档案 ID"},
            "changes": {"type": "object", "description": "需要修改的字段键值对"},
            "reason": {"type": "string", "description": "变更原因"},
        },
        "required": ["entity", "id", "changes"],
    },
    examples=["把可乐的备注改一下", "修改永辉超市的联系电话", "更新供应商档案的联系人信息"],

    domains=['master'],
    aliases=['改为', '改成', '修改档案', '更新档案', '地址', '联系电话'],
    terminal_on_draft=True,)
def _draft_master_update(args, ctx):
    from .. import actions as actmod
    from ..actions import master as mact
    action = mact.resolve_master_update(args or {}, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "主数据修改起草失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "diff": prep["action"]["diff"],
           "needs_user_confirm": True}
    return obs, f"已生成修改草稿（待人工确认）：{prep['action']['summary']}。", extra


@register_tool(
    name="draft_master_toggle", domain="master", risk="L2", read_only=False, permission="btn:1",
    desc="起草启用或停用主数据档案（商品/往来单位/仓库/账户/经手人/收支项目/单位，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": "material|supplier|depot|account|person|in_out_item|unit"},
            "id": {"type": "integer", "description": "档案 ID"},
            "enabled": {"type": "boolean", "description": "true 启用 / false 停用"},
            "reason": {"type": "string", "description": "变更原因"},
        },
        "required": ["entity", "id", "enabled"],
    },
    examples=["停用老仓库", "重新启用某个停用的客户档案", "把不再合作的供应商档案停用"],

    domains=['master'],
    aliases=['停用', '启用', '关停'],
    terminal_on_draft=True,)
def _draft_master_toggle(args, ctx):
    from .. import actions as actmod
    from ..actions import master as mact
    action = mact.resolve_master_toggle(args or {}, ctx.erp)
    prep = actmod.prepare_action(action, meta={"source": "omni_tool", "operator": ctx.operator}, perm_ctx=ctx.perm_ctx)
    if not prep.get("ok"):
        return {"error": prep.get("message") or "主数据启停起草失败", "errors": prep.get("errors") or []}, None
    extra = {"action_draft": prep["action"], "confirm_token": prep["confirm_token"]}
    obs = {"drafted": True, "kind": prep["action"]["kind"], "risk": prep["action"]["risk"],
           "summary": prep["action"]["summary"], "diff": prep["action"]["diff"],
           "needs_user_confirm": True}
    return obs, f"已生成启停草稿（待人工确认）：{prep['action']['summary']}。", extra

