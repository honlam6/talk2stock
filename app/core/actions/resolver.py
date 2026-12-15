#!/usr/bin/env python3
"""实体自动解析：name / number → id（WP-1 / K2）。

权威依据：`docs/omni/spec/tool-and-action-contract.md` §4。

根治 v5 `v3_89`（291s 长尾）：工具过去强迫模型先跑 `sql_query` 查整数 id，
现在 `master.update` / `master.toggle` / `bill.update` / `*.audit` / `*.void` /
`finance.*` / `order.close` 全部支持「只给名称或单号」一步解析：
- 唯一命中 → 自动绑定 id 并回查完整快照（0 额外 SQL 工具调用）；
- 多条命中 → `ambiguous` + `candidates`（绝不静默挑第一个）；
- 0 命中 → `not_found` + 最接近的 3 个候选名（绝不静默匹配错误单据）。
"""
from ..contracts import ClarificationRequest

# entity -> (列表读取器, 名称字段候选)
_LIST_ACCESSORS = {
    "material": ("materials", ("name",)),
    "supplier": ("suppliers", ("supplier", "name")),
    "depot": ("depots", ("name",)),
    "account": ("accounts", ("name",)),
    "person": ("_person_list", ("name",)),
    "in_out_item": ("in_out_items", ("name",)),
    "unit": ("units", ("name", "basicUnit")),
    "category": ("categories", ("name",)),
}

MAX_CANDIDATES = 3


def _norm(s):
    return str(s or "").strip().lower().replace(" ", "")


def _rows_of(entity, erp, party_type=""):
    attr, _ = _LIST_ACCESSORS.get(entity, (None, ()))
    if not attr or erp is None:
        return []
    try:
        if attr == "_person_list":
            return list(erp.list("/person/list", {}) or [])
        if attr == "suppliers":
            try:
                return list(erp.suppliers(party_type) if party_type else erp.suppliers() or [])
            except TypeError:
                return list(erp.suppliers() or [])
        fn = getattr(erp, attr, None)
        if fn is None:
            return []
        return list(fn() or [])
    except Exception:
        return []


def _row_label(entity, row):
    _, name_fields = _LIST_ACCESSORS.get(entity, (None, ("name",)))
    for f in name_fields:
        v = str((row or {}).get(f) or "").strip()
        if v:
            return v
    return str((row or {}).get("id") or "")


def _candidate(entity, row):
    cand = {"id": (row or {}).get("id"), "label": _row_label(entity, row)}
    for k in ("model", "standard", "unit", "type", "serialNo", "phoneNum", "telephone"):
        v = (row or {}).get(k)
        if v not in (None, ""):
            cand[k] = v
    return cand


def _closest(entity, rows, name, n=MAX_CANDIDATES):
    """0 命中时给最接近的候选名（编辑相似度，纯标准库 difflib）。"""
    import difflib
    q = _norm(name)
    scored = []
    for r in rows:
        v = _row_label(entity, r)
        nv = _norm(v)
        if not nv:
            continue
        score = difflib.SequenceMatcher(None, q, nv).ratio()
        if nv.startswith(q) or q.startswith(nv):
            score += 0.15
        scored.append((score, v, r))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [_candidate(entity, r) for _, _, r in scored[:n]]


def _match(entity, rows, name):
    """三级匹配：精确相等 → 归一相等 → 子串包含。返回 (命中列表, 匹配层级)。"""
    q = str(name or "").strip()
    nq = _norm(q)
    if not q:
        return [], "none"
    _, name_fields = _LIST_ACCESSORS.get(entity, (None, ("name",)))

    def names_of(r):
        return [str(r.get(f) or "").strip() for f in name_fields]

    exact = [r for r in rows if q in names_of(r)]
    if exact:
        return exact, "exact"
    norm_hit = [r for r in rows if nq and any(_norm(x) == nq for x in names_of(r))]
    if norm_hit:
        return norm_hit, "normalized"
    sub = [r for r in rows if nq and any(nq in _norm(x) or _norm(x) in nq for x in names_of(r) if x)]
    if sub:
        return sub, "contains"
    return [], "none"


