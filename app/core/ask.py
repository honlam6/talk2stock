#!/usr/bin/env python3
"""Talk2Stock 统一业务 Agent：查账、录单与系统操作共用一次推理循环。

模型理解意图并决定工具；工具负责结构化数据与业务约束；错误和未通过接地的
回答会回喂给模型修正。draft_order 只创建可编辑草稿，写入仍须人工确认。
历史规则路由已移除，确定性统计函数继续作为可审计工具服务。
"""
import re
import time
import uuid

from . import config as cfgmod
from . import dbread as dbmod
from . import draft as draftmod
from .report import (official_stats, recent_bills as _rb, stock_overview, summary,
                     material_flow, _safe_stock_map)
from .erp import get_client, parallel

PROMPT_VERSION = "unified-v1-20261119"

# --------------------------------------------------------------------------
# 复合问题拆解提示：只拆分真正并列的多个子问题（避免把「可乐还有多少库存」里的「还有」误拆）
# --------------------------------------------------------------------------
def _compound_hints(text):
    """复合问题：把子问题显式列成清单注入 goal——实测仅靠规则约束模型仍会
    只查一半或漏起草第二张单，显式清单是最可靠的干预。"""
    raw = text or ""
    is_multi_draft = bool(
        re.search(r"(两张|2张|三张|3张|多张|分别.*(?:开|起草|录)|先.{1,25}再|采购.{1,40}(?:同时|并|以及|然后|顺便).{0,20}(?:卖给|销售|出库))", raw)
    )
    if (re.search(r"(生成草稿|起草|开一?张?单|录单|入库单|出库单)", raw)
            and not is_multi_draft
            and not re.search(r"(今天卖了|本月|欠款|余额|排行|体检)", raw)):
        return ""
    parts = re.split(r"另外|以及|顺便|然后|同时|还有(?!(?:多少|几|吗|没有|剩))", raw)
    parts = [p.strip(" ？?，。,；;") for p in parts if p.strip(" ？?，。,；;")]
    # 非 ERP 子问题（天气/闲聊/写诗）不进清单：v8 规则是「半句话带过，立即执行 ERP 部分」
    non_erp = re.compile(r"天气|下雨|温度|笑话|诗|唱歌|星座|算命|你好|你是谁|在吗|谢谢")
    parts = [p for p in parts if not non_erp.search(p)]
    if len(parts) > 1:
        if is_multi_draft:
            return ("\n\n# 该请求包含 %d 个独立子任务，请逐一完成（若涉及多张单据/草稿，必须全部起草，不得漏单）：\n"
                    % len(parts)) + "\n".join("- %s" % p for p in parts)
        return ("\n\n# 该问题包含 %d 个 ERP 子问题，每个都必须先用工具取证、全部查完才能作答：\n"
                % len(parts)) + "\n".join("- %s" % p for p in parts)
    if is_multi_draft:
        return "\n\n# 该请求要求起草多张单据，请确认每一笔业务都生成对应草稿，不得合并遗漏。"
    return ""


def _context(erp):
    """主数据名单作为 agent 的 context block，帮模型对齐系统里的真实名称。"""
    today_str = time.strftime("%Y-%m-%d")
    month_str = time.strftime("%Y-%m")
    header_lines = [f"# 当前日期\n今天：{today_str}，本月：{month_str}"]
    try:
        mats = []
        for m in erp.materials()[:80]:
            nm = str(m.get("name") or "").strip()
            mo = str(m.get("model") or "").strip()
            mats.append(f"{nm} {mo}" if nm and mo else nm)
        deps = [d.get("name") for d in erp.depots()][:20]
        ref_lines = [
            "# 系统主数据参考（工具参数尽量用这里的写法，商品带型号的整串照抄）",
            "商品：" + "、".join(filter(None, mats)),
            "仓库：" + "、".join(filter(None, deps)),
        ]
        try:
            sups = [s.get("supplier") for s in (erp.suppliers("供应商") or [])[:15]]
            if sups:
                ref_lines.append("供应商：" + "、".join(filter(None, sups)))
        except Exception:
            pass
        try:
            cuss = [c.get("supplier") for c in (erp.suppliers("客户") or [])[:15]]
            if cuss:
                ref_lines.append("客户：" + "、".join(filter(None, cuss)))
        except Exception:
            pass
        try:
            accs = [a.get("name") for a in (erp.accounts() or [])[:10]]
            if accs:
                ref_lines.append("结算账户：" + "、".join(filter(None, accs)))
        except Exception:
            pass
        header_lines.append("\n".join(ref_lines))
    except Exception:
        pass
    out = "\n\n".join(header_lines)
    # 全库表结构动态注入：数据库不可达时为空串，旧工具照常可用
    try:
        brief = dbmod.schema_brief()
        if brief:
            out = (out + "\n\n" + brief).strip()
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------
# 工具实现（全部只读，返回 (data, 模板句)——模板句是接地兜底，只用 data 里的数字）
# --------------------------------------------------------------------------
def _cand_label(c):
    """商品候选的可读写法：名字+型号（同名不同规格靠型号区分）。"""
    if isinstance(c, dict):
        return c.get("name", "") + (f"（{c['model']}）" if c.get("model") else "")
    return str(c)


def _same_name_variants(erp, mrow):
    """同名多规格（如同名不同型号）全部列出——禁止静默挑一个，否则库存会被张冠李戴。"""
    try:
        base = str((mrow or {}).get("name") or "").strip().lower()
        if not base:
            return []
        return [m for m in (erp.materials() or [])
                if str(m.get("name") or "").strip().lower() == base]
    except Exception:
        return []


def _query_specified(erp, name, variants):
    """问句里是否已经指明型号/规格（指明则只查那一个）。"""
    q = str(name or "").strip().lower()
    if not q:
        return None
    hits = []
    for v in variants:
        for f in ("model", "standard"):
            val = str(v.get(f) or "").strip().lower()
            if val and val in q:
                hits.append(v)
                break
    return hits[0] if len(hits) == 1 else None


_STATUS_LABELS = {"0": "草稿", "1": "已审核", "2": "已完成", "3": "部分完成"}


def _status_label(raw):
    s = str(raw or "").strip()
    return _STATUS_LABELS.get(s, s or "未知")


def _stock_query_list(args, erp):
    """按仓库和/或库存阈值查全部在库 SKU（跨仓聚合 + by_depot 明细）。"""
    depot_filter = str(args.get("depot") or "").strip()
    raw_min = args.get("min_stock")
    min_stock = None
    if raw_min not in (None, ""):
        try:
            min_stock = float(raw_min)
        except (TypeError, ValueError):
            return {"error": f"min_stock 必须是数字（收到：{raw_min}）"}, f"min_stock 参数格式错误：{raw_min}"
    try:
        top = min(max(int(args.get("top") or 10), 1), 50)
    except (TypeError, ValueError):
        top = 10

    depot_id = None
    depot_label = ""
    if depot_filter:
        drow, _dkind = erp.find_depot(depot_filter)
        if not drow:
            cands = erp._ranked_candidates(erp.depots(), "name", depot_filter, n=3)
            data = {"mode": "list", "depot": depot_filter, "found_depot": False, "candidates": cands}
            note = (f"系统里没有叫「{depot_filter}」的仓库"
                    + (f"，最接近的仓库：{'、'.join(cands)}" if cands else "。")
                    + "。请用正确的仓库名，或不指定仓库查全仓合计。")
            return data, note
        depot_id = drow.get("id")
        depot_label = str(drow.get("name") or depot_filter)

    grouped = {}
    used_sql = False
    try:
        from . import ledger as ledgermod
        t = ledgermod.tenant_subquery()
        conds = ["IFNULL(cs.delete_flag,'0')!='1'", f"cs.tenant_id={t}"]
        if depot_id is not None:
            conds.append(f"cs.depot_id={int(depot_id)}")
        sql = (
            "SELECT m.id, m.name, IFNULL(m.model,'') AS model, IFNULL(m.unit,'') AS unit, "
            "d.name AS depot_name, IFNULL(cs.current_number,0) AS qty "
            "FROM jsh_material_current_stock cs "
            "JOIN jsh_material m ON m.id=cs.material_id AND IFNULL(m.delete_flag,'0')!='1' "
            "JOIN jsh_depot d ON d.id=cs.depot_id AND IFNULL(d.delete_Flag,'0')!='1' "
            f"WHERE {' AND '.join(conds)}"
        )
        rows_sql = dbmod._run(sql, limit=10000)["rows"]
        for r in rows_sql:
            mid = int(float(r["id"]))
            qty = float(r.get("qty") or 0)
            entry = grouped.setdefault(mid, {
                "id": mid,
                "name": str(r.get("name") or ""),
                "model": str(r.get("model") or ""),
                "unit": str(r.get("unit") or ""),
                "by_depot": [],
                "total": 0.0,
            })
            entry["by_depot"].append({"depot": str(r.get("depot_name") or ""), "stock": round(qty, 2)})
            entry["total"] += qty
        used_sql = True
    except Exception:
        used_sql = False

    if not used_sql:
        deps = [d for d in (erp.depots() or []) if depot_id is None or str(d.get("id")) == str(depot_id)]
        for m in (erp.materials() or []):
            mid = m.get("id")
            if mid is None:
                continue
            by_dep, total = [], 0.0
            for d in deps:
                st = erp.stock(mid, d["id"])
                if st is None:
                    continue
                by_dep.append({"depot": str(d.get("name") or ""), "stock": round(float(st), 2)})
                total += float(st)
            if by_dep:
                grouped[int(mid)] = {
                    "id": int(mid),
                    "name": str(m.get("name") or ""),
                    "model": str(m.get("model") or ""),
                    "unit": str(m.get("unit") or ""),
                    "by_depot": by_dep,
                    "total": total,
                }

    all_items = []
    exact_boundary = 0
    for entry in grouped.values():
        entry["total"] = round(entry["total"], 2)
        entry["by_depot"].sort(key=lambda x: -x["stock"])
        if min_stock is not None:
            if abs(entry["total"] - min_stock) < 1e-6:
                exact_boundary += 1
            if entry["total"] <= min_stock:
                continue
        elif entry["total"] == 0 and not depot_label:
            continue
        all_items.append(entry)

    all_items.sort(key=lambda r: (-r["total"], r["id"]))
    shown = all_items[:top]
    truncated = len(all_items) > len(shown)

    scope_desc = depot_label if depot_label else "全仓合计"
    filter_desc = f"库存 > {min_stock:g}" if min_stock is not None else "按库存降序"
    data = {
        "mode": "list",
        "depot": depot_label,
        "min_stock": min_stock,
        "filter": "gt" if min_stock is not None else "",
        "top": top,
        "count": len(shown),
        "total_count": len(all_items),
        "truncated": truncated,
        "items": shown,
    }
    if exact_boundary:
        data["exact_boundary_count"] = exact_boundary
    if not shown:
        note = f"{scope_desc}中没有满足「{filter_desc}」的商品。"
        if exact_boundary:
            note += f"（另有 {exact_boundary} 种商品库存恰好等于 {min_stock:g}。）"
        return data, note
    def _fmt_item(it):
        nm = f"{it['name']}（{it['model']}）" if it.get("model") else it["name"]
        deps_s = "/".join(f"{b['depot']}{b['stock']:g}" for b in it["by_depot"] if b["stock"] != 0 or depot_label)
        return f"{nm} {it['total']:g}{it['unit']}" + (f"[{deps_s}]" if deps_s else "")
    head = f"{scope_desc}（{filter_desc}）共 {len(all_items)} 种商品"
    if truncated:
        head += f"，显示前 {len(shown)} 种"
    body = "；".join(_fmt_item(it) for it in shown[:15])
    if len(shown) > 15:
        body += f" 等共 {len(shown)} 种"
    extra_b = f"（另有 {exact_boundary} 种恰好等于 {min_stock:g}）" if exact_boundary else ""
    return data, f"{head}：{body}。{extra_b}"


