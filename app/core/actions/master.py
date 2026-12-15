#!/usr/bin/env python3
"""主数据新建（L1）与修改（L2/L3，带 before 快照与 diff）ActionDraft。

K1：所有用户字段必须先过 `schema.normalize_master_fields()`（Java camelCase 白名单、
只读字段硬拒、未知字段硬拒、期初字段自动升 L3、多单位改价澄清、序列号/批次/单位组护栏）。
"""
from ..erp import get_client
from .base import compute_diff, make_action_draft, master_before_snapshot
from .resolver import master_clarification, resolve_master_target
from .schema import ENTITY_LABELS, normalize_master_fields


def _l3_confirm_code(norm):
    fields = sorted(set(norm.get("l3_fields") or []))
    return "+".join(fields) if fields else ""


def _locate(entity, p, erp, kind, reason):
    """K2：支持只给 name 的主数据定位。返回 (rid, before_row, clarification, errors)。"""
    rid = p.get("id")
    name = str(p.get("name") or p.get("target_name") or "").strip()
    if rid not in (None, ""):
        return rid, None, None, []
    if not name:
        return None, None, None, [f"修改主数据必须指定档案 id 或名称（name）"]
    res = resolve_master_target(entity, name=name, erp=erp,
                               party_type=str(p.get("party_type") or p.get("type") or ""))
    if res["status"] == "ok":
        return res["id"], res.get("row"), None, []
    if res["status"] == "ambiguous":
        return None, None, master_clarification(entity, res, kind=kind), []
    cands = "、".join(str(c.get("label") or c.get("id")) for c in (res.get("candidates") or []))
    msg = res.get("message") or f"未找到 {entity}「{name}」"
    return None, None, None, [msg + (f"；最接近的档案：{cands}" if cands else "")]


def resolve_master_create(payload, erp=None):
    p = dict(payload or {})
    raw_entity = str(p.get("entity") or "").strip().lower()
    raw_fields = dict(p.get("fields") or {})
    # 客户/供应商/会员在 jshERP 共用往来单位实体（jsh_supplier），用 fields.type 区分。
    # 兼容模型直接传 entity=customer/member 或顶层 type/name 的写法。
    entity_aliases = {"customer": "supplier", "客户": "supplier",
                      "member": "supplier", "会员": "supplier",
                      "supplier": "supplier", "供应商": "supplier", "往来单位": "supplier"}
    entity = entity_aliases.get(raw_entity, raw_entity)
    if entity == "supplier":
        forced_type = {"customer": "客户", "客户": "客户", "member": "会员", "会员": "会员"}.get(raw_entity)
        if forced_type:
            raw_fields["type"] = forced_type
        elif not raw_fields.get("type") and p.get("type"):
            raw_fields["type"] = p.get("type")
        if not raw_fields.get("supplier") and not raw_fields.get("name"):
            nm = p.get("name") or p.get("supplier")
            if nm:
                raw_fields["name"] = nm
    if entity not in ENTITY_LABELS:
        return make_action_draft(
            "master.create", "master", "L1", "新建主数据",
            {"entity": entity, "fields": raw_fields},
            errors=[f"不支持的主数据实体：{entity}"],
        )
    norm = normalize_master_fields(entity, raw_fields, erp=erp, for_create=True)
    if norm.get("clarification"):
        return norm["clarification"]
    fields = dict(norm["fields"])
    errors = list(norm["errors"])
    label = ENTITY_LABELS[entity]
    if entity == "supplier":
        if not fields.get("supplier"):
            errors.append("往来单位必须提供名称（supplier）与类型（type=供应商/客户/会员）")
        if not fields.get("type"):
            errors.append("往来单位必须明确类型：新建客户请传 type=客户，供应商传 type=供应商，会员传 type=会员")
    elif entity != "supplier" and not fields.get("name"):
        errors.append(f"{label}必须提供名称（name）")
    disp = fields.get("supplier") or fields.get("name") or ""
    disp_label = fields.get("type") if entity == "supplier" and fields.get("type") else label
    risk = "L3" if norm.get("l3") else "L1"
    return make_action_draft(
        "master.create", "master", risk, f"新建{disp_label}「{disp}」",
        {"entity": entity, "fields": fields},
        target={"entity": entity},
        summary=f"新建{disp_label}：{disp}", errors=errors,
        warnings=list(norm.get("warnings") or []),
        confirm_code=_l3_confirm_code(norm),
    )


