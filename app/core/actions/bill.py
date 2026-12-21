#!/usr/bin/env python3
"""出入库全 14 类单据的 ActionDraft 解析与执行器（含订单关联/调拨/组装拆卸/改单）。"""
import time

from .. import draft as draftmod
from ..erp import BILL_TYPES_EXTENDED, get_client
from .base import (
    _normalize_oper_time,
    attach_replace_slot,
    bill_before_snapshot,
    compute_diff,
    make_action_draft,
)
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


def _fmt_num(v):
    n = round(_num(v), 4)
    return str(int(n)) if n == int(n) else f"{n:g}"


_PURCHASE_BIZ = ("purchase_in", "purchase_order", "purchase_apply", "purchase_return")
_SALE_RETAIL_BIZ = ("sale_out", "sale_order", "sale_return", "retail_out", "retail_back")
_OUTBOUND_STOCK_CHECK_BIZ = ("sale_out", "retail_out", "allocation_out", "other_out")


def _norm_unit(u, erp=None):
    if erp is not None and hasattr(erp, "_norm"):
        try:
            return erp._norm(u)
        except Exception:
            pass
    return str(u or "").strip().lower()


def _unit_group_of(mrow, erp):
    """获取商品的单位组（优先 erp.unit_group_by_id，其次 mrow 内联字段）。"""
    if not mrow:
        return None
    if erp is not None and hasattr(erp, "unit_group_by_id"):
        try:
            grp = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id"))
            if grp:
                return grp
        except Exception:
            pass
    basic = str(mrow.get("basicUnit") or mrow.get("unit") or "").strip()
    other = str(mrow.get("otherUnit") or mrow.get("other_unit") or mrow.get("sub_unit") or "").strip()
    ratio = _num(mrow.get("ratio"))
    if basic and other and ratio > 1:
        return {"basicUnit": basic, "otherUnit": other, "ratio": ratio}
    return None


def _group_ratio(grp, unit_name, erp=None):
    """返回 unit_name 在单位组中相对 basicUnit 的换算系数；不属于单位组则返回 None。"""
    if not grp or not unit_name:
        return None
    n = _norm_unit(unit_name, erp)
    basic = grp.get("basicUnit")
    if basic and _norm_unit(basic, erp) == n:
        return 1.0
    for key, rkey in (("otherUnit", "ratio"), ("otherUnitTwo", "ratioTwo"), ("otherUnitThree", "ratioThree")):
        u = grp.get(key)
        if u and _norm_unit(u, erp) == n:
            r = _num(grp.get(rkey))
            return r if r > 0 else None
    return None


def _first_pos(row, keys):
    if not isinstance(row, dict):
        return 0.0
    for k in keys:
        val = _num(row.get(k))
        if val > 0:
            return val
    return 0.0


def _pick_multi_unit_pair(grp):
    """返回单位组的 (basic_unit, other_unit, ratio)（仅当 ratio > 1 时）。"""
    if not grp:
        return None
    basic = str(grp.get("basicUnit") or "").strip()
    for key, rkey in (("otherUnit", "ratio"), ("otherUnitTwo", "ratioTwo"), ("otherUnitThree", "ratioThree")):
        other = str(grp.get(key) or "").strip()
        ratio = _num(grp.get(rkey))
        if basic and other and ratio > 1:
            return (basic, other, ratio)
    return None


