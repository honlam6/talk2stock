#!/usr/bin/env python3
"""主数据新建（L1）与修改（L2/L3，带 before 快照与 diff）ActionDraft。

K1：所有用户字段必须先过 `schema.normalize_master_fields()`（Java camelCase 白名单、
只读字段硬拒、未知字段硬拒、期初字段自动升 L3、多单位改价澄清、序列号/批次/单位组护栏）。
"""
from ..erp import get_client
from .base import compute_diff, make_action_draft, master_before_snapshot
from .schema import ENTITY_LABELS, MASTER_FIELD_SCHEMAS, normalize_master_fields


def _l3_confirm_code(norm):
    fields = sorted(set(norm.get("l3_fields") or []))
    return "+".join(fields) if fields else ""


def resolve_master_create(payload, erp=None):
    p = dict(payload or {})
    entity = str(p.get("entity") or "").strip().lower()
    raw_fields = dict(p.get("fields") or {})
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
    if entity == "supplier" and not fields.get("supplier"):
        errors.append("往来单位必须提供名称（supplier）与类型（type=供应商/客户/会员）")
    elif entity != "supplier" and not fields.get("name"):
        errors.append(f"{label}必须提供名称（name）")
    disp = fields.get("supplier") or fields.get("name") or ""
    risk = "L3" if norm.get("l3") else "L1"
    return make_action_draft(
        "master.create", "master", risk, f"新建{label}「{disp}」",
        {"entity": entity, "fields": fields},
        target={"entity": entity},
        summary=f"新建{label}：{disp}", errors=errors,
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
    if not rid:
        return make_action_draft("master.update", "master", "L2", "修改主数据", p, reason=reason,
                                 errors=["修改主数据必须指定档案 id"])
    before = master_before_snapshot(erp.master_get(entity, int(rid))) if hasattr(erp, "master_get") else None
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
    if not rid:
        return make_action_draft("master.toggle", "master", "L2", "启停主数据", p, reason=reason,
                                 errors=["必须指定档案 id"])
    before = master_before_snapshot(erp.master_get(entity, int(rid))) if hasattr(erp, "master_get") else None
    if not before:
        return make_action_draft("master.toggle", "master", "L2", f"启停{ENTITY_LABELS[entity]}", p,
                                 reason=reason, errors=[f"未找到 {entity} ID={rid}"])
    old_en = bool(before.get("enabled", True))
    diff = compute_diff({"enabled": old_en}, {"enabled": enabled})
    label = ENTITY_LABELS[entity]
    disp = before.get("supplier") or before.get("name") or str(rid)
    act = "启用" if enabled else "停用"
    return make_action_draft(
        "master.toggle", "master", "L2", f"{act}{label}「{disp}」",
        {"entity": entity, "id": int(rid), "enabled": enabled},
        target={"entity": entity, "id": int(rid)},
        before=before, diff=diff, reason=reason,
        summary=f"{act}{label}「{disp}」",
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
