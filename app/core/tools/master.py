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
    examples=["查一下所有仓库列表", "有哪些经手人", "找名称里带可乐的商品"],
)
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