_MULTI_MATERIAL_SPLIT_RE = re.compile(r"[、,，;；\n]+|(?:以及|和|及)(?!.*(?:仓库|门店|客户|供应商))")


def _split_material_query(name):
    """把逗号/顿号/分号/“和”分隔的多商品名拆成独立列表；仅在 >=2 项时返回。"""
    s = str(name or "").strip()
    if not s:
        return []
    parts = [p.strip(" 　「」\"'").strip() for p in _MULTI_MATERIAL_SPLIT_RE.split(s)]
    seen, out = set(), []
    for p in parts:
        if not p or len(p) > 40 or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out if 2 <= len(out) <= 10 else []


def _stock_query_multi(parts, depot_filter, erp):
    """一次查询多个商品的库存，分别汇总分仓库存与合计。"""
    items, notes, found_count = [], [], 0
    for part in parts:
        res = _stock_query(
            {"material": part, "depot": depot_filter, "_no_split": True},
            erp,
        )
        data, note = res[0], res[1]
        row = dict(data) if isinstance(data, dict) else {"material": part, "found": False}
        row.setdefault("material", part)
        if row.get("found") or row.get("by_depot") is not None:
            found_count += 1
        items.append(row)
        if note:
            notes.append(str(note).rstrip("。"))
    out = {
        "multi": True,
        "materials": parts,
        "count": len(items),
        "found_count": found_count,
        "items": items,
    }
    if depot_filter:
        out["depot"] = depot_filter
    summary = f"批量查询 {len(items)} 个商品库存（命中 {found_count} 个）：" + "；".join(notes) + "。"
    return out, summary


def _stock_query(args, erp):
    args = args or {}
    name = str(args.get("material") or "").strip()
    mid = args.get("material_id")
    depot_filter = str(args.get("depot") or "").strip()
    min_stock = args.get("min_stock")
    raw_top = args.get("top")
    no_split = bool(args.get("_no_split"))
    if not name and mid in (None, ""):
        if depot_filter or min_stock not in (None, "") or raw_top not in (None, ""):
            return _stock_query_list(args, erp)
        msg = "action=stock 需传 material（商品名）或 depot（按仓查库存Top）或 min_stock（按库存阈值筛选）"
        return {"error": msg}, msg
    if mid not in (None, "") or (name.isdigit() and name):
        # 显式按 ID 查（多规格消歧用）
        try:
            rid = int(mid if mid not in (None, "") else name)
        except (TypeError, ValueError):
            rid = None
        mrow = erp.material_by_id(rid) if rid else None
        kind = "id"
        if not mrow:
            return {"material": name, "found": False, "candidates": []}, \
                f"系统里没有 ID={mid or name} 的商品档案"
        name = str(mrow.get("name") or name)
        return _stock_query_single({"material": name, "depot": args.get("depot")}, erp, mrow, kind)
    mrow, kind = erp.find_material(name)
    if not mrow:
        # 优先检测同名或前缀多规格商品（如「农夫山泉」「螺丝」匹配多个规格）
        try:
            mats = erp.materials() or []
            ql = name.lower()
            exact_hits = [m for m in mats if str(m.get("name") or "").strip().lower() == ql]
            if len(exact_hits) > 1:
                picked = _query_specified(erp, name, exact_hits)
                if picked is not None:
                    return _stock_query_single(args, erp, picked, "spec")
                return _stock_query_variants(args, erp, exact_hits)
            # 问句带型号但 find_material 没命中（例如「螺丝（M8×20）」）
            base_hits = [m for m in mats
                         if str(m.get("name") or "").strip().lower()
                         and str(m.get("name") or "").strip().lower() in ql]
            picked = _query_specified(erp, name, base_hits)
            if picked is not None:
                return _stock_query_single(args, erp, picked, "spec")
            sub_hits = [m for m in mats
                        if ql and ql in str(m.get("name") or "").strip().lower()]
            if len(sub_hits) > 1 and (kind == "ambiguous" or len(sub_hits) <= 10):
                picked_sub = _query_specified(erp, name, sub_hits)
                if picked_sub is not None:
                    return _stock_query_single(args, erp, picked_sub, "spec")
                return _stock_query_variants(args, erp, sub_hits)
            if len(sub_hits) == 1:
                return _stock_query_single(args, erp, sub_hits[0], "fuzzy")
        except Exception:
            pass
        # 整体未命中时，再尝试按逗号/顿号/分号/“和”拆分多商品查询（绝不破坏单个商品名匹配）
        if not no_split:
            parts = _split_material_query(name)
            if parts:
                return _stock_query_multi(parts, depot_filter, erp)
        cands = erp.material_candidates(name)
        labels = [_cand_label(c) for c in cands]
        return {"material": name, "found": False, "candidates": cands}, \
            f"系统里没有查到「{name}」的唯一档案" + (
                f"，最接近的档案：{'、'.join(labels)}，请说明要哪个规格" if labels else "")
    variants = _same_name_variants(erp, mrow)
    if len(variants) > 1:
        picked = _query_specified(erp, name, variants)
        if picked is not None:
            return _stock_query_single(args, erp, picked, "spec")
        return _stock_query_variants(args, erp, variants)
    return _stock_query_single(args, erp, mrow, kind)


def _stock_query_variants(args, erp, variants):
    """同名多规格：逐规格给出库存，绝不静默合并或只挑一个。"""
    depot_filter = str(args.get("depot") or "").strip()
    deps = erp.depots()
    if depot_filter:
        drow, _ = erp.find_depot(depot_filter)
        deps = [drow] if drow else []
    out, grand = [], 0.0
    for v in variants:
        rows, total = [], 0.0
        for d in deps:
            st = erp.stock(v["id"], d["id"])
            if st is None:
                continue
            rows.append({"depot": d.get("name"), "stock": float(st)})
            total += float(st)
        grand += total
        out.append({"id": v.get("id"), "name": v.get("name"),
                    "model": v.get("model") or "", "standard": v.get("standard") or "",
                    "unit": v.get("unit") or "", "by_depot": rows, "total": round(total, 2)})
    def _vlabel(r):
        spec = r["model"] or r["standard"] or r["name"] or "默认规格"
        deps_s = "/".join(f"{b['depot']}{b['stock']:g}" for b in r["by_depot"])
        dep_part = f"[{deps_s}]" if deps_s else ""
        return f"{spec}（ID {r['id']}）{r['total']:g}{r['unit']}{dep_part}"

    labels = "、".join(_vlabel(r) for r in out)
    data = {"material": str(args.get("material") or (out[0]["name"] if out else "")).strip(),
            "ambiguous": True, "variants": out, "total": round(grand, 2), "found": True}
    note = (f"「{data['material']}」匹配到 {len(out)} 个规格，各仓明细如下：{labels}；"
            f"合计 {round(grand, 2):g}。要查单个规格请带型号，或用 material_id 指定。")
    options = [
        {
            "label": f"{r['name']}" + (f"（{r['model'] or r['standard']}）" if (r.get("model") or r.get("standard")) else ""),
            "value": str(r.get("id")),
            "hint": f"库存 {r['total']:g}{r['unit']} · ID {r['id']}",
        }
        for r in out
    ]
    clar = {
        "question": f"「{data['material']}」有 {len(out)} 个规格，请问你要查看哪一个？",
        "field": "material",
        "options": options,
        "allow_custom": True,
        "multi_select": False,
        "source": "stock_query",
    }
    data["clarification"] = clar
    return data, note


