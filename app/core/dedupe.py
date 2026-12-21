#!/usr/bin/env python3
"""业务防重：确认卡出卡前，检查近 N 分钟是否已有相似单据。

为什么 Nonce 不够：确认令牌只防「同一张卡片被点两次」，防不了业务层重复——
两个业务员先后口述同一笔「给张记发 100 箱方便面」，两次都会解析成功、各自
拿到新令牌、各自写进 ERP，最后是两笔应收和两笔出库。

判定口径（保守，宁可漏报也不误伤）：
- 同业务类型（采购入库/销售出库/采购退货/销售退货）才比较；
- 往来单位归一后相同（任一方为空则不判）；
- 商品名归一后至少一条相同，且数量完全一致或相差 ≤10%；
- 窗口默认 30 分钟，取 h.create_time（入库时间，不受用户手填 oper_time 影响）。

输出只做提示：不阻断提交、不改草稿，最终仍由人在确认卡上决定。
数据库不可达时返回 {hit: False, skipped: True}，绝不让防重把录单拖慢或拖挂。
"""
import threading
import time

from . import dbread as dbmod
from .erp import BILL_TYPES, BILL_TYPES_EXTENDED, FINANCIAL_TYPES, _norm_text

WINDOW_MINUTES = 30
_CACHE_TTL = 45          # 同一业务类型+往来单位 45 秒内复用查询结果（出卡瞬间多次 resolve）
_CACHE_MAX = 32
_cache = {}              # key -> (at, rows)
_lock = threading.Lock()

_SQL = """
SELECT h.number AS number, h.create_time AS create_time, h.oper_time AS oper_time,
       h.organ_id AS organ_id,
       i.material_id AS material_id,
       m.name AS material_name,
       IFNULL(m.model, '') AS material_model,
       i.basic_number AS basic_number, i.oper_number AS oper_number
FROM jsh_depot_head h
JOIN jsh_depot_item i ON i.header_id = h.id
LEFT JOIN jsh_material m ON m.id = i.material_id
WHERE h.delete_flag = '0' AND i.delete_flag = '0'
  AND h.tenant_id = %s
  AND h.type = '%s' AND h.sub_type = '%s'
  AND h.organ_id = %d
  AND h.create_time >= DATE_SUB(NOW(), INTERVAL %d MINUTE)
ORDER BY h.create_time DESC
"""


def _q(sql):
    res = dbmod._run(sql, limit=500)
    return res["rows"]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _qty_close(a, b):
    """数量一致或相差 ≤10%（同一笔业务被拆行/改包装时留的余量）。"""
    if a == b:
        return True
    base = max(abs(a), abs(b))
    return base > 0 and abs(a - b) / base <= 0.10


def _recent_rows(btype, sub_type, window, organ_id):
    key = (btype, sub_type, window, organ_id)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _CACHE_TTL:
            return hit[1]
    from . import ledger as ledgermod
    rows = _q(_SQL % (ledgermod.tenant_subquery(),
                      btype.replace("'", "''"), sub_type.replace("'", "''"),
                      int(organ_id), int(window)))
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (now, rows)
    return rows


def check(draft, organ_id=None, window_minutes=WINDOW_MINUTES):
    """返回 {hit, window_minutes, matches, skipped}。永远不抛异常。

    organ_id：预览 resolve 出来的往来单位 id（必填）。按 id 精确匹配，
    不按名字——jshERP 的客户/供应商分散在 jsh_user / jsh_supplier，join 表名
    在不同版本不一致，按名字反而容易漏判或误判。
    """
    try:
        biz = (draft or {}).get("biz") or ""
        if biz not in ("purchase_in", "sale_out", "purchase_return", "sale_return"):
            return {"hit": False, "skipped": True, "reason": "该业务类型不做防重"}
        try:
            organ = int(organ_id)
        except (TypeError, ValueError):
            return {"hit": False, "skipped": True, "reason": "缺少往来单位ID（新单位不判重）"}
        party = str(draft.get("party") or "").strip()
        items = [(n, round(_num(it.get("qty")), 4)) for it in (draft.get("items") or [])
                 for n in [_norm_text(it.get("name") or "")] if n]
        if not items:
            return {"hit": False, "skipped": True, "reason": "草稿缺少商品"}

        btype, sub_type, _, _ = BILL_TYPES[biz]
        rows = _recent_rows(btype, sub_type, window_minutes, organ)

        groups = {}
        for r in rows:
            groups.setdefault(str(r.get("number") or ""), {
                "number": r.get("number") or "",
                "time": str(r.get("create_time") or r.get("oper_time") or "")[:19],
                "party": party,
                "items": [],
            })["items"].append({
                "name": r.get("material_name") or "",
                "qty": round(_num(r.get("basic_number") or r.get("oper_number")), 4),
            })

        matches = []
        for g in groups.values():
            hits = []
            for ri in g["items"]:
                rn, rq = ri["name"], ri["qty"]
                norm = _norm_text(rn)
                for dn, dq in items:
                    if norm and norm == dn and _qty_close(rq, dq):
                        hits.append({"name": rn, "qty": rq})
                        break
            if hits:
                g["hits"] = hits
                matches.append(g)
        return {"hit": bool(matches), "window_minutes": int(window_minutes),
                "matches": matches[:3], "skipped": False}
    except Exception:
        return {"hit": False, "skipped": True, "reason": "防重查询不可用"}