def _resolve_unit_price(val, src_unit, req_unit, sale_ref, is_purchase, mrow, grp, erp):
    """校验/换算单价与目标单位是否一致；返回 _lookup_ref_price_detail 结构。"""
    name = str((mrow or {}).get("name") or "").strip()
    norm_src = _norm_unit(src_unit, erp)
    norm_req = _norm_unit(req_unit, erp)
    pair = _pick_multi_unit_pair(grp)

    # 防呆：多单位商品的 basicUnit 采购参考价若显著高于同单位售价且按箱折算后合理，
    # 极可能是将「箱」价错录在「瓶」行（例如 24元/箱 错录为 24元/瓶、售价 3元/瓶）。
    if is_purchase and pair and sale_ref > 0:
        basic, other, ratio = pair
        if (not norm_src or norm_src == _norm_unit(basic, erp)) and val >= sale_ref * 2 and (val / ratio) <= sale_ref:
            per_basic = round(val / ratio, 4)
            if not norm_req or norm_req == _norm_unit(basic, erp):
                warn = (
                    f"「{name}」主数据「{basic}」采购参考价 {_fmt_num(val)} 元高于售价 {_fmt_num(sale_ref)} 元，"
                    f"疑似按「{other}」（1{other}={_fmt_num(ratio)}{basic}，折合 {_fmt_num(per_basic)} 元/{basic}）录入；"
                    "未自动带入，请在草稿卡确认填写"
                )
            elif norm_req == _norm_unit(other, erp):
                warn = (
                    f"「{name}」主数据「{basic}」采购参考价 {_fmt_num(val)} 元高于售价 {_fmt_num(sale_ref)} 元，"
                    f"疑似即为「{other}」价（未按 {_fmt_num(round(val * ratio, 4))} 元/{other} 换算）；"
                    "请核对后在草稿卡填写"
                )
            else:
                warn = (
                    f"「{name}」主数据「{basic}」采购参考价 {_fmt_num(val)} 元疑似多单位错录，"
                    "未自动带入，请在草稿卡确认填写"
                )
            return {"price": 0.0, "warning": warn, "source_unit": src_unit, "converted": False, "suspicious": True}

    # 单位完全一致（或任一未标注）
    if not norm_req or not norm_src or norm_src == norm_req:
        return {"price": val, "warning": "", "source_unit": src_unit or req_unit, "converted": False, "suspicious": False}

    # 单位不一致：仅在单位组存在明确换算比例时折算，否则拒用并警告
    r_src = _group_ratio(grp, src_unit, erp)
    r_req = _group_ratio(grp, req_unit, erp)
    if r_src is not None and r_req is not None and r_src > 0 and r_req > 0:
        converted = round(val * r_req / r_src, 4)
        if r_src > r_req:
            rel = f"1{src_unit}={_fmt_num(r_src / r_req)}{req_unit}"
        else:
            rel = f"1{req_unit}={_fmt_num(r_req / r_src)}{src_unit}"
        warn = (
            f"「{name}」主数据仅有「{src_unit}」参考价 {_fmt_num(val)} 元，"
            f"已按单位换算（{rel}）折算为 {_fmt_num(converted)} 元/{req_unit} 带入，确认前可修改"
        )
        return {"price": converted, "warning": warn, "source_unit": src_unit, "converted": True, "suspicious": False}

    warn = (
        f"「{name}」主数据参考价 {_fmt_num(val)} 元对应单位「{src_unit}」，"
        f"与当前单位「{req_unit}」不一致且无换算关系；未自动带入，请在草稿卡填写"
    )
    return {"price": 0.0, "warning": warn, "source_unit": src_unit, "converted": False, "suspicious": True}


def _lookup_ref_price_detail(biz, mrow, unit, erp):
    """查找并校验主数据参考单价，返回 {price, warning, source_unit, converted, suspicious}。

    优先级：erp.material_price -> materialsExtend 精确单位匹配 -> materialsExtend 可换算单位
    -> mrow 主表字段（严格校验单位一致或可换算，绝不静默套用错单位单价）。
    """
    empty = {"price": 0.0, "warning": "", "source_unit": "", "converted": False, "suspicious": False}
    if not mrow:
        return empty
    is_purchase = biz in _PURCHASE_BIZ
    is_retail = biz in ("retail_out", "retail_back")
    sale_keys = ("wholesaleDecimal", "wholesale_decimal", "commodityDecimal", "commodity_decimal")
    if is_purchase:
        keys = ("purchaseDecimal", "purchase_decimal")
    elif is_retail:
        keys = ("commodityDecimal", "commodity_decimal", "wholesaleDecimal", "wholesale_decimal")
    else:
        keys = sale_keys

    req_unit = str(unit or mrow.get("unit") or "").strip()
    norm_req = _norm_unit(req_unit, erp)
    grp = _unit_group_of(mrow, erp)
    mrow_sale_ref = _first_pos(mrow, sale_keys)
    mid = mrow.get("id")

    # 1. 可选 erp.material_price hook（便于扩展或单测注入）
    if mid is not None and erp is not None and hasattr(erp, "material_price"):
        try:
            val = _num(erp.material_price(mid, biz=biz, unit=req_unit))
            if val > 0:
                return {"price": val, "warning": "", "source_unit": req_unit, "converted": False, "suspicious": False}
        except Exception:
            pass

    # 2. 优先检查 materialsExtend 的精确 commodityUnit 匹配，再考虑可换算单位
    ext_rows = []
    if mid is not None and erp is not None and hasattr(erp, "_req"):
        try:
            j = erp._req(f"/materialsExtend/getDetailList?materialId={mid}")
            ext_rows = ((j.get("data") or {}).get("rows") or []) if isinstance(j, dict) else []
        except Exception:
            ext_rows = []

    if ext_rows:
        exact_rows = [
            r for r in ext_rows
            if norm_req and _norm_unit(r.get("commodityUnit"), erp) == norm_req
        ]
        for r in exact_rows:
            val = _first_pos(r, keys)
            if val > 0:
                s_ref = _first_pos(r, sale_keys) or mrow_sale_ref
                return _resolve_unit_price(val, str(r.get("commodityUnit") or "").strip(), req_unit, s_ref, is_purchase, mrow, grp, erp)

        # 无精确匹配行时，优先找可换算单位的参考价，最后才报告不匹配
        mismatch_res = None
        ordered_other = sorted(ext_rows, key=lambda r: 0 if str(r.get("defaultFlag") or "") == "1" else 1)
        for r in ordered_other:
            val = _first_pos(r, keys)
            if val <= 0:
                continue
            r_unit = str(r.get("commodityUnit") or "").strip()
            s_ref = _first_pos(r, sale_keys) or mrow_sale_ref
            res = _resolve_unit_price(val, r_unit, req_unit, s_ref, is_purchase, mrow, grp, erp)
            if res["price"] > 0:
                return res
            if mismatch_res is None:
                mismatch_res = res
        if mismatch_res is not None:
            return mismatch_res

    # 3. 回退到 mrow 主表字段，同样严格校验单位匹配/换算与异常错录
    mrow_val = _first_pos(mrow, keys)
    if mrow_val > 0:
        src_unit = str(mrow.get("commodityUnit") or mrow.get("unit") or "").strip()
        return _resolve_unit_price(mrow_val, src_unit, req_unit, mrow_sale_ref, is_purchase, mrow, grp, erp)

    return empty