def _stock_query_single(args, erp, mrow, kind):
    depot_filter = str(args.get("depot") or "").strip()
    if depot_filter:
        # 仓库过滤走 find_depot（exact/模糊/双向包含），与商品匹配同口径。
        # 查无此仓必须明说——旧实现精确匹配查空后误报「没有库存记录」（失败案例 F10）。
        drow, dkind = erp.find_depot(depot_filter)
        if not drow:
            cands = erp._ranked_candidates(erp.depots(), "name", depot_filter, n=3)
            data = {"material": mrow.get("name"), "depot": depot_filter,
                    "found_depot": False, "candidates": cands}
            note = (f"系统里没有叫「{depot_filter}」的仓库"
                    + (f"，最接近的仓库：{'、'.join(cands)}" if cands else "。")
                    + f"。要查「{mrow.get('name')}」库存请用正确的仓库名，或不指定仓库查各仓合计。")
            return data, note
        deps = [drow]
    else:
        deps = erp.depots()
    rows, total = [], 0.0
    for d in deps:
        st = erp.stock(mrow["id"], d["id"])
        if st is None:
            continue
        rows.append({"depot": d.get("name"), "stock": float(st)})
        total += float(st)
    unit = mrow.get("unit") or ""
    flow = material_flow(mrow["id"], (deps[0].get("id") if depot_filter and deps else None)) or {}
    safe_val = None
    try:
        safe_val = _safe_stock_map(erp).get(int(mrow["id"]))
    except Exception:
        safe_val = None
    data = {"material": mrow.get("name"), "model": mrow.get("model") or "", "unit": unit, "by_depot": rows,
            "total": round(total, 2), "matched": kind or "exact",
            "initial": flow.get("initial"), "in_sum": flow.get("in_sum"),
            "out_sum": flow.get("out_sum")}
    if mrow.get("standard"):
        data["standard"] = mrow.get("standard")
    if safe_val:
        data["safe_stock"] = safe_val
    if depot_filter:
        data["depot_matched"] = dkind
    equiv_note = ""
    try:
        gid = mrow.get("unitId")
        grp = erp.unit_group_by_id(gid) if (gid and hasattr(erp, "unit_group_by_id")) else None
        if isinstance(grp, dict):
            ratio = float(grp.get("ratio") or 0)
            basic = str(grp.get("basicUnit") or "").strip()
            other = str(grp.get("otherUnit") or "").strip()
            if ratio > 0 and basic and other and unit == basic:
                equiv = round(total / ratio, 2)
                data["unit_group"] = {"basic_unit": basic, "other_unit": other,
                                      "ratio": ratio, "other_unit_equiv": equiv}
                equiv_note = f"（按 1{other}={ratio:g}{basic}，约 {equiv:g}{other}）"
    except Exception:
        equiv_note = ""
    detail = "；".join(f"{r['depot']} {r['stock']:g}" for r in rows) if rows else "各仓均无库存记录"
    trail = ""
    if flow.get("initial"):
        trail = ("期初 {initial:g}{u}、累计入库 {i:g}{u}、累计出库 {o:g}{u}。"
                 .format(u=unit, initial=flow["initial"], i=flow.get("in_sum") or 0,
                         o=flow.get("out_sum") or 0))
    safe_note = ""
    if safe_val and total < safe_val and not depot_filter:
        safe_note = f"低于安全库存 {safe_val:g}{unit}。"
    return data, (f"「{mrow.get('name')}」当前库存 {total:g}{unit}{equiv_note}。{detail}。{trail}{safe_note}"
                  if rows else f"「{mrow.get('name')}」在系统里没有库存记录。")


def _low_stock(_args, erp):
    ov = stock_overview(erp, limit=200, safe_map=_safe_stock_map(erp))
    warn = ov.get("warn_list") or []

    def _gap(w):
        try:
            line = float((w.get("tight") or {}).get("low") or w.get("threshold") or ov.get("threshold") or 0)
            return round(max(0.0, line - float(w.get("stock") or 0)), 2)
        except (TypeError, ValueError):
            return 0.0

    warn_out = []
    for w in warn:
        ww = dict(w)
        ww["gap"] = _gap(w)
        ww["level"] = "below_low"
        warn_out.append(ww)
    data = {"kinds": ov.get("kinds"), "negative": ov.get("negative"),
            "low": ov.get("low"), "threshold": ov.get("threshold"),
            "warn_count": len(warn_out),
            "warn_list": warn_out}
    head = f"共 {ov.get('kinds')} 种商品，其中 {ov.get('negative')} 种负库存、{ov.get('low')} 种低于安全库存（完整清单 {len(warn_out)} 项）。"

    def _wlabel(w):
        unit = w.get("unit") or ""
        if w.get("tight"):
            t = w["tight"]
            gap = max(0.0, float(t.get("low") or 0) - float(w.get("stock") or 0))
            return ("%s 合计 %g%s（%s %g，安全下限 %g，缺 %g%s）"
                    % (w["name"], w["stock"], unit, t["depot"], t["stock"], t["low"], gap, unit))
        threshold = float(w.get("threshold") or ov.get("threshold") or 0)
        gap = max(0.0, threshold - float(w.get("stock") or 0))
        return "%s %g%s（安全下限 %g，缺 %g%s）" % (
            w["name"], w["stock"], unit, threshold, gap, unit)

    body = ("低于安全下限：" + "；".join(_wlabel(w) for w in warn)) if warn else "暂无低于安全下限的库存。"
    return data, head + body


def _today_stats(_args, erp):
    st = official_stats(erp)
    scope = st.get("today") or {}
    data = {"scope": "今天", "buy": scope.get("buy"), "buy_n": scope.get("buy_n"),
            "sell": scope.get("sell"), "sell_n": scope.get("sell_n"),
            "return_n": scope.get("return_n", 0), "return_amt": scope.get("return_amt", 0.0),
            "sell_return_n": scope.get("sell_return_n", 0), "sell_return_amt": scope.get("sell_return_amt", 0.0),
            "buy_return_n": scope.get("buy_return_n", 0), "buy_return_amt": scope.get("buy_return_amt", 0.0),
            "profit_cash": scope.get("profit")}
    ret = (f"（含退货 {data['return_n']} 笔 {data['return_amt']:,.2f} 元）"
           if data["return_n"] else "")
    return data, (f"今天采购 {scope.get('buy'):,.2f} 元（{scope.get('buy_n')} 笔），"
                  f"销售 {scope.get('sell'):,.2f} 元（{scope.get('sell_n')} 笔）{ret}，"
                  f"现金流差额 {scope.get('profit'):,.2f} 元（销售-采购，非毛利）。")


def _month_stats(args, erp):
    month = str((args or {}).get("month") or "").strip()
    if month:
        if not re.match(r"^\d{4}-\d{2}$", month):
            return {"error": "month 要用 YYYY-MM", "got": month}, f"month 参数格式错误：{month}"
        scope = None
        try:
            from . import ledger as ledgermod
            ps = ledgermod.period_stats(month=month)
            if isinstance(ps, dict) and isinstance(ps.get("month_stat"), dict):
                scope = ps["month_stat"]
        except Exception:
            scope = None
        if scope is None:
            # REST 回退：按指定月份统计已过账单据
            buy = sell = ret_buy = ret_sell = 0.0
            buy_n = sell_n = ret_buy_n = ret_sell_n = 0
            try:
                for b in (erp.all_bills() or []):
                    if str(b.get("deleteFlag")) == "1" or str(b.get("status")) != "1":
                        continue
                    t = str(b.get("operTime") or b.get("operTimeStr") or "")[:7]
                    if t != month:
                        continue
                    st_name = str(b.get("subType") or "")
                    amt = float(b.get("totalPrice") or 0)
                    if st_name == "采购":
                        buy += amt; buy_n += 1
                    elif st_name == "采购退货":
                        buy -= amt; ret_buy += amt; ret_buy_n += 1
                    elif st_name in ("销售", "零售"):
                        sell += amt; sell_n += 1
                    elif st_name in ("销售退货", "零售退货"):
                        sell -= amt; ret_sell += amt; ret_sell_n += 1
            except Exception:
                pass
            scope = {
                "buy": round(buy, 2), "buy_n": buy_n,
                "sell": round(sell, 2), "sell_n": sell_n,
                "buy_return_n": ret_buy_n, "buy_return_amt": round(ret_buy, 2),
                "sell_return_n": ret_sell_n, "sell_return_amt": round(ret_sell, 2),
                "return_n": ret_buy_n + ret_sell_n, "return_amt": round(ret_buy + ret_sell, 2),
                "profit": round(sell - buy, 2),
            }
        label = month
    else:
        st = official_stats(erp)
        scope = st.get("month") or {}
        label = "本月"
    net_buy = round(float(scope.get("buy") or 0.0), 2)
    net_sell = round(float(scope.get("sell") or 0.0), 2)
    data = {"scope": label, "buy": net_buy, "buy_n": scope.get("buy_n", 0),
            "net_purchase": net_buy,
            "sell": net_sell, "sell_n": scope.get("sell_n", 0),
            "net_sales": net_sell,
            "return_n": scope.get("return_n", 0), "return_amt": scope.get("return_amt", 0.0),
            "sell_return_n": scope.get("sell_return_n", 0), "sell_return_amt": scope.get("sell_return_amt", 0.0),
            "buy_return_n": scope.get("buy_return_n", 0), "buy_return_amt": scope.get("buy_return_amt", 0.0),
            "profit_cash": scope.get("profit", 0.0)}
    if month:
        data["month"] = month
    ret_parts = []
    if data["buy_return_n"]:
        ret_parts.append(f"采购退货 {data['buy_return_n']} 笔 {data['buy_return_amt']:,.2f} 元")
    if data["sell_return_n"]:
        ret_parts.append(f"销售退货 {data['sell_return_n']} 笔 {data['sell_return_amt']:,.2f} 元")
    if not ret_parts and data["return_n"]:
        ret_parts.append(f"退货 {data['return_n']} 笔 {data['return_amt']:,.2f} 元")
    ret = f"（已扣除{'、'.join(ret_parts)}）" if ret_parts else ""
    return data, (f"{label}采购净额 {data['net_purchase']:,.2f} 元（{data['buy_n']} 笔），"
                  f"销售净额 {data['net_sales']:,.2f} 元（{data['sell_n']} 笔）{ret}，"
                  f"现金流差额 {data['profit_cash']:,.2f} 元（销售净额-采购净额，非毛利）。")


