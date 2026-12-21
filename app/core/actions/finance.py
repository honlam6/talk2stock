#!/usr/bin/env python3
"""财务 6 类单据 ActionDraft 解析与执行器（收款/付款/收入/支出/转账/收预付款）。"""
import time

from ..erp import FINANCIAL_TYPES, get_client
from .base import (
    _normalize_oper_time,
    attach_replace_slot,
    bill_before_snapshot,
    compute_diff,
    make_action_draft,
)
from .resolver import resolve_bill_target

FIN_LABEL = {
    "money_in": "收款单",
    "money_out": "付款单",
    "item_in": "收入单",
    "item_out": "支出单",
    "giro": "转账单",
    "advance_in": "收预付款",
}

#: 单一事实来源：模型/用户可用的中文说法 → 底层类型码（schema 枚举也由此派生）
FTYPE_ALIASES = {
    "收款": "money_in", "收款单": "money_in", "收钱": "money_in",
    "付款": "money_out", "付款单": "money_out", "付钱": "money_out",
    "收入": "item_in", "收入单": "item_in",
    "支出": "item_out", "支出单": "item_out", "费用": "item_out",
    "转账": "giro", "转账单": "giro", "划转": "giro",
    "预付": "advance_in", "收预付款": "advance_in", "预收款": "advance_in",
}

#: 暴露给模型的枚举（码 + 中文说法），schema 与校验共用
FTYPE_ENUM = list(FIN_LABEL.keys()) + list(FTYPE_ALIASES.keys())


