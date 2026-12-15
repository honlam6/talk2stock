#!/usr/bin/env python3
"""业务规则记忆 & 经营 SOP 技能工具（仅操作本地助手偏好配置，不改写 ERP 数据库）。

说明：
- 这些工具不在 `CORE_READONLY_TOOLS` 中，在 v7 单核模式下默认归入 `deferred_tools` 延迟目录；
- 普通查数 0 额外 Token 开销；当用户明确要求「记住规则」「查看记忆」「保存为 SOP」时按需加载调用。
"""
from .. import memory as memmod
from .. import skills as skillmod
from . import register_tool


@register_tool(
    name="memory_list",
    domain="core",
    domains=["core"],
    risk="L0",
    read_only=True,
    desc="查看当前已保存的企业专属业务规则记忆（可按类别或关键字过滤）",
    args_schema={
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": ["party_rule", "material_alias", "price_policy", "ops_pref"],
                "description": "可选：规则分类",
            },
            "query": {"type": "string", "description": "可选：按主体或关键词过滤"},
        },
    },
    examples=["查看我之前记住的业务规则", "列出所有往来单位约定", "看看系统里保存了哪些价格政策"],
)
def _t_memory_list(args, ctx):
    a = args or {}
    items = memmod.list_memories(category=a.get("category"), query=a.get("query"))
    note = f"当前共有 {len(items)} 条企业业务规则记忆。" if items else "当前还没有保存任何企业业务规则记忆。"
    return {"count": len(items), "items": items}, note


@register_tool(
    name="memory_save",
    domain="core",
    domains=["core"],
    risk="L0",
    read_only=True,
    desc="记住一条企业专属业务规则（如往来单位账期/默认仓、商品别称、价格策略、汇报偏好），后续对话自动生效",
    args_schema={
        "type": "object",
        "properties": {
            "rule": {"type": "string", "description": "要记住的规则内容（简明清晰）"},
            "category": {
                "type": "string",
                "enum": ["party_rule", "material_alias", "price_policy", "ops_pref"],
                "description": "规则分类：party_rule(往来约定)/material_alias(商品别称)/price_policy(价格策略)/ops_pref(经营偏好)",
            },
            "subject": {"type": "string", "description": "关联主体（客户/供应商/商品名，全局填「全局」）"},
        },
        "required": ["rule"],
    },
    examples=["记住：美宜佳默认月结30天，入库优先放一仓", "记住以后汇报金额优先带万元换算", "记住商品别名：大瓶可乐指可口可乐500ml"],
)
def _t_memory_save(args, ctx):
    a = args or {}
    res = memmod.save_memory(
        rule=a.get("rule"),
        category=a.get("category") or "ops_pref",
        subject=a.get("subject") or "",
        source="agent",
    )
    if not res.get("ok"):
        return res, res.get("message") or "保存业务规则失败"
    it = res["item"]
    note = f"已记住业务规则（{it['category_label']}）：{it['rule']}"
    return res, note


@register_tool(
    name="memory_delete",
    domain="core",
    domains=["core"],
    risk="L0",
    read_only=True,
    desc="删除指定 ID 的企业业务规则记忆（请先通过 memory_list 获取准确 ID）",
    args_schema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "要删除的记忆 ID（如 mem_1234abcd）"},
        },
        "required": ["id"],
    },
    examples=["忘掉 mem_1234abcd 这条规则", "删除不再适用的供应商默认账期记忆", "清理过期的客户价格约定"],
)
def _t_memory_delete(args, ctx):
    res = memmod.delete_memory((args or {}).get("id"))
    note = "已删除该条业务规则记忆。" if res.get("ok") else (res.get("message") or "删除失败")
    return res, note


@register_tool(
    name="skill_list",
    domain="core",
    domains=["core"],
    risk="L0",
    read_only=True,
    desc="查看全部可复用的企业经营 SOP 技能清单（含内置与自定义 SOP）",
    args_schema={"type": "object", "properties": {}},
    examples=["有哪些内置的经营 SOP 技能？", "查看已保存的快捷工作流", "列出所有可复用的标准经营流程"],
)
def _t_skill_list(args, ctx):
    items = skillmod.list_skills(include_builtin=True)
    brief = [
        {
            "id": s["id"],
            "name": s["name"],
            "category": s.get("category") or "",
            "description": s.get("description") or "",
            "builtin": bool(s.get("builtin")),
            "triggers": s.get("triggers") or [],
        }
        for s in items
    ]
    note = f"当前共有 {len(brief)} 个可复用经营 SOP 技能。"
    return {"count": len(brief), "skills": brief}, note


@register_tool(
    name="skill_save",
    domain="core",
    domains=["core"],
    risk="L0",
    read_only=True,
    desc="将一套常用的多步经营查数/巡检流程保存为可一键复用的自定义 SOP 技能",
    args_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "SOP 技能名称（如「每周五库存对账」）"},
            "prompt": {"type": "string", "description": "完整执行指令与步骤要求"},
            "description": {"type": "string", "description": "一句话说明用途"},
            "triggers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "触发关键词列表",
            },
        },
        "required": ["name", "prompt"],
    },
    examples=["把刚才的低库存+欠款巡检保存成一个叫「周五巡检」的 SOP", "新建一个月末对账核查 SOP 技能", "把老板每日经营简报步骤保存为快捷技能"],
)
def _t_skill_save(args, ctx):
    a = args or {}
    res = skillmod.save_skill(
        name=a.get("name"),
        prompt=a.get("prompt"),
        description=a.get("description") or "",
        triggers=a.get("triggers"),
    )
    if not res.get("ok"):
        return res, res.get("message") or "保存 SOP 失败"
    it = res["item"]
    note = f"已保存自定义 SOP 技能「{it['name']}」，后续可在问答页一键触发或直接说出技能名。"
    return res, note