def _debts(args, erp):
    a = args or {}
    type_raw = str(a.get("type") or "").strip().lower()
    try:
        limit = int(a.get("limit")) if a.get("limit") is not None else None
        if limit is not None:
            limit = min(max(limit, 1), 200)
    except (TypeError, ValueError):
        limit = None
    s = summary(erp)
    recv_list = list(s.get("debt_recv") or [])
    pay_list = list(s.get("debt_pay") or [])
    if limit is not None:
        recv_list = recv_list[:limit]
        pay_list = pay_list[:limit]
    want_recv = type_raw not in ("应付", "payable", "采购")
    want_pay = type_raw not in ("应收", "receivable", "销售")
    data = {}
    if want_recv:
        data["receivable_top"] = recv_list
        data["receivable_total"] = s.get("debt_recv_total")
    if want_pay:
        data["payable_top"] = pay_list
        data["payable_total"] = s.get("debt_pay_total")
    try:
        from . import ledger as ledgermod
        ds = ledgermod.debt_summary()
        ops = ledgermod.ops_counts()
        if ds:
            data["need_recv_count"] = int(ds.get("need_recv") or 0)
            data["need_pay_count"] = int(ds.get("need_pay") or 0)
        if ops:
            data["wait_bills"] = int(ops.get("wait_bills") or 0)
    except Exception:
        pass
    recv = "；".join(f"{x['name']} {x['amount']:,.2f}" for x in recv_list[:4])
    pay = "；".join(f"{x['name']} {x['amount']:,.2f}" for x in pay_list[:4])
    parts = []
    if want_recv:
        parts.append(f"客户共欠我 {s.get('debt_recv_total'):,.2f} 元（{recv or '无'}）")
    if want_pay:
        parts.append(f"我欠供应商 {s.get('debt_pay_total'):,.2f} 元（{pay or '无'}）")
    tpl = "；".join(parts) + "。"
    return data, tpl


def _account_balance(_args, erp):
    """资金账户余额与本月净变动（统一走 ledger 会计流水口径，不读静态 current_amount）。"""
    acc = None
    try:
        from . import ledger as ledgermod
        acc = ledgermod.account_summary()
    except Exception:
        acc = None
    if acc:
        rows = [
            {"name": a.get("name") or "", "balance": float(a.get("amount") or 0),
             "initial": float(a.get("initial") or 0), "month_change": float(a.get("month") or 0)}
            for a in (acc.get("accounts") or [])
        ]
        data = {
            "total_balance": round(float(acc.get("current") or 0), 2),
            "month_change": round(float(acc.get("month") or 0), 2),
            "accounts": rows,
        }
    else:
        st = official_stats(erp)
        ac = st.get("account") or {}
        rows = [
            {"name": a.get("name") or "",
             "balance": round(float(a.get("currentAmount") or 0), 2)}
            for a in (erp.accounts() or [])
        ]
        data = {
            "total_balance": round(float(ac.get("current") or 0), 2),
            "month_change": round(float(ac.get("month") or 0), 2),
            "accounts": rows,
        }
    detail = "、".join(f"{a['name']} {a['balance']:,.2f} 元" for a in data["accounts"]) or "无活跃账户"
    tpl = (f"当前资金账户总余额 {data['total_balance']:,.2f} 元"
           f"（本月净变动 {data['month_change']:+,.2f} 元）：{detail}。")
    return data, tpl


def _ops_summary(_args, erp):
    """待审核、待收款、待付款单据张数与应收应付合计（权威账本口径）。"""
    ops = ds = acc = None
    try:
        from . import ledger as ledgermod
        ops = ledgermod.ops_counts()
        ds = ledgermod.debt_summary()
        acc = ledgermod.account_summary()
    except Exception:
        ops = ds = acc = None
    if ops is not None and ds is not None:
        wait = int(ops.get("wait_bills") or 0)
        recv = int(ds.get("need_recv") or 0)
        pay = int(ds.get("need_pay") or 0)
        recv_tot = round(float(ds.get("debt_recv_total") or 0), 2)
        pay_tot = round(float(ds.get("debt_pay_total") or 0), 2)
        acc_bal = round(float((acc or {}).get("current") or 0), 2)
    else:
        st = official_stats(erp)
        s = summary(erp)
        wait = int(st.get("wait_bills") or 0)
        recv = int(st.get("need_recv") or 0)
        pay = int(st.get("need_pay") or 0)
        recv_tot = round(float(s.get("debt_recv_total") or 0), 2)
        pay_tot = round(float(s.get("debt_pay_total") or 0), 2)
        acc_bal = round(float((st.get("account") or {}).get("current") or 0), 2)
    data = {
        "wait_bills": wait,
        "need_recv_count": recv,
        "need_pay_count": pay,
        "receivable_total": recv_tot,
        "payable_total": pay_tot,
        "account_balance": acc_bal,
    }
    tpl = (f"当前待审核单据 {wait} 张；"
           f"待收款（未收清销售单）{recv} 张、应收合计 {recv_tot:,.2f} 元；"
           f"待付款（未付清采购单）{pay} 张、应付合计 {pay_tot:,.2f} 元。")
    return data, tpl


def _compact_bill_row(b):
    """压平单据行：只保留 7 个核心字段，避免工具观察被大字典截断成 _preview。"""
    return {
        "number": str(b.get("number") or ""),
        "date": str(b.get("date") or b.get("time") or b.get("d") or "")[:10],
        "type": str(b.get("type") or ""),
        "party": str(b.get("party") or "—"),
        "goods": str(b.get("goods") or "").strip()[:40],
        "total": round(float(b.get("total") or 0), 2),
        "status": _status_label(b.get("status")),
    }


def _recent_bills(args, erp):
    a = args or {}
    try:
        lim = max(1, min(int(a.get("limit") or 10), 30))
    except (TypeError, ValueError):
        lim = 10
    status = str(a.get("status") or "").strip()
    sub_type = str(a.get("sub_type") or "").strip()
    raw = _rb(erp, limit=lim, status=status, sub_type=sub_type) if (status or sub_type) else _rb(erp, limit=lim)
    bills = [_compact_bill_row(b) for b in (raw or [])]
    data = {"bills": bills, "count": len(bills)}
    if status:
        data["status"] = status
    if sub_type:
        data["sub_type"] = sub_type
    if not bills:
        return data, "系统里没有符合条件的单据。"
    lines = "；".join(f"{b['date']} {b['number']} {b['type']} {b['party']} {b['total']:,.2f}元({b['status']})" for b in bills[:5])
    return data, f"最近 {len(bills)} 张单：{lines}。"


def _stock_value(_args, erp):
    st = official_stats(erp)
    sm = st.get("stock_money") or {}
    val = float(sm.get("total_value") or 0)
    qty = float(sm.get("total_stock") or 0)
    data = {
        "total_stock": sm.get("total_stock"),
        "total_value": sm.get("total_value"),
        "authoritative": True,
        "source": "ERP官方进销存货值口径",
    }
    return data, f"ERP 官方权威口径库存货值合计 {val:,.2f} 元（共 {qty:g} 件）。请直接采信此官方权威值，无需再用 SQL 按单价重算。"


def _procurement_suggest(args, erp):
    """agent 工具：智能采购建议（确定性算法，数字可复算）。"""
    from . import procurement as pmod
    return pmod.tool_suggest(erp, args)


def _master_count(args, erp):
    """主数据计数（单一实体注册表：未知实体 fail-closed；部门读取组织表，绝不 fallback 成商品）。"""
    from . import kernel as kernelmod
    raw = str(args.get("entity") or args.get("kind") or "").strip()
    spec = kernelmod.resolve_query_entity(raw)
    if spec is None:
        supported = "、".join(kernelmod.ENTITY_REGISTRY.keys())
        msg = "不支持的主数据类型：%s（支持：%s）" % (raw or "空", supported)
        return {"error": msg, "supported_entities": list(kernelmod.ENTITY_REGISTRY.keys())}, msg
    ent = spec["label"]
    unit = spec.get("unit") or "个"
    if spec.get("kind") == "sql_org":
        try:
            from . import dbread as dbmod
            from . import ledger as ledgermod
            t = ledgermod.tenant_subquery()
            rows = dbmod._run(
                "SELECT org_no, org_abr FROM jsh_organization "
                "WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id=%s ORDER BY id LIMIT 100" % t,
                limit=100,
            ).get("rows") or []
        except Exception as e:
            msg = "部门查询失败：%s" % str(e)[:100]
            return {"error": msg}, msg
    elif spec.get("kind") == "erp_party":
        rows = erp.suppliers(spec.get("party_type") or ent) or []
    else:
        fn = getattr(erp, spec.get("method") or "", None)
        rows = fn() if callable(fn) else []

    def label(r):
        for k in ("supplier", "name", "userName", "org_abr", "org_no"):
            if r.get(k):
                return str(r[k])
        return ""

    names = [x for x in (label(r) for r in rows) if x][:6]
    data = {"entity": ent, "count": len(rows), "sample": names}
    tpl = f"系统里共有 {len(rows)} {unit}{ent}。"
    if names:
        tpl += "例如：" + "、".join(names) + ("等。" if len(rows) > len(names) else "。")
    return data, tpl


