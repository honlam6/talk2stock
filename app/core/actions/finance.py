#!/usr/bin/env python3
"""财务 6 类单据 ActionDraft 解析与执行器（收款/付款/收入/支出/转账/收预付款）。"""
import time

from ..erp import FINANCIAL_TYPES, get_client
from .base import bill_before_snapshot, compute_diff, make_action_draft
from .resolver import resolve_bill_target

FIN_LABEL = {
    "money_in": "收款单",
    "money_out": "付款单",
    "item_in": "收入单",
    "item_out": "支出单",
    "giro": "转账单",
    "advance_in": "收预付款",
}


def _num(v, default=0.0):
    try:
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def resolve_finance_create(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    ftype = str(p.get("ftype") or "money_in").strip()
    if ftype not in FINANCIAL_TYPES:
        return make_action_draft("finance.create", "finance", "L1", "未知财务单类型", p,
                                 errors=[f"不支持的财务单类型：{ftype}"])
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
    if not acc_id and acc_name:
        for a in (erp.accounts() or []):
            if str(a.get("name") or "").strip() == acc_name:
                acc_id = a.get("id")
                break
        if not acc_id:
            errors.append(f"未找到结算账户：{acc_name}")
    if not acc_id and ftype != "advance_in":
        acc_id = erp.default_account_id()

    raw_rows = list(p.get("rows") or [])
    if not raw_rows and _num(p.get("amount")) > 0:
        raw_rows = [{
            "eachAmount": _num(p.get("amount")),
            "billNumber": str(p.get("source_number") or p.get("target_bill_no") or ""),
            "inOutItemId": p.get("in_out_item_id"),
            "accountId": p.get("to_account_id"),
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
            to_acc = r.get("accountId") or p.get("to_account_id")
            if not to_acc and r.get("to_account"):
                for a in (erp.accounts() or []):
                    if str(a.get("name") or "").strip() == str(r.get("to_account")).strip():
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
        "bill_time": p.get("bill_time") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "discount_money": abs(round(_num(p.get("discount_money")), 2)),
        "hands_person_id": p.get("hands_person_id"),
        "remark": str(p.get("remark") or ""),
        "status": str(p.get("status") or "1"),
        "rows": clean_rows,
    }
    label = FIN_LABEL.get(ftype, ptype)
    summary = f"新建{label}" + (f" · {party_name}" if party_name else "") + f" · 金额 {round(total_amt, 2)} 元"
    return make_action_draft(
        "finance.create", "finance", "L1", f"起草{label}", normalized,
        target={"ftype": ftype, "organ_id": organ_id},
        summary=summary, warnings=warnings, errors=errors,
    )


def resolve_finance_update(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    bill_no = str(p.get("number") or p.get("bill_no") or "").strip()
    reason = str(p.get("reason") or "修改未审核财务单").strip()
    if not bill_no:
        return make_action_draft(
            "finance.update", "finance", "L2", "修改财务单", p, reason=reason,
            errors=["缺少原财务单编号 number"],
        )
    res = resolve_bill_target("financial", bill_no, erp=erp)
    det = res.get("detail") if res.get("status") == "ok" else None
    if not det or not det.get("head"):
        return make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, reason=reason,
            errors=[res.get("message") or f"未找到财务单 {bill_no}"],
        )
    head = det["head"]
    if str(head.get("status") or "") != "0":
        return make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, before=head, reason=reason,
            errors=[f"财务单 {bill_no} 状态为 {head.get('status')}（非未审核），不能直接修改，请先反审核"],
        )
    changes = dict(p.get("changes") or {})
    changes.pop("tenantId", None)
    after = dict(head, **changes)
    diff = compute_diff(head, after, fields=list(changes.keys()))
    if not diff and not p.get("rows"):
        return make_action_draft(
            "finance.update", "finance", "L2", f"修改财务单 {bill_no}", p, before=head, reason=reason,
            errors=["未检测到任何变更字段"],
        )
    snap = bill_before_snapshot(head)
    return make_action_draft(
        "finance.update", "finance", "L2", f"修改财务单 {bill_no}",
        {"head_id": head.get("id"), "bill_no": bill_no, "info": after,
         "rows": p.get("rows") or det.get("items") or []},
        target={"target_type": "financial", "id": head.get("id"), "number": bill_no},
        before=snap, diff=diff, reason=reason,
        summary=f"修改未审核财务单 {bill_no}（{len(diff)} 项变更）",
    )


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
            for r in rows:
                if not r.get("inOutItemId"):
                    items = erp.in_out_items() or []
                    if items:
                        r["inOutItemId"] = items[0]["id"]
        return erp.create_financial(
            ftype, organ_id, rows,
            account_id=p.get("account_id"),
            hands_person_id=p.get("hands_person_id"),
            discount_money=_num(p.get("discount_money")),
            remark=p.get("remark") or "",
            bill_time=p.get("bill_time"),
            status=p.get("status") or "1",
        )
    if kind == "finance.update":
        return erp.update_financial(p["head_id"], p["info"], p["rows"])
    return {"ok": False, "message": f"不支持的 finance 操作：{kind}"}
