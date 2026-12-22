#!/usr/bin/env python3
"""统一 ActionDraft 门面：prepare_action（签令牌）与 execute_action（过闸门执行+审计）。"""
from .. import config as cfgmod
from .. import events as eventsmod
from .. import gate as gatemod
from .. import perms as permsmod
from ..erp import get_client
from .base import (
    apply_batch_escalation,
    clarify_if_missing,
    domain_of_kind,
    is_clarification,
    make_clarification,
    merge_concurrent_ops,
    patch_action,
    snapshot_hash,
    validate_action_draft,
)
from . import bill as _billmod
from .bill import execute_bill_action, resolve_bill_create, resolve_bill_update
from .finance import execute_finance_action, resolve_finance_create, resolve_finance_update
from .master import execute_master_action, resolve_master_create, resolve_master_toggle, resolve_master_update
from .workflow import (
    execute_workflow_action,
    fetch_live_before,
    resolve_audit_action,
    resolve_order_close_action,
    resolve_void_action,
)


def resolve_action(kind, payload, erp=None, omni_cfg=None):
    """解析 ActionDraft v2；缺 HARD_REQUIRED 或实体歧义时返回 ClarificationRequest。

    K3 Clarification Gate（ADR-16 / R15）：关键交易要素缺失时**绝不生成可提交草稿与令牌**。
    """
    erp = erp or get_client()
    # RequestFrame 确定性约束强制（服务端）：显式负数不得被模型改写成正数/日期不丢/单号不冲突
    try:
        from ..request_frame import current_request_frame
        _rf = current_request_frame()
        if _rf and getattr(_rf, "text", ""):
            _enf = _rf.enforce_action(kind, payload)
            if _enf.violations:
                _v = _enf.violations[0]
                return make_clarification(
                    kind, domain_of_kind(kind),
                    [{"field": _v.get("field") or "constraint",
                      "label": _v.get("label") or "输入约束",
                      "reason": _v.get("reason") or ""}],
                    question=_v.get("message") or "输入约束冲突，请确认后再起草。",
                    partial_payload=payload if isinstance(payload, dict) else {},
                )
            if isinstance(_enf.payload, dict):
                payload = _enf.payload
    except Exception:
        pass
    clar = clarify_if_missing(kind, payload)
    if clar is not None:
        return clar
    if kind == "bill.create":
        act = _billmod.resolve_bill_create(payload, erp)
    elif kind == "bill.update":
        act = resolve_bill_update(payload, erp)
    elif kind == "finance.create":
        act = resolve_finance_create(payload, erp)
    elif kind == "finance.update":
        act = resolve_finance_update(payload, erp)
    elif kind == "master.create":
        act = resolve_master_create(payload, erp)
    elif kind == "master.update":
        act = resolve_master_update(payload, erp)
    elif kind == "master.toggle":
        act = resolve_master_toggle(payload, erp)
    elif kind in ("bill.audit", "bill.unaudit", "finance.audit", "finance.unaudit"):
        p = dict(payload or {})
        p["target_type"] = "financial" if kind.startswith("finance.") else "bill"
        p["to_status"] = "0" if kind.endswith("unaudit") else "1"
        act = resolve_audit_action(p, erp)
    elif kind == "order.close":
        act = resolve_order_close_action(payload, erp)
    elif kind in ("bill.void", "finance.void"):
        p = dict(payload or {})
        p["target_type"] = "financial" if kind.startswith("finance.") else "bill"
        act = resolve_void_action(p, erp)
    else:
        raise ValueError(f"不支持的 ActionDraft kind：{kind}")
    if is_clarification(act):
        return act
    cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
    threshold = int((cfg or {}).get("l3_batch_threshold") or 5)
    act = apply_batch_escalation(act, threshold)
    # K5 业务防重：仅在 omni 启用时挂载（omni.enabled=False 保持 v5 原行为，R6）
    if (cfg or {}).get("enabled") and (cfg or {}).get("dedupe_check", True):
        try:
            from .. import dedupe as dedupemod
            dedupemod.attach(act)
        except Exception:
            pass
    return act


def prepare_action(action_draft, meta=None, perm_ctx=None, omni_cfg=None):
    """校验权限并签发 Gate v2 确认令牌（澄清对象永不签发令牌）。"""
    if is_clarification(action_draft):
        question = str(action_draft.get("question") or action_draft.get("summary") or "需要补充关键信息")
        errs = [str(e) for e in (action_draft.get("errors") or []) if e] or [question]
        return {"ok": False, "status": "needs_clarification", "errors": errs,
                "message": question, "action": action_draft,
                "clarification": action_draft, "confirm_token": ""}
    errs = validate_action_draft(action_draft)
    if errs:
        return {"ok": False, "errors": errs, "message": "；".join(errs),
                "action": action_draft, "confirm_token": ""}
    ok_perm, reason_perm = permsmod.check_action_allowed(action_draft, perm_ctx=perm_ctx, omni_cfg=omni_cfg)
    if not ok_perm:
        return {"ok": False, "errors": [reason_perm], "message": reason_perm,
                "action": action_draft, "confirm_token": ""}
    bh = snapshot_hash(action_draft.get("before"))
    risk = action_draft.get("risk", "L1")
    token = gatemod.issue_v2(
        action_draft,
        meta=meta or {},
        risk=risk,
        before_hash=bh,
        required_role="admin" if risk == "L3" else "",
        confirm_code=action_draft.get("confirm_code") or "",
    )
    return {"ok": True, "errors": [], "action": action_draft, "confirm_token": token}