def _query_bills(args, erp):
    """按往来单位/日期/区间/月份/单据类型/商品查单据明细（优先 DB 全量计数后截断，绕开 REST 翻页上限）。"""
    import calendar
    party = str(args.get("party") or "").strip()
    date_s = str(args.get("date") or "").strip()   # YYYY-MM-DD / 今天 / 昨天
    begin_date = str(args.get("begin_date") or "").strip()
    end_date = str(args.get("end_date") or "").strip()
    month = str(args.get("month") or "").strip()
    sub_type = str(args.get("sub_type") or "").strip()
    status = str(args.get("status") or "").strip()
    material = str(args.get("material") or "").strip()
    try:
        limit = min(max(int(args.get("limit") or 30), 1), 100)
    except (TypeError, ValueError):
        limit = 30
    today = time.strftime("%Y-%m-%d")
    alias = {"今天": today, "昨天": time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))}
    day = alias.get(date_s, date_s)
    if day and not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        return {"error": "date 要用 YYYY-MM-DD（或「今天」「昨天」）", "got": date_s}, \
            "date 参数没认出来（%s），请用 YYYY-MM-DD" % date_s
    if month and not begin_date and not end_date and not day:
        if re.match(r"^\d{4}-\d{2}$", month):
            y, m = int(month[:4]), int(month[5:7])
            last_day = calendar.monthrange(y, m)[1]
            begin_date = f"{month}-01"
            end_date = f"{month}-{last_day:02d}"
        else:
            return {"error": "month 要用 YYYY-MM", "got": month}, "month 参数格式错误：%s" % month
    if begin_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", begin_date):
        return {"error": "begin_date 要用 YYYY-MM-DD", "got": begin_date}, "begin_date 参数格式错误：%s" % begin_date
    if end_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", end_date):
        return {"error": "end_date 要用 YYYY-MM-DD", "got": end_date}, "end_date 参数格式错误：%s" % end_date

    data = None
    # status="0" 等非已过账过滤直接走带 status 过滤的 SQL，避免 ledger.query_bills 硬编码 posted_where
    if status in ("0", "1", "2", "3"):
        try:
            from . import ledger as ledgermod
            t = ledgermod.tenant_subquery()
            wheres = ["IFNULL(h.delete_flag,'0')!='1'", f"h.tenant_id={t}", f"h.status='{status}'"]
            if party:
                wheres.append(f"IFNULL(s.supplier,'') LIKE '%{ledgermod._like_esc(party)}%'")
            if day:
                wheres.append(f"DATE_FORMAT(h.oper_time,'%Y-%m-%d')='{ledgermod._esc(day)}'")
            else:
                if begin_date:
                    wheres.append(f"h.oper_time >= '{ledgermod._esc(begin_date)} 00:00:00'")
                if end_date:
                    wheres.append(f"h.oper_time <= '{ledgermod._esc(end_date)} 23:59:59'")
            if sub_type:
                wheres.append(f"h.sub_type='{ledgermod._esc(sub_type)}'")
            if material:
                mat_like = ledgermod._like_esc(material)
                wheres.append(
                    "EXISTS (SELECT 1 FROM jsh_depot_item di JOIN jsh_material m ON m.id=di.material_id "
                    f"WHERE di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' AND m.name LIKE '%{mat_like}%')"
                )
            wsql = " AND ".join(wheres)
            cnt_rows = dbmod._run(
                "SELECT COUNT(*) AS n, COALESCE(SUM(" + ledgermod._gross_expr("h") + "), 0) AS s "
                "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                f"WHERE {wsql}",
                limit=1,
            )["rows"]
            real_count = int(float(cnt_rows[0]["n"])) if cnt_rows else 0
            real_sum = round(float(cnt_rows[0]["s"] or 0), 2) if cnt_rows else 0.0
            rows_raw = dbmod._run(
                "SELECT h.id, h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS d, "
                "h.type, h.sub_type, h.status, IFNULL(s.supplier,'—') AS party, "
                f"{ledgermod._gross_expr('h')} AS total "
                "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                f"WHERE {wsql} ORDER BY h.oper_time DESC, h.id DESC LIMIT {limit}",
                limit=limit,
            )["rows"]
            id_list = [str(int(float(r["id"]))) for r in rows_raw if r.get("id") not in (None, "")]
            goods_map = {}
            if id_list:
                try:
                    grows = dbmod._run(
                        "SELECT di.header_id, IFNULL(m.name,'') AS name "
                        "FROM jsh_depot_item di LEFT JOIN jsh_material m ON m.id=di.material_id "
                        f"WHERE di.header_id IN ({','.join(id_list)}) AND IFNULL(di.delete_flag,'0')!='1' "
                        "ORDER BY di.id ASC",
                        limit=max(len(id_list) * 10, 100),
                    )["rows"]
                    for gr in grows:
                        hid = str(int(float(gr["header_id"])))
                        nm = str(gr.get("name") or "").strip()
                        if nm:
                            goods_map.setdefault(hid, []).append(nm)
                except Exception:
                    pass
            bills = [{
                "number": str(r.get("number") or ""),
                "date": str(r.get("d") or ""),
                "type": f"{r.get('type') or ''}·{r.get('sub_type') or ''}",
                "party": str(r.get("party") or "—"),
                "goods": ",".join(goods_map.get(str(int(float(r["id"]))), []))[:40] if r.get("id") not in (None, "") else "",
                "total": round(float(r.get("total") or 0), 2),
                "status": _status_label(r.get("status")),
            } for r in rows_raw]
            max_bill = None
            try:
                mb_rows = dbmod._run(
                    "SELECT h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS d, "
                    "h.type, h.sub_type, h.status, IFNULL(s.supplier,'—') AS party, "
                    f"{ledgermod._gross_expr('h')} AS total "
                    "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                    f"WHERE {wsql} ORDER BY ({ledgermod._gross_expr('h')}) DESC, h.id DESC LIMIT 1",
                    limit=1,
                )["rows"]
                if mb_rows:
                    mr = mb_rows[0]
                    max_bill = {
                        "number": str(mr.get("number") or ""),
                        "date": str(mr.get("d") or ""),
                        "type": f"{mr.get('type') or ''}·{mr.get('sub_type') or ''}",
                        "party": str(mr.get("party") or "—"),
                        "total": round(float(mr.get("total") or 0), 2),
                        "status": _status_label(mr.get("status")),
                    }
            except Exception:
                max_bill = None
            tot = real_sum if cnt_rows else round(sum(b["total"] for b in bills), 2)
            total_n = real_count if cnt_rows else len(bills)
            data = {
                "filters": {"party": party, "date": day, "begin_date": begin_date, "end_date": end_date,
                            "sub_type": sub_type, "status": status, "material": material},
                "count": len(bills), "total_count": total_n, "total_amount": tot,
                "return_amount": 0.0, "net_amount": tot, "truncated": total_n > len(bills), "bills": bills,
            }
            if max_bill:
                data["max_bill"] = max_bill
        except Exception:
            data = None
    else:
        try:
            from . import ledger as ledgermod
            data = ledgermod.query_bills(
                party=party, date=day, date_from=begin_date, date_to=end_date,
                material=material, sub_type=sub_type, limit=limit,
            )
            if isinstance(data, dict):
                # 补齐每条单据的人类可读状态标签，并计算全量筛选集内的最大单笔（ABS 口径）
                t = ledgermod.tenant_subquery()
                nums = [str(r.get("number") or "").strip() for r in (data.get("bills") or []) if r.get("number")]
                st_map = {}
                if nums:
                    try:
                        in_sql = ",".join("'" + ledgermod._esc(n) + "'" for n in nums)
                        st_rows = dbmod._run(
                            f"SELECT number, status FROM jsh_depot_head WHERE tenant_id={t} "
                            f"AND IFNULL(delete_flag,'0')!='1' AND number IN ({in_sql})",
                            limit=len(nums),
                        )["rows"]
                        st_map = {str(sr.get("number") or ""): sr.get("status") for sr in st_rows}
                    except Exception:
                        st_map = {}
                for r in (data.get("bills") or []):
                    raw_st = r.get("status") if r.get("status") not in (None, "") else st_map.get(str(r.get("number") or ""), "")
                    r["status"] = _status_label(raw_st)
                try:
                    wheres_mb = [ledgermod._posted_where("h")]
                    if party:
                        wheres_mb.append(f"IFNULL(s.supplier,'') LIKE '%{ledgermod._like_esc(party)}%'")
                    if day:
                        wheres_mb.append(f"DATE_FORMAT(h.oper_time,'%Y-%m-%d')='{ledgermod._esc(day)}'")
                    else:
                        if begin_date:
                            wheres_mb.append(f"h.oper_time >= '{ledgermod._esc(begin_date)} 00:00:00'")
                        if end_date:
                            wheres_mb.append(f"h.oper_time <= '{ledgermod._esc(end_date)} 23:59:59'")
                    if sub_type:
                        wheres_mb.append(f"h.sub_type='{ledgermod._esc(sub_type)}'")
                    if material:
                        mat_like = ledgermod._like_esc(material)
                        wheres_mb.append(
                            "EXISTS (SELECT 1 FROM jsh_depot_item di JOIN jsh_material m ON m.id=di.material_id "
                            "LEFT JOIN jsh_material_extend me ON me.id=di.material_extend_id "
                            "WHERE di.header_id=h.id AND IFNULL(di.delete_flag,'0')!='1' "
                            f"AND (m.name LIKE '%{mat_like}%' OR IFNULL(m.model,'') LIKE '%{mat_like}%' "
                            f"OR IFNULL(me.bar_code,'') LIKE '%{mat_like}%'))"
                        )
                    mb_rows = dbmod._run(
                        "SELECT h.number, DATE_FORMAT(h.oper_time,'%Y-%m-%d') AS d, "
                        "h.type, h.sub_type, h.status, IFNULL(s.supplier,'—') AS party, "
                        f"{ledgermod._gross_expr('h')} AS total "
                        "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                        f"WHERE {' AND '.join(wheres_mb)} ORDER BY ({ledgermod._gross_expr('h')}) DESC, h.id DESC LIMIT 1",
                        limit=1,
                    )["rows"]
                    if mb_rows:
                        mr = mb_rows[0]
                        data["max_bill"] = {
                            "number": str(mr.get("number") or ""),
                            "date": str(mr.get("d") or ""),
                            "type": f"{mr.get('type') or ''}·{mr.get('sub_type') or ''}",
                            "party": str(mr.get("party") or "—"),
                            "total": round(float(mr.get("total") or 0), 2),
                            "status": _status_label(mr.get("status")),
                        }
                except Exception:
                    pass
        except Exception:
            data = None

    if data is None:
        bills = erp.bills(page_size=500)
        hits, matched_ids = [], []
        for b in bills:
            if str(b.get("deleteFlag")) == "1":
                continue
            t = str(b.get("operTime") or "")[:10]
            if day and t != day:
                continue
            if not day:
                if begin_date and t < begin_date:
                    continue
                if end_date and t > end_date:
                    continue
            if sub_type and str(b.get("subType") or "") != sub_type:
                continue
            if status in ("0", "1", "2", "3") and str(b.get("status") or "") != status:
                continue
            if party and erp._norm(party) not in erp._norm(b.get("organName") or ""):
                continue
            goods = str(b.get("materialsList") or "")
            if material and erp._norm(material) not in erp._norm(goods):
                continue
            hits.append({"number": b.get("number"), "time": t,
                         "type": (b.get("type") or "") + "·" + (b.get("subType") or ""),
                         "sub_type": b.get("subType") or "",
                         "party": b.get("organName") or "—",
                         "goods": goods.strip()[:60], "total": float(b.get("totalPrice") or 0),
                         "debt": float(b.get("debt") or 0),
                         "status": _status_label(b.get("status"))})
            matched_ids.append(b.get("id"))
        total_count = len(hits)
        total_amount = round(sum(h["total"] for h in hits), 2)
        max_bill = None
        if hits:
            mh = max(hits, key=lambda h: abs(float(h.get("total") or 0)))
            max_bill = {
                "number": str(mh.get("number") or ""),
                "date": str(mh.get("time") or "")[:10],
                "type": str(mh.get("type") or ""),
                "party": str(mh.get("party") or "—"),
                "total": round(abs(float(mh.get("total") or 0)), 2),
                "status": _status_label(mh.get("status")),
            }
        rows = hits[:limit]
        matched_ids = matched_ids[:limit]
        if status in ("0", "1", "2", "3"):
            rows = [{
                "number": str(h.get("number") or ""),
                "date": str(h.get("time") or "")[:10],
                "type": str(h.get("type") or ""),
                "party": str(h.get("party") or "—"),
                "goods": str(h.get("goods") or "").strip()[:40],
                "total": round(float(h.get("total") or 0), 2),
                "status": _status_label(status),
            } for h in hits[:limit]]
            data = {"filters": {"party": party, "date": day, "status": status, "material": material},
                    "count": len(rows), "total_count": total_count,
                    "total_amount": total_amount,
                    "return_amount": 0.0, "net_amount": total_amount,
                    "truncated": total_count > len(rows), "bills": rows}
            if max_bill:
                data["max_bill"] = max_bill
        else:
            if rows:
                bc2name = {}
                for m in erp.materials():
                    bc = str(m.get("mBarCode") or m.get("barCode") or "")
                    if bc:
                        bc2name[bc] = (str(m.get("name") or ""), str(m.get("unit") or ""))
                details = parallel([lambda i=i: erp._bill_details(i) for i in matched_ids], workers=6)
                for row, drows in zip(rows, details):
                    items = []
                    for dr in (drows or [])[:10]:
                        name, unit = bc2name.get(str(dr.get("barCode") or ""), ("?", ""))
                        try:
                            qty = float(dr.get("operNumber") or 0)
                        except (TypeError, ValueError):
                            qty = 0.0
                        items.append({"name": name, "qty": qty, "unit": unit})
                    row["items"] = items
            sale_amt = round(sum(h["total"] for h in hits if h["sub_type"] in ("销售", "零售")), 2)
            sale_ret = round(sum(h["total"] for h in hits if h["sub_type"] in ("销售退货", "零售退货")), 2)
            buy_amt = round(sum(h["total"] for h in hits if h["sub_type"] == "采购"), 2)
            buy_ret = round(sum(h["total"] for h in hits if h["sub_type"] == "采购退货"), 2)
            for r in rows:
                r.pop("sub_type", None)
            return_amount = round(sale_ret + buy_ret, 2)
            net_amount = round((sale_amt - sale_ret) + (buy_amt - buy_ret), 2)
            data = {"filters": {"party": party, "date": day, "material": material},
                    "count": len(rows), "total_count": total_count,
                    "total_amount": total_amount,
                    "sale_amount": sale_amt, "sale_return_amount": sale_ret,
                    "sale_net_amount": round(sale_amt - sale_ret, 2),
                    "buy_amount": buy_amt, "buy_return_amount": buy_ret,
                    "buy_net_amount": round(buy_amt - buy_ret, 2),
                    "return_amount": return_amount, "net_amount": net_amount,
                    "truncated": total_count > len(rows), "bills": rows}
            if max_bill:
                data["max_bill"] = max_bill

    rows = data.get("bills") or []
    scope = "、".join(x for x in ((party or ""), (day or ""), ("含" + material) if material else "") if x)
    if not rows:
        return data, "没有查到符合条件（%s）的单据。" % (scope or "给定条件")
    lines = "；".join(
        "%s %s %s %s %s %g元(%s)" % (
            r.get("date") or r.get("time") or "",
            r.get("number") or "",
            r["party"],
            str(r.get("goods") or "")[:20],
            r["type"],
            r["total"],
            _status_label(r.get("status")),
        )
        for r in rows[:5]
    )
    total_count = data.get("total_count", len(rows))
    head = "查到 %d 张" % total_count
    if total_count > len(rows):
        head += "（明细只列前 %d 张）" % len(rows)
    ret_amt = data.get("return_amount") or 0
    if ret_amt:
        money_note = ("正向 %g 元、退货 %g 元、净额 %g 元"
                      % (data.get("non_return_amount") or data.get("sale_amount") or data.get("buy_amount") or data.get("total_amount"),
                         ret_amt, data.get("net_amount")))
    else:
        money_note = "合计 %g 元" % (data.get("total_amount") or 0)
    mb = data.get("max_bill")
    mb_note = ""
    if total_count > 1 and isinstance(mb, dict) and mb.get("number"):
        mb_note = " 最大单笔：%s %s %s %g元(%s)。" % (
            mb.get("date") or "", mb.get("number") or "", mb.get("party") or "",
            mb.get("total") or 0, _status_label(mb.get("status")),
        )
    trunc_note = " 如需缩小范围，请加 begin_date/end_date/month 筛选。" if total_count > len(rows) else ""
    return data, "%s，%s：%s。%s%s" % (head, money_note, lines, mb_note, trunc_note)


