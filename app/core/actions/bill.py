#!/usr/bin/env python3
"""出入库全 14 类单据的 ActionDraft 解析与执行器（含订单关联/调拨/组装拆卸/改单）。"""
import time

from .. import draft as draftmod
from ..erp import BILL_TYPES_EXTENDED, get_client
from .base import bill_before_snapshot, compute_diff, make_action_draft
from .resolver import resolve_bill_target

BIZ_LABEL_EXTENDED = dict(draftmod.BIZ_LABEL, **{
    "purchase_apply": "请购单",
    "purchase_order": "采购订单",
    "sale_order": "销售订单",
    "retail_out": "零售出库",
    "retail_back": "零售退货",
    "allocation_out": "调拨出库",
    "assemble": "组装单",
    "disassemble": "拆卸单",
    "stocktake": "盘点录入单",
})


def _num(v, default=0.0):
    try:
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def resolve_bill_create(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    biz = str(p.get("biz") or "purchase_in").strip()
    if biz not in BILL_TYPES_EXTENDED:
        return make_action_draft(
            "bill.create", "purchase", "L1", "未知单据类型", p,
            errors=[f"未知单据类型：{biz}"],
        )
    btype, sub_type, party_type, direction, _, _, has_acc = BILL_TYPES_EXTENDED[biz]
    errors, warnings = [], []
    party_name = str(p.get("party") or "").strip()
    organ_id = None
    if party_type:
        if party_name:
            prow, pkind = erp.find_party(party_name, party_type)
            if prow:
                organ_id = prow.get("id")
            elif pkind == "ambiguous":
                warnings.append(f"{party_type}「{party_name}」存在多个同名档案，请核对")
            else:
                warnings.append(f"将新建{party_type}：{party_name}")
        elif biz not in ("retail_out", "retail_back"):
            errors.append(f"缺少{party_type}名称")

    raw_depot = str(p.get("depot") or "").strip()
    if biz == "stocktake" and not raw_depot:
        errors.append("盘点录入单必须指定仓库（depot）")
    depot_name = raw_depot or erp.default_depot_name(direction)
    drow, _ = erp.find_depot(depot_name) if depot_name else (None, "none")
    to_depot_name = str(p.get("to_depot") or "").strip()
    to_drow = None
    if biz == "allocation_out":
        if not to_depot_name:
            errors.append("调拨单必须指定调入仓库（to_depot）")
        elif to_depot_name == depot_name:
            errors.append("调拨单调出仓与调入仓不能相同")
        else:
            to_drow, _ = erp.find_depot(to_depot_name)
            if not to_drow:
                warnings.append(f"将新建调入仓库：{to_depot_name}")

    raw_items = list(p.get("items") or [])
    if not raw_items:
        errors.append("至少需要一项商品明细")
    resolved_items = []
    total = 0.0
    mtypes = set()
    for idx, it in enumerate(raw_items, 1):
        name = str(it.get("name") or "").strip()
        raw_actual = it.get("actual_qty") if it.get("actual_qty") is not None else it.get("qty")
        qty = _num(raw_actual, default=-1.0 if biz == "stocktake" else 0.0)
        price = _num(it.get("price"))
        unit = str(it.get("unit") or "个").strip()
        m_type = str(it.get("m_type") or "").strip()
        if not name:
            errors.append(f"第{idx}行缺少商品名称")
        if biz == "stocktake":
            if raw_actual is None or qty < 0:
                errors.append(f"第{idx}行必须提供有效的实盘数量（actual_qty ≥ 0）")
        elif qty <= 0:
            errors.append(f"第{idx}行数量必须大于 0")
        if price < 0:
            errors.append(f"第{idx}行单价不能为负")
        if biz in ("assemble", "disassemble"):
            if m_type not in ("组合件", "普通子件"):
                m_type = "组合件" if idx == 1 else "普通子件"
            mtypes.add(m_type)
        mrow, mkind = erp.find_material(name) if name else (None, "none")
        if mkind == "ambiguous":
            warnings.append(f"商品「{name}」有多个同名规格，请确认")
        elif not mrow and name:
            warnings.append(f"将新建商品：{name}（{unit}）")
        book_qty = None
        if biz == "stocktake" and mrow and drow and qty >= 0:
            st = erp.stock(mrow["id"], drow["id"])
            book_qty = round(_num(st), 3) if st is not None else 0.0
            diff_qty = round(qty - book_qty, 3)
            if diff_qty > 0:
                warnings.append(f"「{name}」账面 {book_qty}，实盘 {qty}，盘盈 +{diff_qty}")
            elif diff_qty < 0:
                warnings.append(f"「{name}」账面 {book_qty}，实盘 {qty}，盘亏 {diff_qty}")
            else:
                warnings.append(f"「{name}」账面 {book_qty}，实盘 {qty}，账实相符（差异 0）")
        elif direction == "out" and mrow and drow:
            st = erp.stock(mrow["id"], drow["id"])
            row_cmp_qty = qty
            if hasattr(erp, "unit_group_by_id") and hasattr(erp, "unit_allowed"):
                grp = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id"))
                if grp and erp.unit_allowed(grp, unit):
                    row_cmp_qty = round(qty * erp.unit_ratio(grp, unit), 6)
            if st is not None and _num(st) < row_cmp_qty:
                warnings.append(f"「{name}」当前库存 {st}，本次出 {row_cmp_qty}，将产生负库存")
        amt = round(max(qty, 0.0) * price, 2)
        total += amt
        item_obj = {
            "name": name, "qty": qty, "unit": unit, "price": price, "amount": amt,
            "material_id": mrow.get("id") if mrow else None,
            "m_type": m_type,
            "sn_list": str(it.get("sn_list") or ""),
            "batch_number": str(it.get("batch_number") or ""),
        }
        if biz == "stocktake":
            item_obj["actual_qty"] = qty
            item_obj["book_qty"] = book_qty
            if book_qty is not None:
                item_obj["diff_qty"] = round(qty - book_qty, 3)
        resolved_items.append(item_obj)

    if biz in ("assemble", "disassemble") and not ("组合件" in mtypes and "普通子件" in mtypes):
        errors.append(f"{BIZ_LABEL_EXTENDED[biz]}必须至少包含 1 行组合件和 1 行普通子件")

    domain = "purchase" if biz.startswith("purchase") else (
        "retail" if biz.startswith("retail") else (
            "sales" if biz.startswith("sale") else "inventory"
        )
    )
    acc_id = p.get("account_id")
    acc_name = str(p.get("account") or "").strip()
    if not acc_id and acc_name and hasattr(erp, "accounts"):
        for a in (erp.accounts() or []):
            if str(a.get("name") or "").strip() == acc_name:
                acc_id = a.get("id")
                break
        if not acc_id:
            errors.append(f"未找到结算账户：{acc_name}")

    normalized = {
        "biz": biz, "party": party_name, "depot": depot_name, "to_depot": to_depot_name,
        "oper_time": p.get("oper_time") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "pay_type": p.get("pay_type") or ("现付" if direction == "in" else "现收"),
        "pay_amount": p.get("pay_amount"),
        "deposit": _num(p.get("deposit")),
        "account_id": acc_id,
        "link_number": str(p.get("link_number") or ""),
        "link_apply": str(p.get("link_apply") or ""),
        "remark": str(p.get("remark") or ""),
        "status": str(p.get("status") or ("0" if biz == "stocktake" else "1")),
        "items": resolved_items,
    }
    label = BIZ_LABEL_EXTENDED.get(biz, biz)
    summary = f"新建{label}" + (f" · {party_name}" if party_name else "") + f" · {len(resolved_items)}行 · 合计 {round(total, 2)} 元"
    rev_hint = ""
    if biz == "stocktake":
        warnings.append("jshERP 盘点为两段式流程：本单为「盘点录入」草稿（不直接改库存），确认后请到 jshERP 页面完成「盘点复盘」生效")
        rev_hint = "盘点录入为两段式第一阶段，不直接扣减库存；提交后请到 jshERP 页面完成「盘点复盘」，未审核单可直接作废删除"
    return make_action_draft(
        "bill.create", domain, "L1", f"起草{label}", normalized,
        target={"biz": biz, "organ_id": organ_id, "depot_id": drow.get("id") if drow else None},
        summary=summary, warnings=warnings, errors=errors, reverse_hint=rev_hint,
    )


def resolve_bill_update(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    number = str(p.get("number") or "").strip()
    reason = str(p.get("reason") or "修改未审核单据").strip()
    if not number:
        return make_action_draft(
            "bill.update", "workflow", "L2", "修改单据", p, reason=reason,
            errors=["缺少原单据编号 number"],
        )
    res = resolve_bill_target("bill", number, erp=erp)
    detail = res.get("detail") if res.get("status") == "ok" else None
    if not detail or not detail.get("head"):
        return make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, reason=reason,
            errors=[res.get("message") or f"未找到单据 {number}"],
        )
    head = detail["head"]
    if str(head.get("status") or "") != "0":
        return make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, before=head, reason=reason,
            errors=[f"单据 {number} 状态为 {head.get('status')}（非未审核），不能直接修改，请先反审核或改用红冲"],
        )
    changes = dict(p.get("changes") or {})
    after = dict(head, **changes)
    diff = compute_diff(head, after, fields=list(changes.keys()))
    if not diff and not p.get("items"):
        return make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, before=head, reason=reason,
            errors=["未检测到任何变更字段"],
        )
    new_payload = {
        "head_id": head.get("id"),
        "number": number,
        "info": after,
        "rows": p.get("items") or detail.get("items") or [],
    }
    return make_action_draft(
        "bill.update", "workflow", "L2", f"修改单据 {number}", new_payload,
        target={"head_id": head.get("id"), "number": number},
        before=bill_before_snapshot(head),
        diff=diff, reason=reason,
        summary=f"修改未审核单据 {number}（{len(diff)} 项变更）",
    )