def execute_action(token, action_draft, erp=None, confirm_code="",
                   source="omni", raw_text="", operator="", role=None,
                   perm_ctx=None, omni_cfg=None):
    """人工确认后唯一写入入口：权限 + Gate v2 校验 + 乐观锁 + ERP 写入 + 审计 + 事件。"""
    if is_clarification(action_draft):
        return {"ok": False, "need_confirm": True, "status": "needs_clarification",
                "message": "该操作仍需补充关键信息，不能提交（ClarificationRequest 不携带令牌）"}
    erp = erp or get_client()
    cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
    eff_role = role or cfgmod.current_role() or ("admin" if not cfgmod.current_request_user() else "member")
    eff_op = operator or cfgmod.current_username() or "管理员"

    allowed_levels = {str(x).upper() for x in (cfg.get("write_levels") or [])}
    if cfg.get("allow_l3_admin"):
        allowed_levels.add("L3")

    ok_perm, reason_perm = permsmod.check_action_allowed(action_draft, perm_ctx=perm_ctx, omni_cfg=cfg)
    if not ok_perm:
        gatemod.log_action_rejected(reason_perm, action_draft, source=source, raw_text=raw_text, operator=eff_op)
        return {"ok": False, "need_confirm": True, "message": reason_perm}

    risk = str((action_draft or {}).get("risk") or "L1").upper()

    # T3②（ADR-28 / R16）：L2/L3 提交前强制实时拉取 ERP 权限，实现 0 秒权限撤销窗口。
    # 读缓存（15s）只用于 L0/L1 与工具暴露；写提交一律 force=True 现查，失败即拒绝（fail-closed）。
    if risk in ("L2", "L3"):
        try:
            live_ctx = permsmod.resolve_permissions(
                erp=erp, force=True,
                login=(perm_ctx.login if perm_ctx is not None else None),
                uid=(perm_ctx.uid if perm_ctx is not None else None),
                role=(perm_ctx.role if perm_ctx is not None else eff_role),
            )
        except Exception as e:
            msg = f"实时权限校验失败，已拒绝提交：{str(e)[:120]}"
            gatemod.log_action_rejected(msg, action_draft, source=source, raw_text=raw_text, operator=eff_op)
            return {"ok": False, "need_confirm": True, "message": msg}
        ok_live, reason_live = permsmod.check_action_allowed(action_draft, perm_ctx=live_ctx, omni_cfg=cfg)
        if not ok_live:
            gatemod.log_action_rejected(reason_live, action_draft, source=source, raw_text=raw_text, operator=eff_op)
            return {"ok": False, "need_confirm": True, "message": reason_live}
    live_before = None
    if risk in ("L2", "L3"):
        try:
            live_before = fetch_live_before(action_draft, erp)
        except Exception:
            live_before = None

    ok, meta, reason = gatemod.check_v2(
        token, action_draft, live_before=live_before,
        role=eff_role, confirm_code=confirm_code, allowed_levels=allowed_levels,
    )
    if not ok:
        gatemod.log_action_rejected(reason, action_draft, source=source, raw_text=raw_text, operator=eff_op)
        return {"ok": False, "need_confirm": True, "message": reason}

    kind = action_draft.get("kind")
    try:
        if kind in ("bill.create", "bill.update"):
            res = execute_bill_action(action_draft, erp)
        elif kind in ("finance.create", "finance.update"):
            res = execute_finance_action(action_draft, erp)
        elif kind in ("master.create", "master.update", "master.toggle"):
            res = execute_master_action(action_draft, erp)
        else:
            res = execute_workflow_action(action_draft, erp)
    except Exception as e:
        res = {"ok": False, "message": str(e)}

    if res.get("ok"):
        gatemod.log_action_write(meta, action_draft, res, source=source, raw_text=raw_text, operator=eff_op)
        try:
            erp.invalidate("")
        except Exception:
            pass
        try:
            from .. import dedupe as dedupemod
            dedupemod.invalidate()
        except Exception:
            pass
        try:
            eventsmod.emit("action.committed", {
                "kind": kind, "risk": risk, "operator": eff_op,
                "result": {k: res.get(k) for k in ("ok", "number", "id", "ids", "status", "amount", "total") if k in res},
            })
        except Exception:
            pass
    return res