def resolve_master_target(entity, target_id=None, name="", erp=None, party_type=""):
    """主数据 name/id → id 解析。

    返回 dict：{status: ok|ambiguous|not_found|error, id, row, candidates, match, message}
    """
    ent = str(entity or "").strip().lower()
    out = {"status": "error", "id": None, "row": None, "candidates": [], "match": "",
           "message": "", "entity": ent}
    if ent not in _LIST_ACCESSORS:
        out["message"] = f"不支持的主数据实体：{entity}"
        return out

    rid = None
    if target_id not in (None, ""):
        try:
            rid = int(target_id)
        except (TypeError, ValueError):
            out["message"] = f"档案 id 非法：{target_id}"
            return out
        if rid <= 0:
            out["message"] = f"档案 id 非法：{target_id}"
            return out
        row = None
        if erp is not None and hasattr(erp, "master_get"):
            try:
                row = erp.master_get(ent, rid)
            except Exception as e:
                out["message"] = f"查询 {ent} ID={rid} 失败：{e}"
                return out
        if not row:
            out["status"] = "not_found"
            out["message"] = f"未找到 {ent} ID={rid}"
            return out
        out.update({"status": "ok", "id": rid, "row": row, "match": "id"})
        return out

    nm = str(name or "").strip()
    if not nm:
        out["message"] = "必须提供档案 id 或名称（name）"
        return out

    rows = _rows_of(ent, erp, party_type=party_type)
    hits, how = _match(ent, rows, nm)
    if len(hits) == 1:
        rid = hits[0].get("id")
        row = hits[0]
        if erp is not None and hasattr(erp, "master_get"):
            try:
                full = erp.master_get(ent, int(rid))
                if full:
                    row = full
            except Exception:
                pass
        out.update({"status": "ok", "id": int(rid) if rid is not None else None,
                    "row": row, "match": how})
        return out
    if len(hits) > 1:
        out.update({"status": "ambiguous", "match": how,
                    "candidates": [_candidate(ent, r) for r in hits[:10]],
                    "message": f"{ent}「{nm}」命中 {len(hits)} 个同名/近似档案，必须由用户点选"})
        return out
    out.update({"status": "not_found", "match": "none",
                "candidates": _closest(ent, rows, nm),
                "message": f"未找到 {ent}「{nm}」"})
    return out


def master_clarification(entity, res, kind="master.update"):
    """把 ambiguous / not_found 解析结果转成 ClarificationRequest dict。"""
    ent = str(entity or "")
    cands = res.get("candidates") or []
    if res.get("status") == "ambiguous":
        question = (f"{ent}「{res.get('message', '')}」。请选择要操作的具体档案：")
        missing = [{"field": "id", "label": "档案 ID", "reason": "存在多个同名/近似档案，必须点选",
                    "required": True}]
    else:
        question = f"未找到 {ent} 档案（{res.get('message', '')}），请确认名称或改用 id。"
        missing = [{"field": "name", "label": "名称", "reason": "未匹配到任何档案", "required": True}]
    clar = ClarificationRequest(
        kind=kind, domain="master",
        title="主数据定位需要确认",
        question=question,
        missing_fields=missing,
        candidates=[{"field": "id", "options": cands}] if cands else [],
        partial_payload={"entity": ent},
    )
    return clar.to_dict()


def _bill_number_hints(target_type, number, erp):
    """单号未命中时给尾号/模糊候选（只读 SQL，失败即静默降级）。"""
    suffix = str(number or "").strip()
    if not suffix or erp is None:
        return []
    tail = "".join(ch for ch in suffix if ch.isdigit())[-6:]
    if not tail:
        return []
    try:
        from .. import dbread as dbmod
        from .. import ledger as ledgermod
        t = ledgermod.tenant_subquery()
        if target_type == "financial":
            sql = ("SELECT bill_no AS number FROM jsh_account_head "
                   f"WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id={t} "
                   f"AND bill_no LIKE '%{tail}' ORDER BY id DESC LIMIT {MAX_CANDIDATES}")
        else:
            sql = ("SELECT number FROM jsh_depot_head "
                   f"WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id={t} "
                   f"AND number LIKE '%{tail}' ORDER BY id DESC LIMIT {MAX_CANDIDATES}")
        rows = dbmod._run(sql, limit=MAX_CANDIDATES)["rows"]
        return [str(r.get("number") or "") for r in rows if r.get("number")]
    except Exception:
        return []


def resolve_bill_target(target_type, number, erp=None):
    """单据 / 财务单按单号解析。返回 {status, head, detail, candidates, message}。

    绝不静默匹配错误单据：只有精确单号命中才返回 ok。
    """
    tt = "financial" if str(target_type or "bill") == "financial" else "bill"
    num = str(number or "").strip()
    out = {"status": "error", "head": None, "detail": None, "candidates": [], "message": "",
           "target_type": tt, "number": num}
    if not num:
        out["message"] = "缺少单据编号 number"
        return out
    det = None
    try:
        if tt == "financial":
            if erp is not None and hasattr(erp, "financial_detail_by_number"):
                det = erp.financial_detail_by_number(num)
        elif erp is not None and hasattr(erp, "bill_detail_by_number"):
            det = erp.bill_detail_by_number(num)
    except Exception as e:
        out["message"] = f"查询单据 {num} 失败：{e}"
        return out
    head = (det or {}).get("head") if isinstance(det, dict) else None
    if head:
        out.update({"status": "ok", "head": head, "detail": det})
        return out
    hints = _bill_number_hints(tt, num, erp)
    out.update({"status": "not_found", "candidates": hints,
                "message": f"未找到单据 {num}" + (f"（尾号相近：{'、'.join(hints)}）" if hints else "")})
    return out