def _lookup_ref_price(biz, mrow, unit, erp):
    """从主数据档案（及可选 erp helper / materialsExtend）查找校验后的参考单价。"""
    return _lookup_ref_price_detail(biz, mrow, unit, erp)["price"]


def _lookup_available_stock(mrow, drow, erp):
    """安全查询可用库存（指定仓库优先，否则回退商品总库存）。"""
    if not mrow or erp is None:
        return None
    mid = mrow.get("id")
    did = drow.get("id") if drow else None
    try:
        if mid is not None and did is not None and hasattr(erp, "stock"):
            st = erp.stock(mid, did)
            if st is not None:
                return _num(st)
        if mid is not None and hasattr(erp, "stock_by_depot"):
            smap = erp.stock_by_depot(mid)
            if isinstance(smap, dict):
                if did is not None and str(did) in smap:
                    return _num(smap[str(did)])
                if smap:
                    return sum(_num(v) for v in smap.values())
        if mid is not None and hasattr(erp, "stock_of"):
            st = erp.stock_of(mid, did) if did is not None else erp.stock_of(mid)
            if st is not None:
                return _num(st)
        if mid is not None and hasattr(erp, "material_stock"):
            st = erp.material_stock(mid, did) if did is not None else erp.material_stock(mid)
            if st is not None:
                return _num(st)
        if mid is not None and hasattr(erp, "stock"):
            st = erp.stock(mid)
            if st is not None:
                return _num(st)
    except Exception:
        pass
    if mrow.get("stock") is not None:
        return _num(mrow.get("stock"))
    return None


def _parse_tax_rate(raw):
    """解析税率百分比（0~100）。返回 (rate_or_None, error_msg)。"""
    if raw is None or raw == "":
        return None, ""
    if isinstance(raw, bool):
        return None, f"非法税率：{raw!r}"
    s = str(raw).strip()
    if not s:
        return None, ""
    if s.endswith("%"):
        s = s[:-1].strip()
    try:
        rate = float(s)
    except (TypeError, ValueError):
        return None, f"非法税率：{raw!r}"
    if rate < 0 or rate > 100:
        return None, f"税率必须在 0~100 之间（当前 {rate:g}）"
    return rate, ""