def invalidate():
    """写入成功后清缓存，避免刚提交的单据在下一轮出卡时被当成历史重复。"""
    with _lock:
        _cache.clear()


# ==========================================================================
# K5 · v2 全量业务防重（全 15 类 bill.create + 全 6 类 finance.create + master.create）
# ==========================================================================
# 说明：旧 `check()` 仅覆盖 v4 4 类出入库单且被 /api/parse、/api/commit 旧路由使用，
# 为满足 R6 向后兼容**保持原样**；v6 全量防重走 `check_action()` / `attach()`。

_FIN_SQL = """
SELECT ah.bill_no AS number, ah.bill_time AS bill_time, ah.organ_id AS organ_id,
       ah.account_id AS account_id, ah.total_price AS total_price,
       ah.change_amount AS change_amount, ai.each_amount AS each_amount
FROM jsh_account_head ah
LEFT JOIN jsh_account_item ai ON ai.header_id = ah.id AND IFNULL(ai.delete_flag,'0')!='1'
WHERE IFNULL(ah.delete_flag,'0')!='1'
  AND ah.tenant_id = %s
  AND ah.type = '%s'
  AND %s
  AND ah.bill_time >= DATE_SUB(NOW(), INTERVAL %d MINUTE)
ORDER BY ah.bill_time DESC
"""

_BILL_SQL_NO_ORGAN = """
SELECT h.number AS number, h.create_time AS create_time, h.oper_time AS oper_time,
       h.organ_id AS organ_id,
       i.material_id AS material_id,
       m.name AS material_name,
       IFNULL(m.model, '') AS material_model,
       i.basic_number AS basic_number, i.oper_number AS oper_number
FROM jsh_depot_head h
JOIN jsh_depot_item i ON i.header_id = h.id
LEFT JOIN jsh_material m ON m.id = i.material_id
WHERE h.delete_flag = '0' AND i.delete_flag = '0'
  AND h.tenant_id = %s
  AND h.type = '%s' AND h.sub_type = '%s'
  AND h.organ_id IS NULL
  AND h.create_time >= DATE_SUB(NOW(), INTERVAL %d MINUTE)
ORDER BY h.create_time DESC
"""

# entity -> (表, 名称列)
_MASTER_TABLES = {
    "supplier": ("jsh_supplier", "supplier"),
    "depot": ("jsh_depot", "name"),
    "account": ("jsh_account", "name"),
    "person": ("jsh_person", "name"),
    "in_out_item": ("jsh_in_out_item", "name"),
    "unit": ("jsh_unit", "name"),
    "category": ("jsh_material_category", "name"),
    "material": ("jsh_material", "name"),
}

_MASTER_SQL = """
SELECT id, {col} AS name, enabled FROM {table}
WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id = {tenant} AND {col} = '{name}'
LIMIT 5
"""

_BARCODE_SQL = """
SELECT me.material_id AS id, m.name AS name
FROM jsh_material_extend me JOIN jsh_material m ON m.id = me.material_id
WHERE IFNULL(me.delete_Flag,'0')!='1' AND me.tenant_id = {tenant} AND me.bar_code = '{bc}'
LIMIT 5
"""


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace("'", "''")


def _amount_close(a, b, tol=0.01):
    """金额差异 ≤1% 视为同一笔（防重复收款/付款）。"""
    a, b = abs(_num(a)), abs(_num(b))
    if a == b:
        return True
    base = max(a, b)
    return base > 0 and abs(a - b) / base <= tol