def normalize_ftype(raw):
    """归一化财务单类型；无法识别返回 None（调用方必须 fail-closed，不得默认成收款）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s in FIN_LABEL:
        return s
    return FTYPE_ALIASES.get(s)


def _num(v, default=0.0):
    try:
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def resolve_finance_create(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    raw_ftype = p.get("ftype")
    ftype = normalize_ftype(raw_ftype)
    if ftype is None:
        # 根因修复：过去 `or "money_in"` 会把缺失/非法类型静默变成「收款单」（写语义 fail-open）
        return attach_replace_slot(make_action_draft(
            "finance.create", "finance", "L1", "财务单类型缺失或无法识别", p,
            errors=["请指定财务单类型 ftype（%s）" % " / ".join(FIN_LABEL.keys())]), p)
    p["ftype"] = ftype
    ptype, _, party_type, _ = FINANCIAL_TYPES[ftype]
    errors, warnings = [], []
    party_name = str(p.get("party") or "").strip()
    organ_id = None
    if party_type:
        if not party_name:
            errors.append(f"缺少{party_type}名称")
        else:
            prow, pkind = erp.find_party(party_name, party_type)
            if prow:
                organ_id = prow.get("id")
            elif pkind == "ambiguous":
                warnings.append(f"{party_type}「{party_name}」有多个同名档案")
            else:
                warnings.append(f"将新建{party_type}：{party_name}")

    acc_id = p.get("account_id")
    acc_name = str(p.get("account") or "").strip()
    if not acc_id and acc_name.isdigit():
        # 用户直接给账户 ID（「账户 ID 17」）：按 ID 精确解析，不当账户名匹配
        for a in (erp.accounts() or []):
            if str(a.get("id")) == acc_name:
                acc_id = a.get("id")
                acc_name = ""
                break
    if not acc_id and acc_name:
        for a in (erp.accounts() or []):
            if str(a.get("name") or "").strip() == acc_name:
                acc_id = a.get("id")
                break
        if not acc_id:
            errors.append(f"未找到结算账户：{acc_name}")
    if not acc_id and ftype != "advance_in":
        acc_id = erp.default_account_id()

    # 收支项目：支持按名称解析（模型/用户只会说「水电费」，不会知道 ID）
    in_out_item_id = p.get("in_out_item_id")
    item_name = str(p.get("in_out_item") or "").strip()
    if not in_out_item_id and item_name:
        try:
            items = erp.in_out_items() or []
        except Exception:  # noqa: BLE001
            items = []
        exact = [i for i in items if str(i.get("name") or "").strip() == item_name]
        fuzzy = [i for i in items if item_name in str(i.get("name") or "")]
        hits = exact or fuzzy
        if len(hits) == 1:
            in_out_item_id = hits[0].get("id")
        elif len(hits) > 1:
            errors.append("收支项目「%s」有多个匹配：%s，请说得更具体"
                          % (item_name, "、".join(str(i.get("name")) for i in hits[:5])))
        else:
            avail = "、".join(str(i.get("name")) for i in items[:8]) or "（系统里还没有收支项目）"
            errors.append("没有收支项目「%s」；现有：%s。可改用现有项目，或先在 ERP 里新建"
                          % (item_name, avail))

    # 顶层 to_account（名称或数字 ID）统一解析，供 giro / advance_in 使用
    top_to_acc_id = p.get("to_account_id")
    top_to_acc_name = str(p.get("to_account") or "").strip()
    if not top_to_acc_id and top_to_acc_name:
        if top_to_acc_name.isdigit():
            for a in (erp.accounts() or []):
                if str(a.get("id")) == top_to_acc_name:
                    top_to_acc_id = a.get("id")
                    break
        else:
            for a in (erp.accounts() or []):
                if str(a.get("name") or "").strip() == top_to_acc_name:
                    top_to_acc_id = a.get("id")
                    break
            if not top_to_acc_id:
                errors.append(f"未找到转入/收款账户：{top_to_acc_name}")

    raw_rows = list(p.get("rows") or [])
    if not raw_rows and _num(p.get("amount")) > 0:
        raw_rows = [{
            "eachAmount": _num(p.get("amount")),
            "billNumber": str(p.get("source_number") or p.get("target_bill_no") or ""),
            "inOutItemId": in_out_item_id,
            "accountId": top_to_acc_id,
            "remark": str(p.get("remark") or ""),
        }]
    if not raw_rows:
        errors.append("缺少财务明细行或金额必须大于 0")

    clean_rows = []
    total_amt = 0.0
    for idx, r in enumerate(raw_rows, 1):
        ea = abs(round(_num(r.get("eachAmount") or r.get("amount")), 2))
        if ea <= 0:
            errors.append(f"第{idx}行金额必须大于 0")
        row_out = {"eachAmount": ea, "remark": str(r.get("remark") or p.get("remark") or "")}
        src_no = str(r.get("source_number") or r.get("billNumber") or "").strip()
        if src_no:
            row_out["billNumber"] = src_no
            if ftype in ("money_in", "money_out") and hasattr(erp, "bill_detail_by_number"):
                det = erp.bill_detail_by_number(src_no)
                if det and det.get("head"):
                    hd = det["head"]
                    if hd.get("id"):
                        row_out["billId"] = int(hd["id"])
                    # 校验核销金额不超过源单未结金额
                    unpaid = None
                    if hd.get("unpaid") is not None:
                        unpaid = round(_num(hd.get("unpaid")), 2)
                    elif hd.get("totalPrice") is not None:
                        gross = abs(_num(hd.get("discountLastMoney") or hd.get("totalPrice")))
                        paid = abs(_num(hd.get("changeAmount"))) + abs(_num(hd.get("finishDebt")))
                        unpaid = round(max(gross - paid, 0.0), 2)
                    if unpaid is not None:
                        row_out["needDebt"] = unpaid
                        if ea > unpaid + 0.01:
                            errors.append(f"第{idx}行核销金额 {ea} 超过源单 {src_no} 未结金额 {unpaid}")
                elif r.get("source_number"):
                    errors.append(f"第{idx}行未找到待核销源单：{src_no}")
        if r.get("inOutItemId"):
            row_out["inOutItemId"] = int(r["inOutItemId"])
        if ftype in ("giro", "advance_in"):
            to_acc = r.get("accountId") or top_to_acc_id
            _to_name = str(r.get("to_account") or "").strip()
            if not to_acc and _to_name.isdigit():
                # 转入账户按 ID 给定时精确匹配（「账户 ID 18」）
                for a in (erp.accounts() or []):
                    if str(a.get("id")) == _to_name:
                        to_acc = a.get("id")
                        break
            if not to_acc and _to_name:
                for a in (erp.accounts() or []):
                    if str(a.get("name") or "").strip() == _to_name:
                        to_acc = a.get("id")
                        break
            if not to_acc:
                errors.append(f"第{idx}行缺少{'转入账户' if ftype=='giro' else '收款账户'}")
            elif ftype == "giro" and str(to_acc) == str(acc_id):
                errors.append("转账单转出账户与转入账户不能相同")
            else:
                row_out["accountId"] = int(to_acc)
        clean_rows.append(row_out)
        total_amt += ea

    normalized = {
        "ftype": ftype,
        "party": party_name,
        "organ_id": organ_id,
        "account_id": acc_id,
        "bill_time": _normalize_oper_time(p.get("bill_time")),
        "discount_money": abs(round(_num(p.get("discount_money")), 2)),
        "hands_person_id": p.get("hands_person_id"),
        "remark": str(p.get("remark") or ""),
        "status": str(p.get("status") if p.get("status") not in (None, "") else "0"),
        "rows": clean_rows,
    }
    if abs(_num(normalized.get("discount_money"))) > round(total_amt, 2) + 0.01:
        errors.append(f"优惠金额 {_num(normalized.get('discount_money'))} 大于收付款合计 {round(total_amt, 2)}，拒绝签发令牌（E07）")
    label = FIN_LABEL.get(ftype, ptype)
    summary = f"新建{label}" + (f" · {party_name}" if party_name else "") + f" · 金额 {round(total_amt, 2)} 元"
    return attach_replace_slot(make_action_draft(
        "finance.create", "finance", "L1", f"起草{label}", normalized,
        target={"ftype": ftype, "organ_id": organ_id},
        summary=summary, warnings=warnings, errors=errors,
    ), p)


# --------------------------------------------------------------------------
# K4 · 财务单结构化 header_ops + item_ops（绑定 account_item.id）与确定性重算
# --------------------------------------------------------------------------
_FIN_ROW_ALIASES = {
    "amount": "eachAmount", "each_amount": "eachAmount",
    "in_out_item_id": "inOutItemId", "account_id": "accountId",
    "bill_id": "billId", "bill_number": "billNumber", "source_number": "billNumber",
}
_FIN_ROW_DIFF_FIELDS = ("eachAmount", "inOutItemId", "accountId", "billId", "billNumber", "remark")
_FIN_MONEY_HEADER_FIELDS = ("discountMoney", "totalPrice", "changeAmount", "accountId")


def _ftype_from_head(head):
    t = str((head or {}).get("type") or "")
    for ftype, spec in FINANCIAL_TYPES.items():
        if spec[0] == t:
            return ftype
    return ""


def _row_id(row):
    return str((row or {}).get("id") or "")


def _normalize_header_ops(header_ops):
    out = []
    if isinstance(header_ops, dict):
        for f, v in header_ops.items():
            out.append({"field": str(f), "value": v})
    elif isinstance(header_ops, (list, tuple)):
        for op in header_ops:
            if not isinstance(op, dict):
                continue
            field = str(op.get("field") or op.get("name") or "").strip()
            if not field:
                continue
            val = op.get("value") if "value" in op else op.get("to", op.get("after"))
            out.append({"field": field, "value": val})
    return out


def _normalize_item_ops(item_ops):
    """规范化 item_ops；对已规范化的 ops（含 fields 子字典）保持幂等。"""
    out = []
    for op in (item_ops or []):
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op") or op.get("action") or "update").strip().lower()
        if kind not in ("add", "update", "delete"):
            kind = "update"
        rid = op.get("id") if op.get("id") is not None else op.get("item_id")
        fields = {}
        if isinstance(op.get("fields"), dict):
            for k, v in op["fields"].items():
                fields[_FIN_ROW_ALIASES.get(str(k), str(k))] = v
        else:
            src = op.get("row") if isinstance(op.get("row"), dict) else op
            for k, v in src.items():
                if k in ("op", "action", "id", "item_id", "index", "row", "fields"):
                    continue
                fields[_FIN_ROW_ALIASES.get(str(k), str(k))] = v
        out.append({"op": kind, "id": ("" if rid is None else str(rid)),
                    "index": op.get("index"), "fields": fields})
    return out


def _recompute_fin_head(head, rows, ftype, warnings=None):
    """严守「付款单明细正、表头负」铁律重算 totalPrice / changeAmount。"""
    head = dict(head or {})
    spec = FINANCIAL_TYPES.get(ftype)
    if not spec:
        return head
    _ptype, _pre, _party, neg = spec
    total = round(sum(abs(_num(r.get("eachAmount"))) for r in rows), 2)
    disc = abs(round(_num(head.get("discountMoney")), 2))
    change_amt = round(max(total - disc, 0.0), 2) if ftype in ("money_in", "money_out") else total
    old_total = head.get("totalPrice")
    head["totalPrice"] = -total if neg else total
    head["changeAmount"] = -change_amt if neg else change_amt
    if disc > 0:
        head["discountMoney"] = disc
    if warnings is not None and old_total is not None and _num(old_total) != _num(head["totalPrice"]):
        warnings.append(f"表头 totalPrice 已按明细重算：{old_total} → {head['totalPrice']}")
    return head


def apply_ops_to_state(head, items, header_ops=None, item_ops=None, erp=None):
    """把结构化 header_ops + item_ops 应用到财务单状态并确定性重算。"""
    base_head = dict(head or {})
    base_items = [dict(r) for r in (items or []) if isinstance(r, dict)]
    h_ops = _normalize_header_ops(header_ops)
    i_ops = _normalize_item_ops(item_ops)
    errors, warnings, diff = [], [], []

    after = dict(base_head)
    for op in h_ops:
        f = op["field"]
        before_v = after.get(f)
        after[f] = op["value"]
        if before_v != op["value"]:
            diff.append({"field": f, "before": before_v, "after": op["value"]})

    rows = [dict(r) for r in base_items]
    for n, op in enumerate(i_ops, 1):
        kind, rid, fields = op["op"], op["id"], op["fields"]
        if kind == "add":
            new_row = dict(fields)
            if "eachAmount" in new_row:
                new_row["eachAmount"] = abs(round(_num(new_row.get("eachAmount")), 2))
            rows.append(new_row)
            continue
        hit = None
        if rid:
            hit = next((r for r in rows if _row_id(r) == rid), None)
        elif op.get("index") is not None:
            try:
                hit = rows[int(op["index"])]
            except (IndexError, ValueError, TypeError):
                hit = None
        if hit is None:
            errors.append(f"item_ops 第{n}条未找到明细行 id={rid or op.get('index')}")
            continue
        if kind == "delete":
            rows = [r for r in rows if r is not hit]
            diff.append({"field": f"rows[id={rid}].deleted", "before": True, "after": False})
            continue
        before_row = dict(hit)
        hit.update(fields)
        idx = rows.index(hit)
        # 明细金额一律传正数（后端 AccountItemService 内部自动取负）
        if "eachAmount" in hit:
            raw_ea = _num(hit.get("eachAmount"))
            if raw_ea < 0:
                warnings.append(f"第{idx + 1}行金额按 jshERP 口径取绝对值（明细必须传正数）")
            hit["eachAmount"] = abs(round(raw_ea, 2))
        for f in _FIN_ROW_DIFF_FIELDS:
            if before_row.get(f) != hit.get(f):
                diff.append({"field": f"rows[{idx}].{f}", "before": before_row.get(f), "after": hit.get(f)})

    if not rows:
        errors.append("至少需要一行财务明细（不能把明细行全部删空）")
    for idx, r in enumerate(rows, 1):
        if abs(_num(r.get("eachAmount"))) <= 0:
            errors.append(f"第{idx}行金额必须大于 0")
    ftype = _ftype_from_head(base_head)
    money_touched = bool(i_ops) or any(op["field"] in _FIN_MONEY_HEADER_FIELDS for op in h_ops)
    if money_touched and ftype:
        after = _recompute_fin_head(after, rows, ftype, warnings)
        total = round(sum(abs(_num(r.get("eachAmount"))) for r in rows), 2)
        if abs(_num(after.get("discountMoney"))) > total + 0.01:
            errors.append(f"优惠金额 {_num(after.get('discountMoney'))} 大于收付款合计 {total}，拒绝签发令牌（E07）")
    return {"head": after, "rows": rows, "errors": errors, "warnings": warnings,
            "diff": diff, "header_ops": h_ops, "item_ops": i_ops, "ftype": ftype}


def resolve_finance_update(payload, erp=None):
    """L2 改财务单：支持结构化 header_ops + item_ops（绑定 account_item.id）与确定性重算。"""
    erp = erp or get_client()
    p = dict(payload or {})
    bill_no = str(p.get("number") or p.get("bill_no") or "").strip()
    reason = str(p.get("reason") or "修改未审核财务单").strip()
    if not bill_no:
        return attach_replace_slot(make_action_draft(
            "finance.update", "finance", "L2", "修改财务单", p, reason=reason,
            errors=["缺少原财务单编号 number"],
        ), p)
    res = resolve_bill_target("financial", bill_no, erp=erp)
    det = res.get("detail") if res.get("status") == "ok" else None
    if not det or not det.get("head"):
        return attach_replace_slot(make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, reason=reason,
            errors=[res.get("message") or f"未找到财务单 {bill_no}"],
        ), p)
    head = det["head"]
    base_items = [dict(r) for r in (det.get("items") or []) if isinstance(r, dict)]
    status = str(head.get("status") or "")
    if status != "0":
        act = make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, before=head, reason=reason,
            errors=[f"财务单 {bill_no} 状态为 {status}（非未审核），不能直接修改，请先反审核"],
        )
        act["alternatives"] = [
            {"path": "A", "action": "finance.unaudit",
             "desc": "先起草反审核（L2）→ 确认后再修改 → 再审核"},
            {"path": "B", "action": "reverse", "desc": "生成红冲冲销单 + 重开正确新单"},
        ]
        return attach_replace_slot(act, p)

    header_ops = p.get("header_ops")
    item_ops = p.get("item_ops")
    if header_ops or item_ops:
        st = apply_ops_to_state(head, base_items, header_ops, item_ops, erp=erp)
        act = make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}",
            {"head_id": head.get("id"), "bill_no": bill_no, "number": bill_no,
             "info": st["head"], "rows": st["rows"],
             "header_ops": st["header_ops"], "item_ops": st["item_ops"]},
            target={"target_type": "financial", "id": head.get("id"), "number": bill_no},
            before=bill_before_snapshot(head), diff=st["diff"], reason=reason,
            summary=f"修改未审核财务单 {bill_no}（{len(st['diff'])} 项变更）",
            warnings=st["warnings"], errors=st["errors"],
        )
        act["ops"] = {"header_ops": st["header_ops"], "item_ops": st["item_ops"],
                      "base_head": dict(head), "base_items": base_items}
        return attach_replace_slot(act, p)

    # —— 兼容旧路径：changes + 整表 rows 透传（行为与 v5 完全一致）——
    changes = dict(p.get("changes") or {})
    changes.pop("tenantId", None)
    after = dict(head, **changes)
    diff = compute_diff(head, after, fields=list(changes.keys()))
    if not diff and not p.get("rows"):
        return attach_replace_slot(make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, before=head, reason=reason,
            errors=["未检测到任何变更字段"],
        ), p)
    snap = bill_before_snapshot(head)
    act = make_action_draft(
        "finance.update", "finance", "L2", f"修改财务单 {bill_no}",
        {"head_id": head.get("id"), "bill_no": bill_no, "info": after,
         "rows": p.get("rows") or det.get("items") or []},
        target={"target_type": "financial", "id": head.get("id"), "number": bill_no},
        before=snap, diff=diff, reason=reason,
        summary=f"修改未审核财务单 {bill_no}（{len(diff)} 项变更）",
    )
    act["ops"] = {"header_ops": _normalize_header_ops(changes), "item_ops": [],
                  "base_head": dict(head), "base_items": base_items}
    return attach_replace_slot(act, p)


def execute_finance_action(action, erp):
    kind = action.get("kind")
    p = action.get("payload") or {}
    if kind == "finance.create":
        ftype = p["ftype"]
        _, _, party_type, _ = FINANCIAL_TYPES[ftype]
        organ_id = p.get("organ_id")
        if party_type and not organ_id and p.get("party"):
            prow, _ = erp.ensure_party(p["party"], party_type)
            organ_id = prow.get("id")
        rows = list(p.get("rows") or [])
        if ftype in ("item_in", "item_out"):
            for idx, r in enumerate(rows, 1):
                if not r.get("inOutItemId"):
                    return {"ok": False, "message": f"第{idx}行收入/支出明细缺少收支项目（inOutItemId），已拒绝静默填充默认值"}
        return erp.create_financial(
            ftype, organ_id, rows,
            account_id=p.get("account_id"),
            hands_person_id=p.get("hands_person_id"),
            discount_money=_num(p.get("discount_money")),
            remark=p.get("remark") or "",
            bill_time=p.get("bill_time"),
            status=p.get("status") if p.get("status") not in (None, "") else "0",
        )
    if kind == "finance.update":
        return erp.update_financial(p["head_id"], p["info"], p["rows"])
    return {"ok": False, "message": f"不支持的 finance 操作：{kind}"}