def resolve_bill_create(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    biz = str(p.get("biz") or "purchase_in").strip()
    if biz not in BILL_TYPES_EXTENDED:
        return attach_replace_slot(make_action_draft(
            "bill.create", "purchase", "L1", "未知单据类型", p,
            errors=[f"未知单据类型：{biz}"],
        ), p)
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
        elif biz not in ("retail_out", "retail_back", "other_in", "other_out"):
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
        else:
            to_drow, _ = erp.find_depot(to_depot_name)
            if drow and to_drow and str(drow.get("id")) == str(to_drow.get("id")):
                errors.append("调拨单调出仓与调入仓不能相同")
            elif not drow and not to_drow and to_depot_name == depot_name:
                errors.append("调拨单调出仓与调入仓不能相同")
            elif not to_drow:
                warnings.append(f"将新建调入仓库：{to_depot_name}")

    raw_items = list(p.get("items") or [])
    if not raw_items:
        errors.append("至少需要一项商品明细")
    raw_bill_tax = p.get("tax_rate") if p.get("tax_rate") not in (None, "") else p.get("taxRate")
    bill_tax_rate, bill_tax_err = _parse_tax_rate(raw_bill_tax)
    if bill_tax_err:
        errors.append(f"表头{bill_tax_err}")
        bill_tax_rate = 0.0
    tax_inclusive = None
    resolved_items = []
    untaxed_total = 0.0
    tax_total = 0.0
    total = 0.0
    mtypes = set()
    for idx, raw_it in enumerate(raw_items, 1):
        if not isinstance(raw_it, dict):
            errors.append(f"第{idx}行明细必须是对象")
            continue
        it = raw_it
        name = str(
            it.get("name") or it.get("material") or it.get("material_name")
            or it.get("product") or it.get("product_name")
            or it.get("goods") or it.get("goods_name") or ""
        ).strip()
        raw_actual = None
        for qk in ("actual_qty", "actualQty", "qty", "quantity", "count", "num", "oper_number"):
            if it.get(qk) is not None and it.get(qk) != "":
                raw_actual = it.get(qk)
                break
        qty = _num(raw_actual, default=-1.0 if biz == "stocktake" else 0.0)
        raw_price = None
        for pk in ("price", "unit_price", "unitPrice"):
            if it.get(pk) is not None and it.get(pk) != "":
                raw_price = it.get(pk)
                break
        price = _num(raw_price)
        raw_unit = str(it.get("unit") or it.get("commodity_unit") or "").strip()
        unit = raw_unit or "个"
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
        mrow, mkind = None, "none"
        locked_mid = it.get("material_id") or it.get("materialId")
        if locked_mid not in (None, "") and hasattr(erp, "material_by_id"):
            try:
                mrow = erp.material_by_id(int(locked_mid))
                mkind = "exact" if mrow else "none"
            except (TypeError, ValueError):
                mrow, mkind = None, "none"
        if mrow is None and name:
            mrow, mkind = erp.find_material(name)
        if not raw_unit and mrow and str(mrow.get("unit") or "").strip():
            unit = str(mrow.get("unit")).strip()
        if mkind == "ambiguous":
            warnings.append(f"商品「{name}」有多个同名规格，请确认")
        elif not mrow and name:
            warnings.append(f"将新建商品：{name}（{unit}）")
        # 商业单据缺单价时自动从主数据参考价带入（严格校验单位一致性与异常错录）
        if biz in (_PURCHASE_BIZ + _SALE_RETAIL_BIZ) and (raw_price is None or price == 0.0) and qty > 0:
            ref_info = _lookup_ref_price_detail(biz, mrow, unit, erp) if mrow else {"price": 0.0, "warning": ""}
            ref_price = ref_info["price"]
            if ref_price > 0:
                price = ref_price
                warnings.append(ref_info["warning"] or f"「{name}」未指定单价，已按主数据参考价 {_fmt_num(price)} 元带入，确认前可修改")
            else:
                price = 0.0
                warnings.append(ref_info["warning"] or f"「{name}」未填单价且主数据无参考价，请在草稿卡补填")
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
        elif (biz in _OUTBOUND_STOCK_CHECK_BIZ or direction == "out") and mrow:
            cur_stock = _lookup_available_stock(mrow, drow, erp)
            row_cmp_qty = qty
            if hasattr(erp, "unit_group_by_id") and hasattr(erp, "unit_allowed"):
                grp = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id"))
                if grp and erp.unit_allowed(grp, unit):
                    row_cmp_qty = round(qty * erp.unit_ratio(grp, unit), 6)
            if cur_stock is not None and row_cmp_qty > cur_stock:
                warnings.append(f"「{name}」当前库存 {_fmt_num(cur_stock)}{unit}，低于本次出库 {_fmt_num(row_cmp_qty)}{unit}")
        amt = round(max(qty, 0.0) * price, 2)
        raw_it_tax = it.get("tax_rate") if it.get("tax_rate") not in (None, "") else it.get("taxRate")
        it_tax_rate, it_tax_err = _parse_tax_rate(raw_it_tax)
        if it_tax_err:
            errors.append(f"第{idx}行{it_tax_err}")
            rate = 0.0
        elif it_tax_rate is not None:
            rate = it_tax_rate
        else:
            rate = bill_tax_rate or 0.0
        tax_money = 0.0
        tax_last = amt
        untaxed_amt = amt
        if rate > 0 and biz not in ("assemble", "disassemble"):
            if tax_inclusive is None:
                tax_inclusive = False
                if erp is not None and hasattr(erp, "price_tax_flag"):
                    try:
                        tax_inclusive = bool(erp.price_tax_flag())
                    except Exception:
                        tax_inclusive = False
            if tax_inclusive:
                real = round(amt / (1 + rate / 100.0), 2)
                tax_money = round(real * rate / 100.0, 2)
                tax_last = amt
                untaxed_amt = round(amt - tax_money, 2)
            else:
                tax_money = round(amt * rate / 100.0, 2)
                tax_last = round(amt + tax_money, 2)
                untaxed_amt = amt
        untaxed_total += untaxed_amt
        tax_total += tax_money
        total += tax_last
        item_obj = {
            "name": name, "qty": qty, "unit": unit, "price": price, "amount": amt,
            "material_id": mrow.get("id") if mrow else None,
            "m_type": m_type,
            "sn_list": str(it.get("sn_list") or ""),
            "batch_number": str(it.get("batch_number") or ""),
        }
        if rate > 0 and biz not in ("assemble", "disassemble"):
            item_obj["taxRate"] = rate
            item_obj["taxMoney"] = tax_money
            item_obj["taxLastMoney"] = tax_last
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
        "oper_time": _normalize_oper_time(p.get("oper_time")),
        "pay_type": p.get("pay_type") or ("现付" if direction == "in" else "现收"),
        "pay_amount": p.get("pay_amount"),
        "deposit": _num(p.get("deposit")),
        "account": acc_name,
        "account_id": acc_id,
        "link_number": str(p.get("link_number") or ""),
        "link_apply": str(p.get("link_apply") or ""),
        "remark": str(p.get("remark") or ""),
        "status": str(p.get("status") if p.get("status") not in (None, "") else "0"),
        "untaxed_total": round(untaxed_total, 2),
        "tax_total": round(tax_total, 2),
        "items": resolved_items,
    }
    # E06：实付/实收金额大于单据合计会让应收/应付出现异常负数，必须强警告（人工确认前可见）
    try:
        _pay = normalized.get("pay_amount")
        pay_val = float(_pay) if _pay not in (None, "") else None
    except (TypeError, ValueError):
        pay_val = None
    if pay_val is not None and pay_val > round(total, 2) + 0.009:
        warnings.append(
            f"实付/实收金额 {round(pay_val, 2)} 大于单据合计 {round(total, 2)}，"
            "将导致应收/应付账款出现异常负数；请核对金额，或改为部分收付"
        )

    label = BIZ_LABEL_EXTENDED.get(biz, biz)
    if round(tax_total, 2) > 0:
        summary = (
            f"新建{label}" + (f" · {party_name}" if party_name else "")
            + f" · {len(resolved_items)}行 · 含税合计 {round(total, 2)} 元（税额 {round(tax_total, 2)} 元）"
        )
    else:
        summary = f"新建{label}" + (f" · {party_name}" if party_name else "") + f" · {len(resolved_items)}行 · 合计 {round(total, 2)} 元"
    rev_hint = ""
    if biz == "stocktake":
        warnings.append("jshERP 盘点为两段式流程：本单为「盘点录入」草稿（不能直接修改库存），确认后请到 jshERP 页面完成「盘点复盘」生效")
        rev_hint = "盘点录入为两段式第一阶段，不直接扣减库存；提交后请到 jshERP 页面完成「盘点复盘」，未审核单可直接作废删除"
    return attach_replace_slot(make_action_draft(
        "bill.create", domain, "L1", f"起草{label}", normalized,
        target={"biz": biz, "organ_id": organ_id, "depot_id": drow.get("id") if drow else None},
        summary=summary, warnings=warnings, errors=errors, reverse_hint=rev_hint,
    ), p)


