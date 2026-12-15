#!/usr/bin/env python3
"""统一草稿层：任何入口（AI 解析 / 表单填写）都产出同一种 Draft，
经 resolve() 生成预览（标注哪些主数据将被新建），人工确认后 commit() 写库。

Draft 结构（前后端统一契约）：
{
  "biz": "purchase_in",            # 业务类型
  "party": "美宜佳",                # 往来单位名
  "depot": "原料仓",                # 仓库（可空，按业务取默认）
  "oper_time": "2026-08-01 10:00:00",
  "pay_type": "现付",
  "account_id": 25,
  "remark": "",
  "file_name": "",            # 附件：逗号分隔的相对路径串，如 "bill/a.jpg,bill/b.pdf"
  "items": [{"name":"可乐","qty":3,"unit":"瓶","price":3.5}]
}
"""
import re
import time

from . import gate as gatemod
from .erp import BILL_TYPES, get_client

_OTIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::(\d{2}))?)?$")


def normalize_oper_time(v):
    """规范并校验业务时间，支持 YYYY-MM-DD[ HH:MM[:SS]]；空串返回空，无效返回 None。"""
    s = str(v or "").strip()
    if not s:
        return ""
    m = _OTIME_RE.match(s)
    if not m:
        return None
    day, hm, sec = m.group(1), m.group(2), m.group(3)
    norm = f"{day} {hm or '00:00'}:{sec or '00'}"
    try:
        time.strptime(norm, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return norm

BIZ_LABEL = {
    "purchase_in": "采购入库",
    "sale_out": "销售出库",
    "purchase_return": "采购退货",
    "sale_return": "销售退货",
    "other_in": "其他入库",
    "other_out": "其他出库",
}


def new_draft(biz="purchase_in"):
    return {
        "biz": biz, "party": "", "depot": "", "items": [],
        "oper_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pay_type": "现付", "account_id": None, "remark": "",
    }


def _num(v, default=0.0):
    try:
        if v in (None, ""):
            return default
        return float(v)
    except Exception:
        return default


def validate(draft):
    """返回错误列表（阻断提交）。"""
    errs = []
    biz = draft.get("biz")
    if biz not in BILL_TYPES:
        errs.append(f"未知业务类型：{biz}")
        return errs
    if not (draft.get("party") or "").strip():
        errs.append(f"缺少{'供应商' if BILL_TYPES[biz][2] == '供应商' else '客户'}名称")
    items = draft.get("items") or []
    if not items:
        errs.append("至少需要一项商品明细")
    for i, it in enumerate(items, 1):
        if not (it.get("name") or "").strip():
            errs.append(f"第{i}行缺商品名称")
        if _num(it.get("qty")) <= 0:
            errs.append(f"第{i}行数量必须大于 0")
        if _num(it.get("price")) < 0:
            errs.append(f"第{i}行单价不能为负")
    pa = draft.get("pay_amount")
    if pa not in (None, ""):
        try:
            if float(pa) < 0:
                errs.append("实付/实收金额不能为负")
        except (TypeError, ValueError):
            errs.append("实付/实收金额必须是有效数字")
    ot = (draft.get("oper_time") or "").strip()
    if ot and normalize_oper_time(ot) is None:
        errs.append("单据日期格式无效（需 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS）")
    return errs


def resolve(draft, erp=None):
    """只读匹配，不写任何数据。返回预览结构，标出 will_create 的主数据。"""
    erp = erp or get_client()
    biz = draft.get("biz", "purchase_in")
    if biz not in BILL_TYPES:
        return {"ok": False, "errors": [f"未知业务类型：{biz}"], "draft": draft}

    btype, sub_type, party_type, direction = BILL_TYPES[biz]
    errors = validate(draft)
    warnings = []
    to_create = []

    # 往来单位
    party_name = (draft.get("party") or "").strip()
    prow, pkind = erp.find_party(party_name, party_type) if party_name else (None, "none")
    party_info = {
        "name": party_name, "type": party_type,
        "id": prow.get("id") if prow else None,
        "matched": bool(prow), "match_kind": pkind,
        "matched_name": prow.get("supplier") if prow else None,
        "will_create": bool(party_name) and not prow and pkind == "none",
        # 没匹配上时给 top3 相似候选，确认卡上可点选（点选后重新预览）
        "candidates": erp.party_candidates(party_name, party_type)
                      if (party_name and not prow) else [],
    }
    if party_info["will_create"]:
        to_create.append(f"新建{party_type}：{party_name}")
    if pkind == "ambiguous":
        warnings.append(f"{party_type}「{party_name}」有多个同名档案，请点选对应的再确认")
    if pkind == "fuzzy":
        warnings.append(f"{party_type}「{party_name}」模糊匹配到「{prow.get('supplier')}」，请确认")

    # 仓库
    from . import config as cfgmod
    ui = cfgmod.load()["ui"]
    raw_depot = (draft.get("depot") or "").strip()
    if raw_depot:
        depot_name = raw_depot
    else:
        fn_dep = getattr(erp, "default_depot_name", None)
        depot_name = fn_dep(direction) if callable(fn_dep) else (
            ui["default_depot_in"] if direction == "in" else ui["default_depot_out"])
    drow, dkind = erp.find_depot(depot_name)
    depot_info = {
        "name": depot_name, "id": drow.get("id") if drow else None,
        "matched": bool(drow), "match_kind": dkind,
        "matched_name": drow.get("name") if drow else None,
        "will_create": not drow,
    }
    if depot_info["will_create"]:
        to_create.append(f"新建仓库：{depot_name}")

    # 商品明细
    items = []
    total = 0.0
    tax_inclusive = erp.price_tax_flag()
    for idx, it in enumerate(draft.get("items") or [], 1):
        name = (it.get("name") or "").strip()
        unit = (it.get("unit") or "个").strip()
        qty = _num(it.get("qty"))
        price = _num(it.get("price"))
        tax_rate = _num(it.get("tax_rate"))
        amount = round(qty * price, 2)
        # 含税/未税：line_total 是该行实际应付金额
        if tax_rate > 0 and tax_inclusive:
            tax_amount = round(amount / (1 + tax_rate / 100.0) * tax_rate / 100.0, 2)
            line_total = amount
        elif tax_rate > 0:
            tax_amount = round(amount * tax_rate / 100.0, 2)
            line_total = round(amount + tax_amount, 2)
        else:
            tax_amount = 0.0
            line_total = amount
        total += line_total
        # 商品匹配：点选过候选（material_id）直达档案，其余按名字匹配。
        # 同名多规格档案返回 ambiguous，绝不静默挑第一个——靠候选点选消歧。
        mrow, mkind = None, "none"
        picked_id = it.get("material_id")
        if picked_id:
            try:
                mrow = erp.material_by_id(int(picked_id))
            except (TypeError, ValueError):
                mrow = None
            if mrow:
                mkind = "picked"
                if name and str(mrow.get("name") or "").strip() != name:
                    warnings.append(f"第{idx}行按点选档案「{mrow.get('name')}」入账（与输入名「{name}」略有出入，请确认）")
            else:
                warnings.append(f"第{idx}行点选的商品档案已不存在，已改回按名称匹配")
        if not mrow:
            mrow, mkind = erp.find_material(name) if name else (None, "none")
        will_create = bool(name) and not mrow and mkind == "none"
        if will_create:
            to_create.append(f"新建商品：{name}（{unit}）")
        if mkind == "ambiguous":
            warnings.append(f"商品「{name}」在系统里有多个同名档案（规格不同），请点选对应规格再确认")
        if mkind == "fuzzy":
            warnings.append(f"商品「{name}」模糊匹配到「{mrow.get('name')}」，请确认")
        price_missing = qty > 0 and price == 0
        if price_missing:
            warnings.append(f"第{idx}行「{name}」单价为 0：原话里可能没说价格，将按 0 元入账；若非赠品请先补单价")

        # 单位换算：用户单位属于该商品的单位组时，按 ratio 折算基本数量
        group = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id")) if mrow else None
        unit_ok = bool(group) and erp.unit_allowed(group, unit)
        ratio = float(erp.unit_ratio(group, unit) or 1.0) if unit_ok else 1.0
        base_qty = round(qty * ratio, 6) if unit_ok else None
        if group and not unit_ok and mrow and mrow.get("unit") and erp._norm(unit) != erp._norm(mrow.get("unit")):
            warnings.append(
                f"「{name}」的单位组是「{group.get('name')}」，'{unit}' 不在其中，"
                f"将按基本单位「{mrow.get('unit')}」计 {qty}，请确认")
        # 副单位与基本单位单价错配检测（如数量按「箱」、单价却按「瓶」录入）
        if unit_ok and ratio > 1 and price > 0 and mrow:
            ref_key = "purchaseDecimal" if direction == "in" else "commodityDecimal"
            ref_basic = _num(mrow.get(ref_key) or mrow.get("purchaseDecimal") or mrow.get("commodityDecimal"))
            if ref_basic > 0 and price <= ref_basic * 2.5 and price < ref_basic * ratio * 0.45:
                basic_u = mrow.get("unit") or (group.get("basicUnit") if isinstance(group, dict) else "") or "基本单位"
                warnings.append(
                    f"第{idx}行「{name}」按副单位「{unit}」（1{unit}={ratio:g}{basic_u}）录入，"
                    f"但单价 {price:g} 元接近基本单位参考价（约 {ref_basic:g} 元/{basic_u}），"
                    f"疑似数量按「{unit}」、单价按「{basic_u}」混算，请核对单价")

        row = {
            "name": name, "qty": qty, "unit": unit, "price": price, "amount": amount,
            "tax_rate": tax_rate, "tax_amount": tax_amount, "line_total": line_total,
            "base_qty": base_qty,
            "material_id": mrow.get("id") if mrow else None,
            "matched": bool(mrow), "match_kind": mkind,
            "matched_name": mrow.get("name") if mrow else None,
            "matched_model": (mrow.get("model") or "").strip() if mrow else "",
            "will_create": will_create,
            "price_missing": price_missing,
            "candidates": erp.material_candidates(name) if (name and not mrow) else [],
            "stock": None,
        }
        # 出库业务：查库存给出负库存提醒（按基本数量比较）
        if direction == "out" and mrow and drow:
            st = erp.stock(mrow["id"], drow["id"])
            row["stock"] = st
            cmp_qty = base_qty if base_qty is not None else qty
            if st is not None and _num(st) < cmp_qty:
                warnings.append(f"「{name}」当前库存 {st}，本次出 {cmp_qty}，将产生负库存")
        items.append(row)

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "biz": biz,
        "biz_label": BIZ_LABEL.get(biz, biz),
        "bill_type": btype,
        "sub_type": sub_type,
        "party": party_info,
        "depot": depot_info,
        "items": items,
        "total": round(total, 2),
        "to_create": to_create,
        "oper_time": draft.get("oper_time") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "pay_type": draft.get("pay_type") or ("现付" if direction == "in" else "现收"),
        "remark": draft.get("remark") or "",
        "draft": draft,
    }


