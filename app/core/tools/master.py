#!/usr/bin/env python3
"""主数据域只读工具。"""
from .. import dbread as dbmod
from ..actions.schema import (
    MASTER_CREATE_ARGS_SCHEMA,
    MASTER_CREATE_EXAMPLES,
    MASTER_ENTITY_IDS,
)
from .. import erp as erpmod
from .. import ledger as ledgermod
from .. import perms as permsmod
from . import draft_result, register_tool, scope_rows


_ENT_ALIASES = {
    "material": "material", "商品": "material",
    "supplier": "supplier", "供应商": "supplier",
    "customer": "customer", "客户": "customer",
    "member": "member", "会员": "member",
    "depot": "depot", "仓库": "depot",
    "account": "account", "账户": "account",
    "person": "person", "经手人": "person",
    "in_out_item": "in_out_item", "收支项目": "in_out_item",
    "unit": "unit", "单位": "unit",
    "department": "department", "部门": "department",
}


def _master_search_sql(ent_norm, ent_label, kw_raw, ctx):
    """主数据索引化 SQL 快路径（避免 REST 全量拉表与 10k 行截断，保留行级权限过滤）。"""
    t = ledgermod.tenant_subquery()
    eff_perm = permsmod._effective_ctx(getattr(ctx, "perm_ctx", None))
    like = ledgermod._like_esc(kw_raw) if kw_raw else ""

    def _int_or_raw(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return v

    def _num_or_none(v):
        if v in (None, ""):
            return None
        try:
            return round(float(v), 4)
        except (TypeError, ValueError):
            return None

    def _pack_slim(row):
        out = {}
        for k in (
            "id", "name", "supplier", "model", "unit", "basicUnit", "otherUnit", "ratio", "unitGroup",
            "mBarCode", "type", "serialNo", "enabled",
            "purchaseDecimal", "commodityDecimal", "wholesaleDecimal", "lowDecimal",
            "contacts", "telephone", "phoneNum", "address",
        ):
            v = row.get(k)
            if v in (None, ""):
                continue
            if k == "id":
                out[k] = _int_or_raw(v)
            elif k == "enabled":
                out[k] = bool(_int_or_raw(v))
            elif k in ("purchaseDecimal", "commodityDecimal", "wholesaleDecimal", "lowDecimal", "ratio"):
                nv = _num_or_none(v)
                if nv is not None:
                    out[k] = nv
            else:
                out[k] = v
        return out

    if ent_norm == "material":
        wheres = [f"IFNULL(m.delete_flag,'0')!='1'", f"m.tenant_id={t}"]
        if like:
            wheres.append(
                f"(m.name LIKE '%{like}%' OR IFNULL(m.model,'') LIKE '%{like}%' "
                f"OR IFNULL(m.standard,'') LIKE '%{like}%' "
                f"OR CONCAT(IFNULL(m.name,''), ' ', IFNULL(m.model,'')) LIKE '%{like}%' "
                "OR EXISTS (SELECT 1 FROM jsh_material_extend _me "
                "WHERE _me.material_id=m.id AND IFNULL(_me.delete_Flag,'0')!='1' "
                f"AND IFNULL(_me.bar_code,'') LIKE '%{like}%'))"
            )
        wsql = " AND ".join(wheres)
        cnt_rows = dbmod._run(f"SELECT COUNT(*) AS n FROM jsh_material m WHERE {wsql}", limit=1)["rows"]
        total_n = int(float(cnt_rows[0]["n"])) if cnt_rows else 0
        mrows = dbmod._run(
            "SELECT m.id, m.name, m.model, m.unit, CAST(m.enabled AS UNSIGNED) AS enabled, "
            "u.basic_unit, u.other_unit, u.ratio, u.name AS unit_group "
            "FROM jsh_material m "
            "LEFT JOIN jsh_unit u ON u.id = m.unit_id AND IFNULL(u.delete_flag,'0')!='1' "
            f"WHERE {wsql} ORDER BY m.id ASC LIMIT 30",
            limit=30,
        )["rows"] if total_n else []
        if mrows:
            for r in mrows:
                bu = str(r.get("basic_unit") or "").strip()
                ou = str(r.get("other_unit") or "").strip()
                ug = str(r.get("unit_group") or "").strip()
                ratio_val = r.get("ratio")
                if bu:
                    r["basicUnit"] = bu
                if ou:
                    r["otherUnit"] = ou
                if ratio_val not in (None, ""):
                    rn = _num_or_none(ratio_val)
                    if rn is not None and rn > 0:
                        r["ratio"] = rn
                    else:
                        r["ratio"] = None
                if ug:
                    r["unitGroup"] = ug
                if not str(r.get("unit") or "").strip() and bu:
                    r["unit"] = f"{bu}（{ug}）" if ug else bu
            id_csv = ",".join(str(int(float(r["id"]))) for r in mrows if r.get("id") not in (None, ""))
            ext_map = {}
            if id_csv:
                erows = dbmod._run(
                    "SELECT me.material_id, me.bar_code, me.purchase_decimal, "
                    "me.commodity_decimal, me.wholesale_decimal, me.low_decimal "
                    "FROM jsh_material_extend me "
                    f"WHERE me.material_id IN ({id_csv}) AND IFNULL(me.delete_Flag,'0')!='1' "
                    "ORDER BY CASE WHEN me.default_flag='1' THEN 0 ELSE 1 END, me.id ASC",
                    limit=max(len(mrows) * 4, 30),
                )["rows"]
                for er in erows:
                    mid = _int_or_raw(er.get("material_id"))
                    if mid not in ext_map:
                        ext_map[mid] = er
            for r in mrows:
                ex = ext_map.get(_int_or_raw(r.get("id"))) or {}
                r["mBarCode"] = ex.get("bar_code")
                r["purchaseDecimal"] = ex.get("purchase_decimal")
                r["commodityDecimal"] = ex.get("commodity_decimal")
                r["wholesaleDecimal"] = ex.get("wholesale_decimal")
                r["lowDecimal"] = ex.get("low_decimal")
        slim = [_pack_slim(r) for r in mrows]
        return {"entity": ent_label, "count": total_n, "items": slim}, f"共匹配到 {total_n} 条{ent_label}记录。"

    if ent_norm in ("supplier", "customer", "member"):
        stype = {"supplier": "供应商", "customer": "客户", "member": "会员"}[ent_norm]
        wheres = [f"IFNULL(s.delete_flag,'0')!='1'", f"s.tenant_id={t}", f"s.type='{stype}'"]
        if ent_norm in ("customer", "member") and eff_perm.customer_restricted:
            if not eff_perm.allowed_customers:
                wheres.append("1=0")
            else:
                wheres.append("s.id IN " + permsmod._in_list(eff_perm.allowed_customers))
        if like:
            wheres.append(
                f"(IFNULL(s.supplier,'') LIKE '%{like}%' OR IFNULL(s.contacts,'') LIKE '%{like}%' "
                f"OR IFNULL(s.telephone,'') LIKE '%{like}%')"
            )
        wsql = " AND ".join(wheres)
        cnt_rows = dbmod._run(f"SELECT COUNT(*) AS n FROM jsh_supplier s WHERE {wsql}", limit=1)["rows"]
        total_n = int(float(cnt_rows[0]["n"])) if cnt_rows else 0
        srows = dbmod._run(
            "SELECT s.id, s.supplier, s.type, s.contacts, s.telephone, s.phone_num AS phoneNum, "
            "s.address, CAST(s.enabled AS UNSIGNED) AS enabled "
            f"FROM jsh_supplier s WHERE {wsql} ORDER BY s.id ASC LIMIT 30",
            limit=30,
        )["rows"] if total_n else []
        slim = [_pack_slim(r) for r in srows]
        return {"entity": ent_label, "count": total_n, "items": slim}, f"共匹配到 {total_n} 条{ent_label}记录。"

    if ent_norm == "depot":
        wheres = [f"IFNULL(d.delete_Flag,'0')!='1'", f"d.tenant_id={t}"]
        if eff_perm.depot_restricted:
            if not eff_perm.allowed_depots:
                wheres.append("1=0")
            else:
                wheres.append("d.id IN " + permsmod._in_list(eff_perm.allowed_depots))
        if like:
            wheres.append(f"(IFNULL(d.name,'') LIKE '%{like}%' OR IFNULL(d.address,'') LIKE '%{like}%')")
        wsql = " AND ".join(wheres)
        cnt_rows = dbmod._run(f"SELECT COUNT(*) AS n FROM jsh_depot d WHERE {wsql}", limit=1)["rows"]
        total_n = int(float(cnt_rows[0]["n"])) if cnt_rows else 0
        drows = dbmod._run(
            "SELECT d.id, d.name, d.type, d.address, CAST(d.enabled AS UNSIGNED) AS enabled "
            f"FROM jsh_depot d WHERE {wsql} ORDER BY d.id ASC LIMIT 30",
            limit=30,
        )["rows"] if total_n else []
        slim = [_pack_slim(r) for r in drows]
        return {"entity": ent_label, "count": total_n, "items": slim}, f"共匹配到 {total_n} 条{ent_label}记录。"

    table_spec = {
        "account": ("jsh_account", "a", "delete_flag",
                    "a.id, a.name, a.serial_no AS serialNo, CAST(a.enabled AS UNSIGNED) AS enabled",
                    "(IFNULL(a.name,'') LIKE '%{lk}%' OR IFNULL(a.serial_no,'') LIKE '%{lk}%')"),
        "person": ("jsh_person", "p", "delete_flag",
                   "p.id, p.name, p.type, CAST(p.enabled AS UNSIGNED) AS enabled",
                   "(IFNULL(p.name,'') LIKE '%{lk}%' OR IFNULL(p.type,'') LIKE '%{lk}%')"),
        "in_out_item": ("jsh_in_out_item", "io", "delete_flag",
                        "io.id, io.name, io.type, CAST(io.enabled AS UNSIGNED) AS enabled",
                        "(IFNULL(io.name,'') LIKE '%{lk}%' OR IFNULL(io.type,'') LIKE '%{lk}%')"),
        "unit": ("jsh_unit", "u", "delete_flag",
                 "u.id, u.name, CAST(u.enabled AS UNSIGNED) AS enabled",
                 "IFNULL(u.name,'') LIKE '%{lk}%'"),
        "department": ("jsh_organization", "org", "delete_flag",
                       "org.id, org.org_abr AS name, org.org_no AS serialNo",
                       "(IFNULL(org.org_abr,'') LIKE '%{lk}%' OR IFNULL(org.org_no,'') LIKE '%{lk}%')"),
    }[ent_norm]
    tbl, al, del_col, sel_cols, kw_tpl = table_spec
    wheres = [f"IFNULL({al}.{del_col},'0')!='1'", f"{al}.tenant_id={t}"]
    if like:
        wheres.append(kw_tpl.format(lk=like))
    wsql = " AND ".join(wheres)
    cnt_rows = dbmod._run(f"SELECT COUNT(*) AS n FROM {tbl} {al} WHERE {wsql}", limit=1)["rows"]
    total_n = int(float(cnt_rows[0]["n"])) if cnt_rows else 0
    rows = dbmod._run(
        f"SELECT {sel_cols} FROM {tbl} {al} WHERE {wsql} ORDER BY {al}.id ASC LIMIT 30",
        limit=30,
    )["rows"] if total_n else []
    slim = [_pack_slim(r) for r in rows]
    return {"entity": ent_label, "count": total_n, "items": slim}, f"共匹配到 {total_n} 条{ent_label}记录。"


@register_tool(
    name="master_search", domain="master", risk="L0", read_only=True,
    desc="按关键词检索主数据（商品/供应商/客户/会员/仓库/账户/经手人/收支项目/单位/部门）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": "material|supplier|customer|member|depot|account|person|in_out_item|unit|department"},
            "keyword": {"type": "string", "description": "搜索关键词，可空"},
        },
        "required": ["entity"],
    },
    examples=["查一下所有仓库列表", "有哪些经手人", "找名称里带可乐的商品", "查找客户信息", "查询零售客户档案", "查会员信息"],
    domains=["master", "core", "sales", "inventory", "report", "analytics", "purchase", "finance"],
)
def _master_search(args, ctx):
    ent = str((args or {}).get("entity") or "material").strip().lower()
    kw = str((args or {}).get("keyword") or "").strip().lower()
    erp = ctx.erp
    if erp is None:
        return {"error": "ERP 客户端未连接"}, None
    if ent not in _ENT_ALIASES:
        return {"error": f"不支持的主数据类型：{ent}"}, None
    if isinstance(erp, erpmod.JshERP):
        try:
            return _master_search_sql(_ENT_ALIASES[ent], ent, str((args or {}).get("keyword") or "").strip(), ctx)
        except Exception:
            pass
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
        key_fields = ("name",
)
    else:
        return {"error": f"不支持的主数据类型：{ent}"}, None

    # T2⑤：主数据行级权限 —— 客户/会员按客户白名单、仓库按仓库白名单过滤
    if ent in ("customer", "客户", "member", "会员"):
        rows = scope_rows(rows, ctx, depot_key=None, organ_key="id", customer_only=True)
    elif ent in ("depot", "仓库"):
        rows = scope_rows(rows, ctx, depot_key="id", organ_key=None)
    if kw:
        rows = [r for r in rows if any(kw in str(r.get(f) or "").lower() for f in key_fields)]
    slim = []
    for r in rows[:30]:
        slim.append({
            k: r.get(k)
            for k in (
                "id", "name", "supplier", "model", "unit", "mBarCode", "type", "serialNo", "enabled",
                "purchaseDecimal", "commodityDecimal", "wholesaleDecimal", "lowDecimal",
                "contacts", "telephone", "phoneNum", "address",
            )
            if r.get(k) not in (None, "")
        })
    return {"entity": ent, "count": len(rows), "items": slim}, f"共匹配到 {len(rows)} 条{ent}记录。"