def resolve_master_update(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    entity = str(p.get("entity") or "").strip().lower()
    rid = p.get("id")
    raw_changes = dict(p.get("changes") or {})
    reason = str(p.get("reason") or "修改主数据档案").strip()
    if entity not in ENTITY_LABELS:
        return make_action_draft("master.update", "master", "L2", "修改主数据", p, reason=reason,
                                 errors=[f"不支持的主数据实体：{entity}"])
    rid, located, clarification, loc_errors = _locate(entity, p, erp, "master.update", reason)
    if clarification:
        return clarification
    if loc_errors:
        return make_action_draft("master.update", "master", "L2", "修改主数据", p, reason=reason,
                                 errors=loc_errors)
    before = master_before_snapshot(located) if located else (
        master_before_snapshot(erp.master_get(entity, int(rid))) if hasattr(erp, "master_get") else None)
    if not before:
        return make_action_draft("master.update", "master", "L2", f"修改{ENTITY_LABELS[entity]}", p,
                                 reason=reason, errors=[f"未找到 {entity} ID={rid}"])
    norm = normalize_master_fields(
        entity, raw_changes, erp=erp, before=before,
        unit=str(p.get("unit") or ""), bar_code=str(p.get("bar_code") or p.get("barcode") or ""),
    )
    if norm.get("clarification"):
        return norm["clarification"]
    changes = dict(norm["fields"])
    errors = list(norm["errors"])
    after = dict(before, **changes)
    after.pop("tenantId", None)
    diff = compute_diff(before, after, fields=list(changes.keys()))
    label = ENTITY_LABELS[entity]
    disp = before.get("supplier") or before.get("name") or str(rid)
    if errors:
        return make_action_draft(
            "master.update", "master", "L2", f"修改{label}「{disp}」",
            {"entity": entity, "id": int(rid), "fields": after},
            target={"entity": entity, "id": int(rid)},
            before=before, diff=diff, reason=reason,
            summary=f"修改{label}「{disp}」（{len(diff)} 项变更）",
            warnings=list(norm.get("warnings") or []), errors=errors,
        )
    if not diff:
        return make_action_draft("master.update", "master", "L2", f"修改{label}「{disp}」", p,
                                 before=before, reason=reason,
                                 warnings=list(norm.get("warnings") or []),
                                 errors=["未检测到任何变更字段"])
    risk = "L3" if norm.get("l3") else "L2"
    return make_action_draft(
        "master.update", "master", risk, f"修改{label}「{disp}」",
        {"entity": entity, "id": int(rid), "fields": after},
        target={"entity": entity, "id": int(rid)},
        before=before, diff=diff, reason=reason,
        summary=f"修改{label}「{disp}」（{len(diff)} 项变更）",
        warnings=list(norm.get("warnings") or []),
        confirm_code=_l3_confirm_code(norm),
    )


def resolve_master_toggle(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    entity = str(p.get("entity") or "").strip().lower()
    rid = p.get("id")
    enabled = bool(p.get("enabled"))
    reason = str(p.get("reason") or ("启用档案" if enabled else "停用档案")).strip()
    if entity not in ENTITY_LABELS or entity == "category":
        return make_action_draft("master.toggle", "master", "L2", "启停主数据", p, reason=reason,
                                 errors=[f"实体 {entity} 不支持启用/停用"])
    rid, located, clarification, loc_errors = _locate(entity, p, erp, "master.toggle", reason)
    if clarification:
        return clarification
    if loc_errors:
        return make_action_draft("master.toggle", "master", "L2", "启停主数据", p, reason=reason,
                                 errors=loc_errors)
    before = master_before_snapshot(located) if located else (
        master_before_snapshot(erp.master_get(entity, int(rid))) if hasattr(erp, "master_get") else None)
    if not before:
        return make_action_draft("master.toggle", "master", "L2", f"启停{ENTITY_LABELS[entity]}", p,
                                 reason=reason, errors=[f"未找到 {entity} ID={rid}"])
    old_en = bool(before.get("enabled", True))
    diff = compute_diff({"enabled": old_en}, {"enabled": enabled})
    warnings = []
    if not enabled and entity in ("material", "depot"):
        # spec/editing-and-edge-cases.md 场景 4.5：停用前提示非零库存 / 未完成单据影响范围
        impact = None
        try:
            from .. import ledger as ledgermod
            impact = ledgermod.master_disable_impact(entity, rid)
        except Exception:
            impact = None
        if impact:
            if impact.get("stock_rows"):
                warnings.append(
                    f"该{ENTITY_LABELS[entity]}仍有非零库存（{impact['stock_rows']} 条记录，合计 {round(impact['stock_total'], 2)}），"
                    "停用后相关出入库与查询将受影响，请确认"
                )
            if impact.get("open_orders"):
                warnings.append(f"仍有 {impact['open_orders']} 张未完成单据（未审核/部分履约）引用该{ENTITY_LABELS[entity]}，停用前请先处理")
    label = ENTITY_LABELS[entity]
    disp = before.get("supplier") or before.get("name") or str(rid)
    act = "启用" if enabled else "停用"
    return make_action_draft(
        "master.toggle", "master", "L2", f"{act}{label}「{disp}」",
        {"entity": entity, "id": int(rid), "enabled": enabled},
        target={"entity": entity, "id": int(rid)},
        before=before, diff=diff, reason=reason,
        summary=f"{act}{label}「{disp}」",
        warnings=warnings,
    )


def execute_master_action(action, erp):
    kind = action.get("kind")
    p = action.get("payload") or {}
    if kind == "master.create":
        return erp.master_create(p["entity"], p["fields"])
    if kind == "master.update":
        return erp.master_update(p["entity"], p["fields"])
    if kind == "master.toggle":
        return erp.master_set_status(p["entity"], p["id"], p["enabled"])
    return {"ok": False, "message": f"不支持的 master 操作：{kind}"}