# --------------------------------------------------------------------------
# K4 · 结构化 header_ops + item_ops 行级编辑与确定性重算
# --------------------------------------------------------------------------
_ROW_FIELD_ALIASES = {
    "qty": "operNumber", "oper_number": "operNumber", "number": "operNumber",
    "price": "unitPrice", "unit_price": "unitPrice",
    "material_id": "materialId", "m_type": "mType", "bar_code": "barCode",
    "depot_id": "depotId", "another_depot_id": "anotherDepotId",
    "sn_list": "snList", "batch_number": "batchNumber",
}
_ROW_DIFF_FIELDS = ("name", "materialId", "barCode", "unit", "operNumber", "unitPrice",
                    "allPrice", "depotId", "anotherDepotId", "mType", "remark")
_MONEY_HEADER_FIELDS = ("payAmount", "deposit", "payType", "discount", "discountMoney",
                        "discountLastMoney", "totalPrice", "changeAmount")
_NO_DISCOUNT_BIZ = ("other_in", "other_out", "allocation_out", "assemble", "disassemble")


def _biz_from_head(head):
    """由表头 type/subType 反查 biz（重算符号规则依赖）。"""
    t = str((head or {}).get("type") or "")
    st = str((head or {}).get("subType") or (head or {}).get("sub_type") or "")
    for biz, spec in BILL_TYPES_EXTENDED.items():
        if spec[0] == t and spec[1] == st:
            return biz
    return ""


def _row_id(row):
    return str((row or {}).get("id") or "")


def _normalize_header_ops(header_ops):
    """支持 [{field, value}] / [{field, to}] / {field: value} 三种写法。"""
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
        if isinstance(op.get("fields"), dict):          # 已规范化形态（merge 重放）
            for k, v in op["fields"].items():
                fields[_ROW_FIELD_ALIASES.get(str(k), str(k))] = v
        else:
            src = op.get("row") if isinstance(op.get("row"), dict) else op
            for k, v in src.items():
                if k in ("op", "action", "id", "item_id", "index", "row", "fields"):
                    continue
                fields[_ROW_FIELD_ALIASES.get(str(k), str(k))] = v
        out.append({"op": kind, "id": ("" if rid is None else str(rid)),
                    "index": op.get("index"), "fields": fields})
    return out