# --------------------------------------------------------------------------
# supervisor 写路由（ADR-10）：录单/下单需求 → 起草单据草稿。
# 写权限边界在这里划死：本函数绝不写库，只产出「预览 + 逐单确认令牌」；
# 令牌与对话录单共用同一闸门（gate.issue，与草稿内容哈希绑定），真正写入
# 必须由用户在确认卡上确认（/api/commit 校验令牌）——agent 自主性到草稿为止。
# --------------------------------------------------------------------------
DRAFT_TEXT_MAX = 1000   # 用户消息上限（与多单解析口径一致）
DRAFT_ATTACH_TEXT_MAX = 6000   # 带文本附件（PDF/DOCX/TXT）时的合并上限
# 草稿工具只管「新建」：改/删/调整/审核已有数据，以及纯收付款单、调拨单在这里拦下；修订尚未写入的草稿例外。
_DRAFT_DENY = re.compile(
    r"(已有|现存|库存|单据|记录|档案|待审核).{0,6}(改|删|修改|更新|作废|冲销|调整|撤销|红冲|审核|反审核)"
    r"|(改|删|修改|更新|作废|冲销|调整|撤销|红冲|反审核).{0,6}(已有|现存|库存|单据|记录|档案)"
    r"|(一键|批量|全部|所有).{0,4}审核.{0,6}(单|账)?"
)
_PAY_ONLY = re.compile(r"(收款单|付款单|回款|(?:^|[，,。\s])(收|付).{0,10}(货款|欠款|账款|尾款)|结清欠款)")
_PAY_GOODS = re.compile(r"(买|卖|采购|进货|销售|出库|入库|退货|\d+\s*(?:瓶|箱|盒|袋|个|件|包|卷|台|支|根|块|节|斤|克|kg|KG|米|套|桶|罐|条))")
_TRANSFER_PAT = re.compile(r"(调拨|从.{1,10}仓.{0,8}(?:调|转|移).{0,10}仓)")