def commit(draft, erp=None, auto_create=True):
    """人工确认后执行：先补主数据，再建单。返回结果 + 实际创建了什么。"""
    erp = erp or get_client()
    biz = draft.get("biz", "purchase_in")
    errs = validate(draft)
    if errs:
        return {"ok": False, "message": "；".join(errs), "errors": errs}

    btype, sub_type, party_type, direction = BILL_TYPES[biz]
    created = []

    # 预检：同名多档案（商品或往来单位）且未消歧的先拦下——ensure_* 遇歧义会抛错，
    # 预检能保证此时一行都还没写（半截单/孤儿档案都不留）。
    _pn = (draft.get("party") or "").strip()
    if _pn:
        _prow, _pkind = erp.find_party(_pn, party_type)
        if _pkind == "ambiguous":
            return {"ok": False,
                    "message": f"{party_type}「{_pn}」有多个同名档案，请回预览点选对应的再写入"}
    for it in draft["items"]:
        if it.get("material_id"):
            continue
        _n = (it.get("name") or "").strip()
        if _n:
            _row, _kind = erp.find_material(_n)
            if _kind == "ambiguous":
                return {"ok": False,
                        "message": f"商品「{_n}」有多个同名档案（规格不同），请回预览点选对应规格后再写入"}

    try:
        # 1. 往来单位
        party_name = draft["party"].strip()
        prow, was_new = erp.ensure_party(party_name, party_type)
        if was_new:
            created.append(f"{party_type}「{party_name}」")

        # 2. 仓库
        from . import config as cfgmod
        ui = cfgmod.load()["ui"]
        raw_depot = (draft.get("depot") or "").strip()
        if raw_depot:
            depot_name = raw_depot
        else:
            fn_dep = getattr(erp, "default_depot_name", None)
            depot_name = fn_dep(direction) if callable(fn_dep) else (
                ui["default_depot_in"] if direction == "in" else ui["default_depot_out"])
        drow, was_new = erp.ensure_depot(depot_name)
        if was_new:
            created.append(f"仓库「{depot_name}」")

        # 3. 商品 + 条码
        rows = []
        for it in draft["items"]:
            name = it["name"].strip()
            unit = (it.get("unit") or "个").strip()
            qty = _num(it.get("qty"))
            price = _num(it.get("price"))
            was_new = False
            mrow = None
            picked_id = it.get("material_id")
            if picked_id:
                # 预览里点选过候选：直达该档案（同名多规格不靠名字猜）
                try:
                    mrow = erp.material_by_id(int(picked_id))
                except (TypeError, ValueError):
                    mrow = None
            if mrow is None:
                mrow, was_new = erp.ensure_material(name, unit)
            else:
                bc = mrow.get("barCode") or erp.material_barcode(
                    mrow["id"], mrow.get("unit") or unit)
                mrow = dict(mrow, barCode=bc)
            if was_new:
                created.append(f"商品「{name}」")
            # 单位：用户单位属于该商品单位组时保留原样，后端按 ratio 自动折算 basicNumber；
            # 副单位建单时优先取副单位条码，防止 jshERP 覆写基本单位默认条码的采购成本价
            use_unit = mrow.get("unit") or unit
            group = erp.unit_group_by_id(mrow.get("unitId") or mrow.get("unit_id"))
            if group and erp.unit_allowed(group, unit):
                use_unit = unit
            bar_code = mrow["barCode"]
            if group and use_unit and erp._norm(use_unit) != erp._norm(mrow.get("unit") or ""):
                try:
                    bar_code = erp.material_barcode(mrow["id"], use_unit) or bar_code
                except Exception:
                    pass
            tax_rate = _num(it.get("tax_rate"))
            row = {
                "materialId": mrow["id"],
                "barCode": bar_code,
                "name": mrow.get("name") or name,
                "operNumber": qty,
                "unit": use_unit,
                "unitPrice": price,
                "allPrice": round(qty * price, 2),
                "depotId": drow["id"],
                "remark": it.get("remark") or "",
            }
            if tax_rate > 0:
                row["taxRate"] = tax_rate
            rows.append(row)

        # 4. 建单
        pref_acc = draft.get("account_id") or ui.get("default_account_id")
        fn_acc = getattr(erp, "default_account_id", None)
        acc = fn_acc(pref_acc) if callable(fn_acc) else (pref_acc or 25)
        # 附件：file_name 为逗号分隔的相对路径串（来自前端上传，已由服务端代理 ERP 拿到）
        file_name = (draft.get("file_name") or "").strip()
        # 本次实付：填了则按实付建单，欠款由 ERP 后端自动算
        pay_amount = draft.get("pay_amount")
        if pay_amount in (None, ""):
            pay_amount = None
        else:
            try:
                pay_amount = float(pay_amount)
            except Exception:
                pay_amount = None
        res = erp.create_bill(
            biz, prow["id"], rows,
            oper_time=draft.get("oper_time"),
            account_id=acc,
            pay_type=draft.get("pay_type") or ("现付" if direction == "in" else "现收"),
            remark=draft.get("remark") or "",
            file_name=file_name,
            pay_amount=pay_amount,
        )
        res["created"] = created
        res["biz_label"] = BIZ_LABEL.get(biz, biz)
        if res["ok"]:
            res["message"] = f"{res['biz_label']} {res['number']} 已写入，合计 {res['total']}"
        return res
    except Exception as e:
        return {"ok": False, "message": str(e), "created": created}