def _resolve_row(row, erp, errors, warnings, idx):
    """按 resolve_bill_create 同口径重解析 materialId / barCode / unit / depotId 并重算 allPrice。"""
    row = dict(row or {})
    name = str(row.get("name") or "").strip()
    mrow = None
    if erp is not None and name and hasattr(erp, "find_material"):
        try:
            mrow, mkind = erp.find_material(name)
            if mkind == "ambiguous":
                warnings.append(f"第{idx}行商品「{name}」有多个同名规格，请确认")
            elif not mrow:
                errors.append(f"第{idx}行未找到商品「{name}」")
        except Exception as e:
            errors.append(f"第{idx}行商品解析失败：{e}")
    elif row.get("materialId") and erp is not None and hasattr(erp, "material_by_id"):
        try:
            mrow = erp.material_by_id(int(row["materialId"]))
        except Exception:
            mrow = None
    if mrow:
        row["materialId"] = mrow.get("id")
        if not row.get("name"):
            row["name"] = mrow.get("name")
        req_unit = str(row.get("unit") or mrow.get("unit") or "个")
        use_unit = mrow.get("unit") or req_unit
        grp = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id")) if hasattr(erp, "unit_group_by_id") else None
        if grp and hasattr(erp, "unit_allowed") and erp.unit_allowed(grp, req_unit):
            use_unit = req_unit
        row["unit"] = use_unit
        bc = mrow.get("barCode") or ""
        if hasattr(erp, "material_barcode"):
            try:
                bc = erp.material_barcode(mrow["id"], use_unit) or bc
            except Exception:
                pass
        row["barCode"] = bc
    if not row.get("depotId") and row.get("depot") and erp is not None and hasattr(erp, "find_depot"):
        try:
            drow, _ = erp.find_depot(str(row.get("depot")))
            if drow:
                row["depotId"] = drow.get("id")
        except Exception:
            pass
    qty = _num(row.get("operNumber"))
    price = _num(row.get("unitPrice"))
    row["operNumber"] = qty
    row["unitPrice"] = price
    row["allPrice"] = round(qty * price, 2)
    rate = _num(row.get("taxRate"))
    if rate > 0:
        tax_inclusive = False
        if erp is not None and hasattr(erp, "price_tax_flag"):
            try:
                tax_inclusive = bool(erp.price_tax_flag())
            except Exception:
                tax_inclusive = False
        all_price = row["allPrice"]
        if tax_inclusive:
            real = round(all_price / (1 + rate / 100.0), 2)
            row["taxMoney"] = round(real * rate / 100.0, 2)
            row["taxLastMoney"] = all_price
        else:
            row["taxMoney"] = round(all_price * rate / 100.0, 2)
            row["taxLastMoney"] = round(all_price + row["taxMoney"], 2)
        row["taxRate"] = rate
    return row


def _recompute_head(head, rows, biz, warnings=None):
    """按 BILL_TYPES_EXTENDED 方向符号重算 totalPrice / discountLastMoney / changeAmount。"""
    head = dict(head or {})
    spec = BILL_TYPES_EXTENDED.get(biz)
    if not spec:
        return head
    _t, _st, _pt, _dir, neg_total, neg_change, has_acc = spec
    if biz in ("assemble", "disassemble"):
        total = round(sum(_num(r.get("allPrice")) for r in rows), 2)
    else:
        total = round(sum(
            _num(r.get("taxLastMoney")) if r.get("taxLastMoney") is not None else _num(r.get("allPrice"))
            for r in rows), 2)
    old_total = head.get("totalPrice")
    head["totalPrice"] = -abs(total) if neg_total else abs(total)
    head["discountLastMoney"] = 0 if biz in _NO_DISCOUNT_BIZ else abs(total)
    if has_acc:
        pay_type = str(head.get("payType") or "")
        if biz in ("purchase_order", "sale_order"):
            deposit = _num(head.get("deposit"))
            change = round(deposit, 2) if deposit else abs(_num(head.get("changeAmount")))
        elif head.get("payAmount") not in (None, ""):
            change = round(_num(head.get("payAmount")), 2)
        elif pay_type in ("记账", "挂账", "赊账"):
            change = 0.0
        else:
            change = total
    else:
        change = 0.0
    head["changeAmount"] = -abs(change) if neg_change else abs(change)
    if warnings is not None and old_total is not None and _num(old_total) != _num(head["totalPrice"]):
        warnings.append(f"表头 totalPrice 已按明细重算：{old_total} → {head['totalPrice']}")
    return head