def _recent_bill_rows_v2(btype, sub_type, window, organ_id):
    key = ("v2", btype, sub_type, window, organ_id)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _CACHE_TTL:
            return hit[1]
    from . import ledger as ledgermod
    if organ_id in (None, ""):
        sql = _BILL_SQL_NO_ORGAN % (ledgermod.tenant_subquery(),
                                    btype.replace("'", "''"), sub_type.replace("'", "''"),
                                    int(window))
    else:
        sql = _SQL % (ledgermod.tenant_subquery(),
                      btype.replace("'", "''"), sub_type.replace("'", "''"),
                      int(organ_id), int(window))
    rows = _q(sql)
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (now, rows)
    return rows


def _recent_fin_rows(ftype, window, organ_id, account_id):
    key = ("v2fin", ftype, window, organ_id, account_id)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < _CACHE_TTL:
            return hit[1]
    from . import ledger as ledgermod
    jtype = FINANCIAL_TYPES[ftype][0]
    if ftype == "giro":
        clause = "ah.account_id = %d" % int(account_id or 0)
    elif organ_id in (None, ""):
        clause = "ah.organ_id IS NULL"
    else:
        clause = "ah.organ_id = %d" % int(organ_id)
    sql = _FIN_SQL % (ledgermod.tenant_subquery(), jtype.replace("'", "''"), clause, int(window))
    rows = _q(sql)
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (now, rows)
    return rows


def _to_id(v):
    if isinstance(v, bool) or v in (None, ""):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, float):
        return int(v) if v.is_integer() and v > 0 else None
    s = str(v).strip()
    if s.isdigit():
        iv = int(s)
        return iv if iv > 0 else None
    return None


def _row_qty_match(dq, ri):
    oper_q = ri.get("oper_qty")
    basic_q = ri.get("basic_qty")
    if oper_q is not None and _qty_close(dq, oper_q):
        return True
    if basic_q is not None and _qty_close(dq, basic_q):
        return True
    return False


def _check_bill_create(action, window):
    p = (action or {}).get("payload") or {}
    t = (action or {}).get("target") or {}
    biz = str(p.get("biz") or "")
    if biz not in BILL_TYPES_EXTENDED:
        return {"hit": False, "skipped": True, "reason": "未知单据类型"}
    items = []
    for it in (p.get("items") or []):
        if not isinstance(it, dict):
            continue
        dmid = _to_id(it.get("material_id") or it.get("materialId"))
        dn = _norm_text(it.get("name") or "")
        if dmid is None and not dn:
            continue
        items.append((dmid, dn, round(_num(it.get("qty")), 4)))
    if not items:
        return {"hit": False, "skipped": True, "reason": "草稿缺少商品"}
    spec = BILL_TYPES_EXTENDED[biz]
    rows = _recent_bill_rows_v2(spec[0], spec[1], window, t.get("organ_id"))
    groups = {}
    for r in rows:
        raw_basic = r.get("basic_number")
        raw_oper = r.get("oper_number")
        groups.setdefault(str(r.get("number") or ""), {
            "number": r.get("number") or "",
            "time": str(r.get("create_time") or r.get("oper_time") or "")[:19],
            "party": str(p.get("party") or ""),
            "items": [],
        })["items"].append({
            "material_id": _to_id(r.get("material_id")),
            "name": r.get("material_name") or "",
            "model": r.get("material_model") or "",
            "qty": round(_num(raw_basic or raw_oper), 4),
            "basic_qty": round(_num(raw_basic), 4) if raw_basic not in (None, "") else None,
            "oper_qty": round(_num(raw_oper), 4) if raw_oper not in (None, "") else None,
        })
    matches = []
    for g in groups.values():
        hits = []
        for ri in g["items"]:
            db_mid = ri["material_id"]
            rn_norm = _norm_text(ri["name"])
            rmodel = str(ri.get("model") or "")
            rn_full = _norm_text(f"{ri['name']} {rmodel}") if rmodel else rn_norm
            for dmid, dn_norm, dq in items:
                if not _row_qty_match(dq, ri):
                    continue
                id_match = (dmid is not None and db_mid is not None and dmid == db_mid)
                name_match = False
                if not id_match and dn_norm:
                    if rn_norm and dn_norm == rn_norm:
                        name_match = True
                    elif rn_full and dn_norm == rn_full:
                        name_match = True
                    elif rn_norm and dn_norm.startswith(rn_norm):
                        name_match = True
                if id_match or name_match:
                    hits.append({"name": ri["name"], "qty": ri["qty"]})
                    break
        if hits:
            g["hits"] = hits
            matches.append(g)
    return {"hit": bool(matches), "matches": matches[:3], "skipped": False,
            "scope": "bill.create", "biz": biz, "window_minutes": int(window)}