def _draft_order(args, erp, on_event=None, images=None, previous_draft=None, attachments=None):
    raw_user_text = str(args.get("text") or "").strip()
    text = raw_user_text
    images = [str(x) for x in (args.get("images") or images or [])[:4]]
    attachments = [x for x in (attachments or []) if isinstance(x, dict)]
    selected = None
    has_text_attach = False
    if attachments:
        from . import attachments as attachmod
        selector = args.get("attachment") or args.get("attachment_id") or ""
        selected = attachmod.pick(attachments, selector)
        if selected is None and len(attachments) == 1:
            selected = attachments[0]
        if selected is None:
            names = "、".join("%d.%s" % (i + 1, a.get("name")) for i, a in enumerate(attachments))
            return ({"error": "有多个附件但未指定 attachment",
                     "attachments": [a.get("name") for a in attachments]},
                    "请先说明要处理哪个附件（%s），在 args.attachment 传编号或文件名。" % names)
        if selected.get("error") and selected.get("kind") == "unsupported":
            return ({"error": "附件无法读取：%s" % selected.get("error"), "attachment": selected.get("name")},
                    "附件「%s」无法读取：%s。" % (selected.get("name"), selected.get("error")))
        if selected.get("kind") == "image" and selected.get("data_url"):
            images = [selected["data_url"]]
        if selected.get("kind") == "text" and selected.get("text"):
            has_text_attach = True
            text = (text + "\n\n【附件「%s」的内容】\n%s" % (
                selected.get("name"), selected.get("text")))[:DRAFT_ATTACH_TEXT_MAX]
    if not text and images:
        text = "请把图片中的业务内容整理成单据草稿。"
    if not text:
        return ({"error": "缺少 text 参数（用户的录单原话）"},
                "起草单据需要提供原话或结构化明细（biz+items / bills）。")
    check_text = raw_user_text or text
    if _DRAFT_DENY.search(check_text):
        return ({"refused": "modification_not_supported", "text": check_text},
                "起草工具只能新建单据，不能修改、删除或审核已有数据——请向用户说明。")
    if not previous_draft:
        if _TRANSFER_PAT.search(check_text):
            return ({"unsupported": "transfer", "text": check_text},
                    "对话起草目前仅支持 6 类出入库单（采购/销售/退货/其他出入库），暂不支持仓库调拨单；调拨请在 jshERP 后台「仓库管理 → 调拨出库」操作。")
        if _PAY_ONLY.search(check_text) and not _PAY_GOODS.search(check_text):
            return ({"unsupported": "payment", "text": check_text},
                    "对话起草目前仅支持 6 类出入库单；收款/付款单请前往左侧「录单 → 收付款」页面录入（支持关联欠款单核销）。")
    if not has_text_attach and len(text) > DRAFT_TEXT_MAX:
        return ({"error": "内容过长（%d 字，上限 %d）" % (len(text), DRAFT_TEXT_MAX)},
                "录单内容太长（上限 %d 字），请让用户分次录入。" % DRAFT_TEXT_MAX)
    from . import billcheck as bcmod
    from . import llm as llmmod
    try:
        check = {"ok": True, "skipped": True}
        if selected and selected.get("kind") == "table" and selected.get("table_rows"):
            from . import sheet as sheetmod
            rows = selected["table_rows"]
            mapping = llmmod.map_sheet(selected.get("table_name") or selected.get("name"), sheetmod.grid_desc(rows))
            tr = sheetmod.transform(rows, mapping)
            drafts = [d["draft"] for d in tr.get("drafts") or []]
            meta = {"model": "", "profile": "", "confidence": "medium",
                    "note": "从附件表格识别，请核对行级提示", "problems": [],
                    "bills": [{"confidence": "medium", "note": "", "problems": d.get("problems") or []}
                              for d in tr.get("drafts") or []],
                    "clarify": None, "count": len(drafts)}
            check = bcmod.check_and_patch(drafts, erp, operator=cfgmod.current_username(),
                                          on_event=on_event, meta=meta)
        elif images:
            drafts, meta = llmmod.parse_images(images, text, erp)
            check = bcmod.check_and_patch(drafts, erp, operator=cfgmod.current_username(),
                                          on_event=on_event, meta=meta)
        else:
            parsed = bcmod.parse_and_check(
                text, erp, operator=cfgmod.current_username(), prev_draft=previous_draft,
                on_event=on_event)
            drafts, meta, check = parsed["drafts"], parsed["meta"], parsed["check"]
            if parsed.get("clarify"):
                meta["clarify"] = parsed["clarify"]
            elif parsed.get("clarify_all"):
                meta["clarify"] = {"question": parsed["clarify_all"]}
    except Exception as e:
        return ({"error": "解析失败：%s" % str(e)[:120]}, "单据解析失败：%s" % str(e)[:120])
    if not drafts:
        return ({"parsed": False, "text": text},
                "这段话里没有识别出可起草的单据——请向用户确认要录什么。")
    # 附件随草稿进入同一份哈希与确认卡：入库路径来自 ERP 上传代理
    attach_meta = []
    if selected and selected.get("path"):
        attach_meta = [{"path": selected["path"], "name": selected.get("name") or "附件"}]
        for d in drafts:
            d["file_name"] = selected["path"]
    # RequestFrame 确定性约束强制（文本录单路径同样不可把显式负数擅自改成正数）
    try:
        from .request_frame import RequestFrame, request_scope
        _rf = RequestFrame.from_text(text)
        if _rf.numbers:
            for _d in list(drafts or []):
                _enf = _rf.enforce_action("bill.create", _d)
                if _enf.violations:
                    _v = _enf.violations[0]
                    from .actions.base import make_clarification
                    _clar = make_clarification(
                        "bill.create", "purchase",
                        [{"field": _v.get("field") or "constraint",
                          "label": _v.get("label") or "输入约束",
                          "reason": _v.get("reason") or ""}],
                        question=_v.get("message") or "输入约束冲突，请确认后再起草。",
                        partial_payload={},
                    )
                    return ({"needs_clarification": True, **_clar},
                            str(_clar.get("question") or "输入约束冲突"),
                            {"clarification": _clar})
    except Exception:
        pass
    batch_id = uuid.uuid4().hex[:12]
    bills = draftmod.prepare_bills(drafts, meta, erp, "ai", text, batch_id)
    for b in bills:
        if attach_meta:
            b["attach"] = [dict(a) for a in attach_meta]
    rows = []
    for b in bills:
        d, pv = b["draft"], b["preview"]
        items = []
        for it, pvit in zip(d.get("items") or [], (pv.get("items") or [])):
            items.append({"name": it.get("name"), "qty": it.get("qty"),
                          "unit": it.get("unit"), "price": it.get("price"),
                          "matched": (pvit.get("matched_name") or it.get("name") or "")})
        rows.append({
            "biz": draftmod.BIZ_LABEL.get(d.get("biz"), d.get("biz") or ""),
            "party": d.get("party") or "",
            "depot": d.get("depot") or (pv.get("depot") or {}).get("name") or "",
            "oper_time": d.get("oper_time") or pv.get("oper_time") or "",
            "pay_amount": d.get("pay_amount"),
            "remark": d.get("remark") or "",
            "to_create": pv.get("to_create") or [],
            "items": items,
            "attachments": [a.get("name") for a in attach_meta],
            "total": pv.get("total"),
            "missing_price_lines": sum(1 for x in (pv.get("items") or []) if x.get("price_missing")),
            "warnings": pv.get("warnings") or [],
            "errors": pv.get("errors") or [],
        })
    cl = meta.get("clarify") if isinstance(meta.get("clarify"), dict) else None
    data = {"drafts": len(bills), "bills": rows, "written": False,
            "needs_user_confirm": True}
    if cl:
        data["clarify"] = cl.get("question", "")
    note = ("已起草 %d 张单据草稿（仅预览，未写入系统）：%s。未指定日期的已默认当前时间，"
            "请在确认卡上核对日期与内容后确认写入；有缺失项的草稿请提醒用户补全。" % (
                len(bills),
                "；".join("%s %s %s %d行" % (
                    r["biz"], r["party"] or "？", (r["oper_time"] or "")[:10], len(r["items"]))
                    for r in rows)))
    if cl:
        note = note + "待补信息：" + str(cl.get("question") or "")
    extra = {"batch_id": batch_id, "bills": bills,
             "meta": draftmod.meta_public(meta), "raw_text": text,
             "check": check, "clarify": cl, "attachments": attach_meta}
    return data, note, extra


def _tools(erp, on_event=None, images=None, previous_draft=None, attachments=None):
    """构造 Agent 工具箱；draft_order 是起草能力，不是写入能力。"""
    def bind(fn):
        return lambda args: fn(args, erp)
    from . import retrieve as rmod
    return {
        "stock_query": {"desc": "查某种商品的库存（哪个仓、还剩多少）",
                        "args_hint": '{"material":"商品名","depot":"仓库名，没说就空字符串"}',
                        "run": bind(_stock_query)},
        "low_stock": {"desc": "哪些商品低于安全库存/安全下限/负库存/库存预警（按仓对照安全线，问安全库存预警必用它，不要手写 SQL）", "args_hint": "{}",
                      "run": bind(_low_stock)},
        "today_stats": {"desc": "今天买了多少/卖了多少", "args_hint": "{}",
                        "run": bind(_today_stats)},
        "month_stats": {"desc": "本月采购、销售、差额", "args_hint": "{}",
                        "run": bind(_month_stats)},
        "debts": {"desc": "谁欠我钱、我欠谁钱（应收应付）", "args_hint": "{}",
                  "run": bind(_debts)},
        "account_balance": {"desc": "查资金账户总余额、每个结算账户的实时余额与本月变动（权威账本口径，含期初与全部进销存/收付款流水；问资金余额/账户多少钱必须用它，不要手写 SQL）",
                            "args_hint": "{}",
                            "run": bind(_account_balance)},
        "ops_summary": {"desc": "查待审核单据数、待收款/待付款单据张数及应收应付合计（权威账本口径；问待审核/待收款/待付款张数必须用它，不要用 pay_type='月结' 猜）",
                        "args_hint": "{}",
                        "run": bind(_ops_summary)},
        "recent_bills": {"desc": "最近录了哪些单（最多 6 张，不是全量；问单据总数用 sql_query COUNT）", "args_hint": "{}",
                         "run": bind(_recent_bills)},
        "stock_value": {"desc": "库存里的货总共值多少钱", "args_hint": "{}",
                        "run": bind(_stock_value)},
        "master_count": {"desc": "查系统里有多少个供应商/客户/商品/仓库/账户/单位/分类（一步出准确数，排除停用和软删除）",
                         "args_hint": '{"entity":"供应商|客户|商品|仓库|账户|单位|分类|收支项目"}',
                         "run": bind(_master_count)},
        "search_docs": {"desc": "查操作文档（怎么录单/什么字段必填/术语解释等概念问题）",
                        "args_hint": '{"query":"检索词"}',
                        "run": lambda a: rmod.search_docs(str(a.get("query") or ""))},
        "search_history": {"desc": "搜历史单据（上次/之前跟谁买过什么、某商品进过几次货、原话找单）",
                           "args_hint": '{"query":"检索词，如商品名或往来单位"}',
                           "run": lambda a: rmod.search_history(str(a.get("query") or ""))},
        "query_bills": {"desc": "按往来单位/日期/商品查全部单据总数、正向金额、退货金额、退货净额及明细（DB全量统计不截断；问某客户/供应商一共多少张单、买了多少钱、退货净额必用它，不要自己写多条 SQL）",
                        "args_hint": '{"party":"往来单位，可空","date":"YYYY-MM-DD或今天/昨天，可空","material":"商品名，可空"}',
                        "run": lambda a: _query_bills(a, erp)},
        "procurement_suggest": {"desc": "哪些商品该补货、建议采购多少（按近30天销量/当前库存/安全库存/采购周期确定性计算，数字可复算）",
                                "args_hint": '{"days":"销量统计天数，可空默认30"}',
                                "run": lambda a: _procurement_suggest(a, erp)},
        "sql_query": {"desc": "对 ERP 全库只读 SQL 查询：任意表的清单/数量/明细/汇总/排名/时间区间，专用工具没覆盖的问题一律用它",
                      "args_hint": '{"sql":"单条 SELECT；表结构见上下文；软删除表加 delete_flag 为 0 的条件；大表带 LIMIT"}',
                      "run": lambda a: dbmod.sql_query(a)},
        "db_schema": {"desc": "看某张表的全部字段与取值样本（写 SQL 前不确定字段/枚举值先查它）",
                      "args_hint": '{"table":"表名，如 jsh_supplier"}',
                      "internal": True,
                      "run": lambda a: dbmod.db_schema(a)},
        "draft_order": {"desc": "用户要录单/新建单据/生成草稿时直接调用（已内置多单拆分、历史进价核价与库存校验，无需先查历史或库存；多笔业务请一次传入完整原话，无需分次调用，也不要为同一笔业务重复调用）；有附件时按编号/文件名选择对应文件（只出预览绝不写库）",
                        "args_hint": '{"text":"用户的业务原话（结合会话补全代词）","attachment":"有附件时传编号或文件名；无附件留空"}',
                        "run": lambda a: _draft_order(a, erp, on_event, images,
                                                       previous_draft, attachments)},
    }