def _fulfilled_map(number, biz, erp):
    """订单已下游履约数量 {material_id_or_name: qty}（用于部分履约订单改数量校验）。"""
    down = {"purchase_order": "采购", "sale_order": "销售"}.get(biz, "")
    if not down or erp is None:
        return {}
    if hasattr(erp, "order_fulfilled_map"):
        try:
            return erp.order_fulfilled_map(number, down) or {}
        except Exception:
            return {}
    try:
        from .. import dbread as dbmod
        from .. import ledger as ledgermod
        sql = (
            "SELECT di.material_id, m.name AS material, SUM(IFNULL(di.oper_number,0)) AS done_qty "
            "FROM jsh_depot_head h JOIN jsh_depot_item di ON di.header_id=h.id "
            "AND IFNULL(di.delete_flag,'0')!='1' LEFT JOIN jsh_material m ON m.id=di.material_id "
            f"WHERE IFNULL(h.delete_flag,'0')!='1' AND h.tenant_id={ledgermod.tenant_subquery()} "
            f"AND h.sub_type='{down}' AND h.link_number='{number}' GROUP BY di.material_id, m.name"
        )
        out = {}
        for r in dbmod._run(sql, limit=200)["rows"]:
            key = r.get("material_id") or r.get("material")
            out[str(key)] = _num(r.get("done_qty"))
        return out
    except Exception:
        return {}


def apply_ops_to_state(head, items, header_ops=None, item_ops=None, erp=None):
    """把结构化 header_ops + item_ops 应用到给定状态并确定性重算。

    返回 {"head", "rows", "errors", "warnings", "diff", "header_ops", "item_ops"}。
    """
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
            if not str(new_row.get("name") or "").strip():
                errors.append(f"item_ops 第{n}条新增行缺少商品名称")
            rows.append(_resolve_row(new_row, erp, errors, warnings, len(rows) + 1))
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
            diff.append({"field": f"items[id={rid}].deleted", "before": True, "after": False})
            continue
        before_row = dict(hit)
        hit.update(fields)
        idx = rows.index(hit) + 1
        resolved = _resolve_row(hit, erp, errors, warnings, idx)
        rows[rows.index(hit)] = resolved
        for f in _ROW_DIFF_FIELDS:
            if before_row.get(f) != resolved.get(f):
                diff.append({"field": f"items[{idx - 1}].{f}", "before": before_row.get(f),
                             "after": resolved.get(f)})

    if not rows:
        errors.append("至少需要一项商品明细（不能把明细行全部删空）")
    biz = _biz_from_head(base_head)
    for idx, r in enumerate(rows, 1):
        if biz == "stocktake":
            if _num(r.get("operNumber")) < 0:
                errors.append(f"第{idx}行实盘数量不能为负")
        else:
            if _num(r.get("operNumber")) <= 0:
                errors.append(f"第{idx}行数量必须大于 0")
        if _num(r.get("unitPrice")) < 0:
            errors.append(f"第{idx}行单价不能为负")

    money_touched = bool(i_ops) or any(op["field"] in _MONEY_HEADER_FIELDS for op in h_ops)
    if money_touched and biz:
        after = _recompute_head(after, rows, biz, warnings)

    return {"head": after, "rows": rows, "errors": errors, "warnings": warnings,
            "diff": diff, "header_ops": h_ops, "item_ops": i_ops, "biz": biz}