@register_tool(
    name="draft_master_create", domain="master", risk="L1", read_only=False, permission="btn:1",
    desc="起草新建主数据档案（商品/往来单位（客户/供应商/会员）/仓库/账户/经手人/收支项目/单位/分类；只出预览绝不写库）",
    args_schema=MASTER_CREATE_ARGS_SCHEMA,
    examples=list(MASTER_CREATE_EXAMPLES),
    domains=["master"],
    aliases=["建档", "新增档案"],
    terminal_on_draft=True,
)
def _draft_master_create(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("master.create", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "主数据草稿")


@register_tool(
    name="draft_master_update", domain="master", risk="L2", read_only=False, permission="btn:1",
    desc="起草修改已有主数据档案（带 before/after diff 与原因，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": MASTER_ENTITY_IDS},
            "id": {"type": "integer", "description": "档案 ID（与 name 二选一；不确定 ID 时直接传 name，禁止先跑 SQL 查 ID）"},
            "name": {"type": "string", "description": "档案名称（与 id 二选一，自动解析；同名多条会返回澄清候选）"},
            "changes": {"type": "object", "additionalProperties": True, "description": "需要修改的字段键值对"},
            "unit": {"type": "string", "description": "多单位商品改价时指定目标单位，可选"},
            "bar_code": {"type": "string", "description": "多单位商品改价时指定目标条码，可选"},
            "reason": {"type": "string", "description": "变更原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["entity", "changes", "reason"],
    },
    examples=["把可乐的备注改一下", "修改永辉超市的联系电话", "更新供应商档案的联系人信息"],
    domains=["master"],
    aliases=["改为", "改成", "修改档案", "更新档案", "地址", "联系电话"],
    terminal_on_draft=True,
)
def _draft_master_update(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("master.update", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "主数据修改草稿", obs_extra={"diff": action.get("diff") or []})


@register_tool(
    name="draft_master_toggle", domain="master", risk="L2", read_only=False, permission="btn:1",
    desc="起草启用或停用主数据档案（商品/往来单位/仓库/账户/经手人/收支项目/单位，只出预览绝不写库）",
    args_schema={
        "type": "object",
        "properties": {
            "entity": {"type": "string", "description": MASTER_ENTITY_IDS},
            "id": {"type": "integer", "description": "档案 ID（与 name 二选一；不确定 ID 时直接传 name）"},
            "name": {"type": "string", "description": "档案名称（与 id 二选一，自动解析；同名多条会返回澄清候选）"},
            "enabled": {"type": "boolean", "description": "true 启用 / false 停用"},
            "reason": {"type": "string", "description": "变更原因（必填，WP-1 已升为 HARD_REQUIRED）"},
        },
        "required": ["entity", "enabled", "reason"],
    },
    examples=["停用老仓库", "重新启用某个停用的客户档案", "把不再合作的供应商档案停用"],
    domains=["master"],
    aliases=["停用", "启用", "关停"],
    terminal_on_draft=True,
)
def _draft_master_toggle(args, ctx):
    from .. import actions as actmod
    action = actmod.resolve_action("master.toggle", args or {}, ctx.erp, omni_cfg=getattr(ctx, "omni_cfg", None))
    return draft_result(action, ctx, "主数据启停草稿", obs_extra={"diff": action.get("diff") or []})