# --------------------------------------------------------------------------
# 解析产物 → 确认载荷：AI 解析 / 问一问起草 / 表格导入共用的「逐单签令牌」管线。
# 放进 core 层是因为问一问的 draft_order 工具也要走同一份实现——agent 起草
# 与对话录单必须是同一个确认契约（同一闸门、同一令牌、同一审计形状）。
# --------------------------------------------------------------------------

def confirm_meta(source, raw_text="", model="", extra=None):
    """签发确认令牌时随令牌保存的审计上下文。"""
    meta = {"source": source, "raw_text": raw_text or "", "model": model or ""}
    meta.update(gatemod.prompt_fingerprint())
    meta.update(extra or {})
    return meta


def prepare_bills(drafts, meta, erp, source, raw_text, batch_id=""):
    """llm.parse / parse_images 产出的草稿数组 → bills[]：逐单 resolve + 签发独立令牌。

    每单一个令牌（与单内容哈希绑定）——批量确认时逐单过闸门，篡改哪单拒哪单，
    C1-C4 不变量在批量语义下原样成立。"""
    bills = []
    for i, d in enumerate(drafts):
        norm_ot = normalize_oper_time(d.get("oper_time"))
        if norm_ot == "":
            d["oper_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        elif norm_ot:
            d["oper_time"] = norm_ot
        preview = resolve(d, erp)
        bm = (meta.get("bills") or [{}])[i] or {}
        preview["ai"] = {"confidence": bm.get("confidence", ""),
                         "note": bm.get("note", ""), "problems": bm.get("problems", [])}
        m = confirm_meta(source, raw_text, model=meta.get("model", ""),
                         extra={"draft_resolved": d, "profile": meta.get("profile", ""),
                                "revision": bool(meta.get("revision")),
                                "bill_index": i, "batch_id": batch_id})
        preview["confirm_token"] = gatemod.issue(d, m)
        bills.append({"draft": d, "preview": preview, "confirm_token": preview["confirm_token"]})
    return bills


def meta_public(meta):
    """回给前端的解析 meta（裁掉内嵌 drafts / raw，避免响应膨胀）。"""
    return {k: meta.get(k) for k in ("model", "profile", "confidence", "note",
                                     "problems", "count", "revision")}