def resolve_bill_update(payload, erp=None):
    """L2 改单：支持结构化 header_ops + item_ops（绑定 depot_item.id）与确定性重算。

    - 未审核（status='0'）：表头 + 行明细全量重解析与重算，生成表头/行级 diff；
    - 已审核（status='1'）：硬拦截并返回双路径引导（反审核后改 / 红冲重开）；
    - 已完成（status='2'）：禁止直接改单；部分履约（status='3'）：校验新数量 ≥ 已履约数。
    """
    erp = erp or get_client()
    p = dict(payload or {})
    number = str(p.get("number") or "").strip()
    reason = str(p.get("reason") or "修改未审核单据").strip()
    if not number:
        return attach_replace_slot(make_action_draft(
            "bill.update", "workflow", "L2", "修改单据", p, reason=reason,
            errors=["缺少原单据编号 number"],
        ), p)
    res = resolve_bill_target("bill", number, erp=erp)
    detail = res.get("detail") if res.get("status") == "ok" else None
    if not detail or not detail.get("head"):
        return attach_replace_slot(make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, reason=reason,
            errors=[res.get("message") or f"未找到单据 {number}"],
        ), p)
    head = detail["head"]
    base_items = [dict(r) for r in (detail.get("items") or []) if isinstance(r, dict)]
    status = str(head.get("status") or "")
    biz = _biz_from_head(head)

    if status != "0":
        alternatives = [
            {"path": "A", "action": "bill.unaudit",
             "desc": "先起草反审核（L2）→ 确认后再修改 → 再审核"},
            {"path": "B", "action": "reverse",
             "desc": "生成红冲冲销单 + 重开正确新单"},
        ]
        if status == "1":
            msg = f"单据 {number} 已审核（status='1'），不能直接修改；请先反审核（bill.audit，to_status='0'）后再修改，或改用红冲重开"
        elif status == "2":
            msg = f"单据 {number} 已完成（status=2），禁止直接改单，请用红冲冲销后重开"
        elif status == "3":
            msg = f"单据 {number} 部分履约（status=3），不能直接修改，请先反审核或改用红冲"
        else:
            msg = f"单据 {number} 状态为 {status}（非未审核），不能直接修改，请先反审核或改用红冲"
        errors = [msg]
        if status == "3" and p.get("item_ops"):
            # 部分履约订单：即便先反审核，新数量也不得小于已下游履约数量（提前校验）
            st = apply_ops_to_state(head, base_items, p.get("header_ops"), p.get("item_ops"), erp=erp)
            errors.extend(st["errors"])
            done = _fulfilled_map(number, biz, erp)
            for idx, r in enumerate(st["rows"], 1):
                key = str(r.get("materialId") or r.get("name") or "")
                if key in done and _num(r.get("operNumber")) < done[key]:
                    errors.append(f"第{idx}行新数量 {_num(r.get('operNumber'))} 小于已履约数量 {done[key]}")
        act = make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, before=head, reason=reason,
            errors=errors,
        )
        act["alternatives"] = alternatives
        return attach_replace_slot(act, p)

    header_ops = p.get("header_ops")
    item_ops = p.get("item_ops")
    if header_ops or item_ops:
        st = apply_ops_to_state(head, base_items, header_ops, item_ops, erp=erp)
        errors, warnings, diff = list(st["errors"]), list(st["warnings"]), list(st["diff"])
        new_payload = {
            "head_id": head.get("id"),
            "number": number,
            "info": st["head"],
            "rows": st["rows"],
            "header_ops": st["header_ops"],
            "item_ops": st["item_ops"],
        }
        act = make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", new_payload,
            target={"head_id": head.get("id"), "number": number},
            before=bill_before_snapshot(head), diff=diff, reason=reason,
            summary=f"修改未审核单据 {number}（{len(diff)} 项变更）",
            warnings=warnings, errors=errors,
        )
        act["ops"] = {"header_ops": st["header_ops"], "item_ops": st["item_ops"],
                      "base_head": dict(head), "base_items": base_items}
        return attach_replace_slot(act, p)

    # —— 兼容旧路径：changes + 整表 items 透传（行为与 v5 完全一致）——
    changes = dict(p.get("changes") or {})
    after = dict(head, **changes)
    diff = compute_diff(head, after, fields=list(changes.keys()))
    if not diff and not p.get("items"):
        return attach_replace_slot(make_action_draft(
            "bill.update", "workflow", "L2", f"修改单据 {number}", p, before=head, reason=reason,
            errors=["未检测到任何变更字段"],
        ), p)
    new_payload = {
        "head_id": head.get("id"),
        "number": number,
        "info": after,
        "rows": p.get("items") or detail.get("items") or [],
    }
    act = make_action_draft(
        "bill.update", "workflow", "L2", f"修改单据 {number}", new_payload,
        target={"head_id": head.get("id"), "number": number},
        before=bill_before_snapshot(head),
        diff=diff, reason=reason,
        summary=f"修改未审核单据 {number}（{len(diff)} 项变更）",
    )
    act["ops"] = {"header_ops": _normalize_header_ops(changes), "item_ops": [],
                  "base_head": dict(head), "base_items": base_items}
    return attach_replace_slot(act, p)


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
            raw_tr = it.get("taxRate") if it.get("taxRate") not in (None, "") else it.get("tax_rate")
            if raw_tr not in (None, ""):
                _tr = _num(raw_tr)
                if _tr > 0:
                    row["taxRate"] = _tr
                    if it.get("taxMoney") is not None:
                        row["taxMoney"] = _num(it.get("taxMoney"))
                    if it.get("taxLastMoney") is not None:
                        row["taxLastMoney"] = _num(it.get("taxLastMoney"))
            rows.append(row)
        return erp.create_bill_v2(
            biz, organ_id, rows, oper_time=p.get("oper_time"),
            account_id=p.get("account_id"), pay_type=p.get("pay_type") or "现付",
            remark=p.get("remark") or "", status=p.get("status") if p.get("status") not in (None, "") else "0",
            another_depot_id=to_depot_id, pay_amount=p.get("pay_amount"),
            link_number=p.get("link_number") or "", link_apply=p.get("link_apply") or "",
            deposit=_num(p.get("deposit")),
        )
    if kind == "bill.update":
        return erp.update_bill(p["head_id"], p["info"], p["rows"])
    return {"ok": False, "message": f"不支持的 bill 操作：{kind}"}