def _consolidate_drafts(draft_events):
    """同轮多次调用 draft_order 时收口为唯一草稿卡（同单覆盖、不同单合并并重映射 patch 索引）。"""
    events = [p for p in (draft_events or []) if isinstance(p, dict) and (p.get("bills") or [])]
    if len(events) <= 1:
        return draft_events or []
    entries = []
    for p in events:
        ck = p.get("check") if isinstance(p.get("check"), dict) else {}
        sug_by_i, app_by_i = {}, {}
        for pt in (ck.get("patches_suggested") or []):
            if isinstance(pt, dict):
                sug_by_i.setdefault(int(pt.get("bill_index") or 0), []).append(dict(pt))
        for pt in (ck.get("patches_applied") or []):
            if isinstance(pt, dict):
                app_by_i.setdefault(int(pt.get("bill_index") or 0), []).append(dict(pt))
        for bi, b in enumerate(p.get("bills") or []):
            d = (b.get("draft") or {}) if isinstance(b, dict) else {}
            biz = str(d.get("biz") or "").strip()
            party = str(d.get("party") or "").strip()
            def _safe_q(v):
                try:
                    return float(v or 0)
                except (TypeError, ValueError):
                    return 0.0

            item_sig = tuple(sorted(
                (str(it.get("name") or "").strip(), _safe_q(it.get("qty")))
                for it in (d.get("items") or []) if isinstance(it, dict) and str(it.get("name") or "").strip()
            ))
            oper_day = str(d.get("oper_time") or "")[:10]
            entry = {
                "bill": b,
                "biz": biz,
                "party": party,
                "item_sig": item_sig,
                "oper_day": oper_day,
                "sug": sug_by_i.get(bi, []),
                "app": app_by_i.get(bi, []),
            }
            hit = None
            for idx, ex in enumerate(entries):
                if (ex["biz"] == biz and ex["party"] == party
                        and ex["item_sig"] == item_sig
                        and (not ex["oper_day"] or not oper_day or ex["oper_day"] == oper_day)):
                    hit = idx
                    break
            if hit is not None:
                entries[hit] = entry
            else:
                entries.append(entry)
    merged_bills, patches_sug, patches_app = [], [], []
    for new_i, ent in enumerate(entries):
        merged_bills.append(ent["bill"])
        for pt in ent["sug"]:
            patches_sug.append(dict(pt, bill_index=new_i))
        for pt in ent["app"]:
            patches_app.append(dict(pt, bill_index=new_i))
    risks = "；".join(dict.fromkeys(
        str((p.get("check") or {}).get("risks") or "").strip()
        for p in events if str((p.get("check") or {}).get("risks") or "").strip()
    ))
    raw_text = "；".join(dict.fromkeys(
        str(p.get("raw_text") or "").strip()
        for p in events if str(p.get("raw_text") or "").strip()
    ))
    attachments = []
    seen_att = set()
    for p in events:
        for a in (p.get("attachments") or []):
            k = (a.get("path") or a.get("name")) if isinstance(a, dict) else str(a)
            if k not in seen_att:
                seen_att.add(k)
                attachments.append(a)
    clarify = None
    for p in events:
        if p.get("clarify"):
            clarify = p.get("clarify")
    last = events[-1]
    last_ck = last.get("check") if isinstance(last.get("check"), dict) else {}
    return [{
        "batch_id": last.get("batch_id") or "",
        "bills": merged_bills,
        "meta": last.get("meta") or {},
        "raw_text": raw_text,
        "check": dict(last_ck, patches_suggested=patches_sug, patches_applied=patches_app, risks=risks),
        "clarify": clarify,
        "attachments": attachments,
    }]


# --------------------------------------------------------------------------
# 入口：统一业务 Agent 循环
# --------------------------------------------------------------------------
def _conversation_context(history):
    """有界会话记忆：保留意图与草稿状态，不回放确认令牌或大载荷。

    仅用于 legacy（非 omni）路径；omni 路径的会话历史由 run_agent 以真实多轮消息传给模型。
    """
    rows = []
    for m in (history or [])[-10:]:
        if not isinstance(m, dict):
            continue
        role = "用户" if m.get("role") == "user" else "助手"
        content = str(m.get("content") or "").strip()[:1200]
        if content:
            rows.append("%s：%s" % (role, content))
    return "# 当前会话（供代词、追问和草稿修正使用）\n" + "\n".join(rows) if rows else ""



#: 纯问候（不含任何业务意图）走确定性快路径：不进 LLM、不调工具。
#: 只匹配「整句就是问候」——任何带业务内容的话都不会命中，不会误伤。
_GREETING_RE = re.compile(
    r"^(你好|您好|嗨|哈喽|hi|hello|hey|在吗|在不在|有人吗|早上好|下午好|晚上好|早)"
    r"[！!。.~～、，,呀啊呢吧嘛]*$", re.I)

_GREETING_ANSWER = (
    "你好，我是 Talk2Stock 的 ERP 业务助手。可以直接问我库存、销量、毛利、往来欠款，"
    "也可以说一句话让我起草采购、销售、收付款等单据——草稿要你确认后才会写入。"
)


def _greeting_reply(text):
    """纯问候直接回固定问候语（省掉整轮 LLM 与工具调用）。"""
    if not _GREETING_RE.match(str(text or "").strip()):
        return None
    return {
        "ok": True,
        "answer": _GREETING_ANSWER,
        "steps": [],
        "drafts": [],
        "actions": [],
        "clarifications": [],
        "grounded": True,
        "route": "greeting",
        "tokens": {"prompt": 0, "completion": 0, "estimated": False},
        "meta": {"mode": "greeting", "omni": True},
    }


_VAGUE_RE = re.compile(r"^(?:帮我|帮忙|请)?\s*(?:看看|看下|看一下|看|查一下|查一查|查查|查|来点数据|随便看看)[\s？?。.!！]*$")


def _vague_reply(text):
    """极短无对象请求（如“帮我看看”）直接给澄清选项，避免模型随机猜一个报表。"""
    if not _VAGUE_RE.match(str(text or "").strip()):
        return None
    ans = ("请问你想先看哪方面？可以直接查询：本月经营概览、库存与缺货预警、往来账款、"
           "单据动态，或告诉我想查的商品/客户/单号。")
    clar = {
        "question": ans, "field": "查看方向",
        "options": [
            {"label": "本月经营概览", "value": "本月经营概览"},
            {"label": "库存与缺货预警", "value": "库存与缺货预警"},
            {"label": "往来账款", "value": "往来账款"},
            {"label": "近期单据动态", "value": "近期单据动态"},
        ],
        "allow_custom": True, "multi_select": False, "source": "ask.vague",
    }
    return {
        "ok": True, "answer": ans, "steps": [], "drafts": [], "actions": [],
        "action_slots": [], "clarifications": [clar], "grounded": True,
        "route": "clarify", "tokens": {"prompt": 0, "completion": 0, "estimated": False},
        "meta": {"mode": "clarify", "omni": True},
    }


def ask(text, erp=None, on_event=None, history=None, images=None, previous_draft=None,
        attachments=None, plan_override=None, previous_actions=None, previous_action=None):
    """统一 Agent 入口：模型识别意图、选工具、根据观察继续或修正。

    所有业务请求都经过同一个循环，不再由正则表达式抢占主入口。
    确定性统计仍作为工具复用；草稿与真实写入之间保留人工确认闸门。
    """
    if cfgmod.omni_enabled():
        from . import agents as agentsmod
        return agentsmod.run_omni_ask(
            text, erp=erp, on_event=on_event, history=history,
            images=images, previous_draft=previous_draft, attachments=attachments,
            plan_override=plan_override, previous_actions=previous_actions,
            previous_action=previous_action,
        )
    erp = erp or get_client()
    prof = cfgmod.agent_profile()
    if not prof:
        return {"ok": False, "message": "尚未配置 AI 模型，请先在「设置」里添加。"}
    meta = {"model": prof.get("model", ""), "prompt_version": PROMPT_VERSION}
    draft_events = []

    def _emit(evt):
        if evt.get("type") == "draft":
            draft_events.append(evt.get("payload") or {})
        if on_event:
            try:
                on_event(evt)
            except Exception:
                pass

    from . import agent as agentmod
    images = [x for x in (images or []) if isinstance(x, str) and re.match(r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$", x)][:4]
    previous_draft = previous_draft if isinstance(previous_draft, dict) and previous_draft else None
    attachments = [x for x in (attachments or []) if isinstance(x, dict)][:6]
    attach_note = ""
    if attachments:
        from . import attachments as attachmod
        attach_note = attachmod.context_digest(attachments)
    image_note = "# 本次输入附有单据图片\ndraft_order 工具已能读取本次图片；若用户要录入图片中的业务，直接调用该工具。" if images and not attachments else ""
    context = "\n\n".join(x for x in (_context(erp), _conversation_context(history), attach_note, image_note) if x)
    goal = text + _compound_hints(text)
    out = agentmod.run_agent(goal, _tools(erp, on_event=_emit, images=images,
                                         previous_draft=previous_draft,
                                         attachments=attachments), max_steps=8,
                             context_block=context, on_event=_emit,
                             sticky_context=dbmod.CORE_SQL_CHEATSHEET)
    if not out.get("ok"):
        out["meta"] = meta
        return out
    tools_used = [s["tool"] for s in out.get("steps", []) if s.get("tool") and s.get("ok")]
    obs = out.get("observations") or []
    return {
        "ok": True,
        "tool": tools_used[0] if len(tools_used) == 1 else "agent",
        "answer": out["answer"],
        "data": obs[0] if len(obs) == 1 else obs,
        "route": "agent",
        "grounded": out.get("grounded"),
        "steps": out.get("steps", []),
        "tokens": out.get("tokens", {}),
        "meta": dict(out.get("meta") or {}, **meta),
        "drafts": _consolidate_drafts(draft_events),
    }