def execute_bill_action(action, erp):
    kind = action.get("kind")
    p = action.get("payload") or {}
    if kind == "bill.create":
        biz = p["biz"]
        _, _, party_type, _, _, _, _ = BILL_TYPES_EXTENDED[biz]
        organ_id = None
        if party_type and p.get("party"):
            prow, _ = erp.ensure_party(p["party"], party_type)
            organ_id = prow.get("id")
        drow, _ = erp.ensure_depot(p["depot"])
        to_depot_id = None
        if biz == "allocation_out" and p.get("to_depot"):
            td, _ = erp.ensure_depot(p["to_depot"])
            to_depot_id = td.get("id")
        rows = []
        for it in (p.get("items") or []):
            mrow = erp.material_by_id(int(it["material_id"])) if it.get("material_id") else None
            if mrow is None:
                mrow, _ = erp.ensure_material(it["name"], it.get("unit") or "个")
            req_unit = it.get("unit") or mrow.get("unit") or "个"
            use_unit = mrow.get("unit") or req_unit
            grp = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id")) if hasattr(erp, "unit_group_by_id") else None
            if grp and hasattr(erp, "unit_allowed") and erp.unit_allowed(grp, req_unit):
                use_unit = req_unit
            bc = mrow.get("barCode") or erp.material_barcode(mrow["id"], use_unit)
            if grp and use_unit and hasattr(erp, "_norm") and erp._norm(use_unit) != erp._norm(mrow.get("unit") or ""):
                try:
                    bc = erp.material_barcode(mrow["id"], use_unit) or bc
                except Exception:
                    pass
            row = {
                "materialId": mrow["id"], "barCode": bc,
                "name": mrow.get("name") or it["name"],
                "operNumber": _num(it.get("qty")),
                "unit": use_unit,
                "unitPrice": _num(it.get("price")),
                "allPrice": round(_num(it.get("qty")) * _num(it.get("price")), 2),
                "depotId": drow["id"],
                "remark": it.get("remark") or "",
            }
            if to_depot_id:
                row["anotherDepotId"] = to_depot_id
            if it.get("m_type"):
                row["mType"] = it["m_type"]
            if it.get("sn_list"):
                row["snList"] = it["sn_list"]
            if it.get("batch_number"):
                row["batchNumber"] = it["batch_number"]
            rows.append(row)
        return erp.create_bill_v2(
            biz, organ_id, rows, oper_time=p.get("oper_time"),
            account_id=p.get("account_id"), pay_type=p.get("pay_type") or "现付",
            remark=p.get("remark") or "", status=p.get("status") or "1",
            another_depot_id=to_depot_id, pay_amount=p.get("pay_amount"),
            link_number=p.get("link_number") or "", link_apply=p.get("link_apply") or "",
            deposit=_num(p.get("deposit")),
        )
    if kind == "bill.update":
        return erp.update_bill(p["head_id"], p["info"], p["rows"])
    return {"ok": False, "message": f"不支持的 bill 操作：{kind}"}