def _check_finance_create(action, window):
    p = (action or {}).get("payload") or {}
    t = (action or {}).get("target") or {}
    ftype = str(p.get("ftype") or "")
    if ftype not in FINANCIAL_TYPES:
        return {"hit": False, "skipped": True, "reason": "未知财务单类型"}
    rows = [r for r in (p.get("rows") or []) if isinstance(r, dict)]
    total = round(sum(abs(_num(r.get("eachAmount"))) for r in rows), 2)
    if total <= 0:
        return {"hit": False, "skipped": True, "reason": "草稿缺少金额"}
    organ_id = t.get("organ_id") or p.get("organ_id")
    account_id = p.get("account_id")
    if ftype == "giro" and not account_id:
        return {"hit": False, "skipped": True, "reason": "转账单缺少转出账户"}
    db_rows = _recent_fin_rows(ftype, window, organ_id, account_id)
    matches = []
    for r in db_rows:
        amt = abs(_num(r.get("total_price"))) or abs(_num(r.get("change_amount")))
        if _amount_close(amt, total):
            matches.append({"number": r.get("number") or "",
                            "time": str(r.get("bill_time") or "")[:19],
                            "amount": round(amt, 2)})
    return {"hit": bool(matches), "matches": matches[:3], "skipped": False,
            "scope": "finance.create", "ftype": ftype, "window_minutes": int(window)}


def _check_master_create(action, window):
    from . import ledger as ledgermod
    p = (action or {}).get("payload") or {}
    entity = str(p.get("entity") or "")
    fields = p.get("fields") or {}
    name = str(fields.get("supplier") or fields.get("name") or "").strip()
    if entity not in _MASTER_TABLES or not name:
        return {"hit": False, "skipped": True, "reason": "缺少主数据名称或不支持的实体"}
    table, col = _MASTER_TABLES[entity]
    tenant = ledgermod.tenant_subquery()
    matches = []
    rows = _q(_MASTER_SQL.format(col=col, table=table, tenant=tenant, name=_esc(name)))
    for r in rows:
        matches.append({"id": r.get("id"), "name": r.get("name") or name,
                        "enabled": str(r.get("enabled") or "1") not in ("0", "False", "false"),
                        "match": "name"})
    bar_code = str(fields.get("barCode") or fields.get("bar_code") or "").strip()
    if entity == "material" and bar_code:
        for r in _q(_BARCODE_SQL.format(tenant=tenant, bc=_esc(bar_code))):
            matches.append({"id": r.get("id"), "name": r.get("name") or "", "match": "barCode"})
    return {"hit": bool(matches), "matches": matches[:3], "skipped": False,
            "scope": "master.create", "entity": entity, "window_minutes": int(window)}


def check_action(action, window_minutes=WINDOW_MINUTES):
    """v6 全量业务防重入口。永远不抛异常；DB 不可达时返回 skipped。"""
    try:
        kind = str((action or {}).get("kind") or "")
        if kind == "bill.create":
            return _check_bill_create(action, window_minutes)
        if kind == "finance.create":
            return _check_finance_create(action, window_minutes)
        if kind == "master.create":
            return _check_master_create(action, window_minutes)
        return {"hit": False, "skipped": True, "reason": "该操作类型不做防重"}
    except Exception:
        return {"hit": False, "skipped": True, "reason": "防重查询不可用"}


def attach(action, window_minutes=WINDOW_MINUTES):
    """把防重预警写入 action_draft["dedupe_hits"] 与 warnings（只提示，不阻断）。"""
    if not isinstance(action, dict):
        return action
    try:
        res = check_action(action, window_minutes=window_minutes)
    except Exception:
        return action
    hits = res.get("matches") or []
    action["dedupe_hits"] = hits
    if hits:
        scope = res.get("scope") or action.get("kind")
        if scope == "master.create":
            msg = (f"防重预警：已存在同名/同条码的{res.get('entity')}档案 "
                   f"（id={hits[0].get('id')}），建议改为修改而非重复建档")
        else:
            nums = "、".join(str(h.get("number") or "") for h in hits[:3])
            msg = (f"防重预警：近 {int(window_minutes)} 分钟内已有 {len(hits)} 条相似单据"
                   f"（{nums}），请确认是否重复提交")
        warnings = action.get("warnings")
        if isinstance(warnings, list):
            warnings.append(msg)
        else:
            action["warnings"] = [msg]
    return action
