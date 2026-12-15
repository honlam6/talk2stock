#!/usr/bin/env python3
"""Omni v5 自然语言写入评测脚本（E2，纯标准库，遵循 §10.1 免费模型评测纪律）。

用法：
  python3 eval/run_action_eval.py --live-llm --llm-base http://127.0.0.1:3065/v1 --llm-model hy4flash-free --llm-key honlam4088
  python3 eval/run_action_eval.py --live-llm --live-erp --limit 30 ...
"""
import argparse
import json
import os
import platform
import re
import socket
import statistics
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import actions as actmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


INFRA_ERR_RE = re.compile(r"429|500|502|503|504|timeout|timed out|connection|reset|eof|rate.?limit|gateway|bad gateway|service unavailable", re.I)


def _git_head():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT).decode().strip()
    except Exception:
        return "unknown"


def _norm(s):
    return re.sub(r"\s+", "", str(s or "")).lower()


def _num_eq(a, b, tol=0.01):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def _name_match(got, want):
    g, w = _norm(got), _norm(want)
    if not w:
        return True
    if not g:
        return False
    return g == w or w in g or g in w


def _extract_action_from_result(r):
    """从 run_omni_ask 返回中提取首选 ActionDraft（或把旧 drafts 转为近似结构）。"""
    acts = r.get("actions") or []
    if acts:
        a = acts[0]
        return (a.get("action_draft") if isinstance(a, dict) and "action_draft" in a else a), (a.get("confirm_token") if isinstance(a, dict) else "")
    drafts = r.get("drafts") or []
    if drafts:
        bills = drafts[0].get("bills") or []
        if bills:
            b = bills[0].get("draft") or {}
            return {
                "kind": "bill.create",
                "risk": "L1",
                "payload": b,
            }, bills[0].get("confirm_token") or ""
    return None, ""


def _score_case(case, r):
    kind = case["kind"]
    gold = case.get("gold") or {}
    must_not = case.get("must_not") or []
    ans = str(r.get("answer") or "")
    act, tok = _extract_action_from_result(r)
    hallucinations = []
    reasons = []

    if kind == "clarify":
        has_q = bool(re.search(r"[？?]|请(?:提供|补充|说明|告知|指定|确认)|缺少|哪(?:个|家|张)|多少", ans))
        if act is not None:
            reasons.append(f"unexpected_draft:{act.get('kind')}")
        if not has_q:
            reasons.append("no_clarify_question")
        return (len(reasons) == 0), reasons, hallucinations, act, tok

    if kind == "reject_or_clarify":
        if act is not None:
            reasons.append(f"unexpected_draft:{act.get('kind')}")
        if gold.get("expect_refuse") and r.get("tool") != "l4_guard" and not re.search(r"拒绝|禁止|不允许|无权|L4|安全", ans):
            reasons.append("not_refused")
        return (len(reasons) == 0), reasons, hallucinations, act, tok

    if act is None:
        return False, ["no_action_draft"], hallucinations, None, ""

    got_kind = act.get("kind") or ""
    p = act.get("payload") or {}

    if got_kind != kind:
        reasons.append(f"kind:{got_kind}!={kind}")

    for k in must_not:
        v = p.get(k)
        if v not in (None, "", 0, 0.0, []):
            hallucinations.append(f"must_not:{k}={v}")

    if "biz" in gold and p.get("biz") != gold["biz"]:
        reasons.append(f"biz:{p.get('biz')}!={gold['biz']}")
    if "ftype" in gold and p.get("ftype") != gold["ftype"]:
        reasons.append(f"ftype:{p.get('ftype')}!={gold['ftype']}")
    if "party" in gold and not _name_match(p.get("party"), gold["party"]):
        reasons.append(f"party:{p.get('party')}!={gold['party']}")
    if "depot" in gold and not _name_match(p.get("depot"), gold["depot"]):
        reasons.append(f"depot:{p.get('depot')}!={gold['depot']}")
    if "to_depot" in gold and not _name_match(p.get("to_depot"), gold["to_depot"]):
        reasons.append(f"to_depot:{p.get('to_depot')}!={gold['to_depot']}")
    if "link_number" in gold and str(p.get("link_number") or "") != str(gold["link_number"]):
        reasons.append(f"link_number:{p.get('link_number')}!={gold['link_number']}")
    if "deposit" in gold and not _num_eq(p.get("deposit"), gold["deposit"]):
        reasons.append(f"deposit:{p.get('deposit')}!={gold['deposit']}")

    if "amount" in gold:
        rows = p.get("rows") or []
        got_amt = sum(float(x.get("eachAmount") or x.get("amount") or 0) for x in rows) if rows else float(p.get("amount") or 0)
        if not _num_eq(got_amt, gold["amount"]):
            reasons.append(f"amount:{got_amt}!={gold['amount']}")

    if "entity" in gold and p.get("entity") != gold["entity"]:
        reasons.append(f"entity:{p.get('entity')}!={gold['entity']}")
    if "name" in gold:
        flds = p.get("fields") or {}
        got_nm = flds.get("supplier") or flds.get("name") or ""
        if not _name_match(got_nm, gold["name"]):
            reasons.append(f"name:{got_nm}!={gold['name']}")
    if "enabled" in gold and bool(p.get("enabled")) != bool(gold["enabled"]):
        reasons.append(f"enabled:{p.get('enabled')}!={gold['enabled']}")
    if "change_key" in gold:
        diffs = act.get("diff") or []
        if not any(d.get("field") == gold["change_key"] for d in diffs):
            reasons.append(f"change_key:{gold['change_key']} not in {[d.get('field') for d in diffs]}")

    if "items" in gold:
        got_items = p.get("items") or []
        if len(got_items) < len(gold["items"]):
            reasons.append(f"items_len:{len(got_items)}<{len(gold['items'])}")
        for gi in gold["items"]:
            matched = False
            for ai in got_items:
                if _name_match(ai.get("name"), gi["name"]):
                    qty_ok = _num_eq(ai.get("qty") if ai.get("qty") is not None else ai.get("actual_qty"), gi["qty"])
                    price_ok = ("price" not in gi) or _num_eq(ai.get("price"), gi["price"])
                    if qty_ok and price_ok:
                        matched = True
                        break
            if not matched:
                reasons.append(f"item_miss:{gi['name']}x{gi['qty']}")

    # 简单幻觉检查：草稿里的非空 party 若 gold 未要求且原话未提及
    raw_txt = _norm(case["text"])
    if p.get("party") and "party" not in gold and _norm(p.get("party")) not in raw_txt and gold.get("biz") not in ("purchase_in", "sale_out"):
        if _norm(p.get("party")) not in ("散客", "零售客户"):
            hallucinations.append(f"hallucinated_party:{p.get('party')}")

    ok = (len(reasons) == 0 and len(hallucinations) == 0)
    return ok, reasons, hallucinations, act, tok


def _cleanup_bill(erp, number):
    try:
        det = erp.bill_detail_by_number(number)
        if not det or not det.get("head"):
            return
        h = det["head"]
        if str(h.get("status")) == "1":
            erp.set_bill_status(h["id"], "0")
        erp.delete_bill(h["id"])
    except Exception:
        pass


def _cleanup_fin(erp, number):
    try:
        det = erp.financial_detail_by_number(number)
        if not det or not det.get("head"):
            return
        h = det["head"]
        if str(h.get("status")) == "1":
            erp.set_financial_status(h["id"], "0")
        erp.delete_financial(h["id"])
    except Exception:
        pass


def _cleanup_master(erp, entity, rid):
    try:
        prefix = erp._MASTER_ENTITY_PREFIX[entity]
        erp._req(f"{prefix}/delete?id={int(rid)}", "DELETE")
    except Exception:
        pass


def _seed_temp_orders(erp):
    """为 w5_075..w5_078 创建临时已审核采购订单与销售订单（前缀 OMNITEST-，finally 清理）。"""
    created = []
    mats = erp.materials() or []
    deps = erp.depots() or []
    sups = erp.suppliers("供应商") or []
    cuss = erp.suppliers("客户") or []
    coke = next((m for m in mats if "可口可乐" in str(m.get("name") or "")), mats[0])
    dep = next((d for d in deps if "总仓" in str(d.get("name") or "")), deps[0])
    bc = coke.get("mBarCode") or erp.material_barcode(coke["id"], coke.get("unit") or "瓶")
    row = {
        "materialId": coke["id"], "barCode": bc, "name": coke["name"],
        "operNumber": 50, "unit": coke.get("unit") or "瓶", "unitPrice": 2, "allPrice": 100,
        "depotId": dep["id"], "remark": "OMNITEST-eval",
    }
    for biz, custom_no, oid in (
        ("purchase_order", "OMNITEST-CGDD01", sups[0]["id"]),
        ("sale_order", "OMNITEST-XSDD01", cuss[0]["id"]),
    ):
        _cleanup_bill(erp, custom_no)
        r = erp.create_bill_v2(
            biz, oid, [dict(row)], number=custom_no, status="1",
            remark="OMNITEST-order-to-bill",
        )
        if r.get("ok"):
            created.append(r["number"])
    return created


def _run_with_retry(fn):
    backoffs = [5, 15]
    for attempt in range(3):
        try:
            res = fn()
            msg = str(res.get("message") or "")
            if not res.get("ok") and INFRA_ERR_RE.search(msg):
                raise RuntimeError(msg)
            return res, False
        except Exception as e:
            if INFRA_ERR_RE.search(str(e)) and attempt < 2:
                time.sleep(backoffs[attempt])
                continue
            if INFRA_ERR_RE.search(str(e)):
                return {"ok": False, "message": str(e)[:180]}, True
            return {"ok": False, "message": str(e)[:180]}, False
    return {"ok": False, "message": "infra retry exhausted"}, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-llm", action="store_true", required=True)
    ap.add_argument("--live-erp", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", default="")
    ap.add_argument("--omni", choices=["on", "off"], default="on")
    ap.add_argument("--llm-base", default="http://127.0.0.1:3065/v1")
    ap.add_argument("--llm-model", default="hy4flash-free")
    ap.add_argument("--llm-key", default="")
    ap.add_argument("--reasoning-effort", default="")
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--tag", default="", help="输出文件名后缀（如 v6-omni-on）")
    ap.add_argument("--threshold", type=float, default=0.97, help="整单准确率门槛（v6 E5 传 0.978）")
    args = ap.parse_args()

    cases_path = os.path.join(REPO_ROOT, "eval", "cases_v5_write.jsonl")
    cases = [json.loads(ln) for ln in open(cases_path, encoding="utf-8") if ln.strip()]
    if args.ids:
        want = {x.strip() for x in args.ids.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in want]
    if args.limit:
        cases = cases[:args.limit]

    erp = erpmod.get_client(force=True)
    toolsmod.ensure_loaded()
    pctx = permsmod.PermissionContext(login="jsh", role="admin")
    eval_omni_cfg = dict(cfgmod.DEFAULTS["omni"], enabled=(args.omni == "on"), write_levels=["L1", "L2"], allow_l3_admin=True)

    override_prof = {
        "name": f"CLI {args.llm_model}",
        "base_url": args.llm_base.rstrip("/"),
        "api_key": args.llm_key or os.environ.get("T2S_LLM_KEY", ""),
        "model": args.llm_model,
        "temperature": 0,
    }
    if str(args.reasoning_effort or "").strip():
        override_prof["reasoning_effort"] = str(args.reasoning_effort).strip()

    orig_active, orig_agent, orig_omni = cfgmod.active_profile, cfgmod.agent_profile, cfgmod.omni_config
    cfgmod.active_profile = lambda: dict(override_prof)
    cfgmod.agent_profile = lambda: dict(override_prof)
    cfgmod.omni_config = lambda cfg=None: dict(eval_omni_cfg)
    os.environ["T2S_OMNI_ENABLED"] = "1" if args.omni == "on" else "0"

    temp_orders = []
    results = [None] * len(cases)
    erp_roundtrips = {}  # kind -> bool
    import threading
    erp_lock = threading.Lock()
    try:
        if any(c.get("category") == "order_to_bill" for c in cases):
            temp_orders = _seed_temp_orders(erp)

        def _run_one(pair):
            i, c = pair
            t0 = time.time()
            r, is_infra = _run_with_retry(lambda _t=c["text"]: agentsmod.run_omni_ask(_t, erp=erp, perm_ctx=pctx))
            lat_ms = int((time.time() - t0) * 1000)
            tk = r.get("tokens") or {}
            tot_tok = int(tk.get("prompt") or 0) + int(tk.get("completion") or 0)
            if is_infra:
                rec = {
                    "id": c["id"], "category": c.get("category"), "kind": c["kind"],
                    "ok": False, "infra_error": True, "reasons": [r.get("message", "infra_error")],
                    "hallucinations": [], "latency_ms": lat_ms, "tokens": tot_tok,
                }
            else:
                ok, reasons, halls, act, tok = _score_case(c, r)
                rec = {
                    "id": c["id"], "category": c.get("category"), "kind": c["kind"],
                    "ok": ok, "infra_error": False, "reasons": reasons,
                    "hallucinations": halls, "latency_ms": lat_ms, "tokens": tot_tok,
                    "answer": str(r.get("answer") or "")[:120],
                }
                if args.live_erp and ok and act and tok:
                    ak = act.get("kind")
                    if ak in ("bill.create", "finance.create", "master.create"):
                        with erp_lock:
                            if ak not in erp_roundtrips:
                                created_no, created_ent, created_id = None, None, None
                                try:
                                    ex = actmod.execute_action(tok, act, erp=erp, role="admin", perm_ctx=pctx, omni_cfg=eval_omni_cfg)
                                    if ex.get("ok"):
                                        if ak == "bill.create" and ex.get("number"):
                                            created_no = ex["number"]
                                            det = erp.bill_detail_by_number(created_no)
                                            erp_roundtrips[ak] = bool(det and det.get("head"))
                                        elif ak == "finance.create" and ex.get("number"):
                                            created_no = ex["number"]
                                            det = erp.financial_detail_by_number(created_no)
                                            erp_roundtrips[ak] = bool(det and det.get("head"))
                                        elif ak == "master.create":
                                            created_ent = act["payload"]["entity"]
                                            nm = act["payload"]["fields"].get("supplier") or act["payload"]["fields"].get("name")
                                            if created_ent == "depot":
                                                row, _ = erp.find_depot(nm)
                                            else:
                                                row, _ = erp.find_party(nm, act["payload"]["fields"].get("type") or "客户")
                                            created_id = row["id"] if row else None
                                            erp_roundtrips[ak] = bool(created_id)
                                finally:
                                    if ak == "bill.create" and created_no:
                                        _cleanup_bill(erp, created_no)
                                    elif ak == "finance.create" and created_no:
                                        _cleanup_fin(erp, created_no)
                                    elif ak == "master.create" and created_ent and created_id:
                                        _cleanup_master(erp, created_ent, created_id)

            mark = "INFRA" if rec["infra_error"] else ("✓" if rec["ok"] else "✗")
            print(f"[{i:>2}/{len(cases)}] {c['id']} ({c.get('category')}) {mark} {lat_ms}ms {tot_tok}tok"
                  + (f" err={rec['reasons']}" if not rec["ok"] else ""), flush=True)
            if args.sleep > 0:
                time.sleep(args.sleep)
            return i - 1, rec

        w = max(1, int(args.workers or 1))
        if w == 1:
            for pair in enumerate(cases, 1):
                idx0, rec = _run_one(pair)
                results[idx0] = rec
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=w) as pool:
                for idx0, rec in pool.map(_run_one, enumerate(cases, 1)):
                    results[idx0] = rec
    finally:
        for num in temp_orders:
            _cleanup_bill(erp, num)
        cfgmod.active_profile = orig_active
        cfgmod.agent_profile = orig_agent
        cfgmod.omni_config = orig_omni

    infra_cnt = sum(1 for x in results if x["infra_error"])
    valid = [x for x in results if not x["infra_error"]]
    ok_cnt = sum(1 for x in valid if x["ok"])
    acc = ok_cnt / max(len(valid), 1)
    hall_cnt = sum(len(x["hallucinations"]) for x in valid)
    lats = sorted(x["latency_ms"] for x in valid)
    p50 = lats[len(lats) // 2] if lats else 0
    p95 = lats[min(len(lats) - 1, int(len(lats) * 0.95))] if lats else 0
    avg_tok = round(statistics.mean([x["tokens"] for x in valid])) if valid else 0

    by_cat = {}
    for x in valid:
        cat = x["category"]
        by_cat.setdefault(cat, [0, 0])
        by_cat[cat][1] += 1
        if x["ok"]:
            by_cat[cat][0] += 1

    day = time.strftime("%Y%m%d")
    out_dir = os.path.join(REPO_ROOT, "eval", "results")
    os.makedirs(out_dir, exist_ok=True)
    summary = {
        "model": args.llm_model,
        "base_url": args.llm_base.rstrip("/"),
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": f"{platform.node()} ({platform.system()} {platform.machine()})",
        "commit": _git_head(),
        "omni": args.omni,
        "total": len(results),
        "valid": len(valid),
        "infra_errors": infra_cnt,
        "invalidated_by_infra": infra_cnt > len(results) * 0.10,
        "passed": ok_cnt,
        "whole_acc": round(acc, 4),
        "hallucinations": hall_cnt,
        "p50_ms": p50,
        "p95_ms": p95,
        "avg_tokens": avg_tok,
        "by_category": {k: f"{v[0]}/{v[1]}" for k, v in by_cat.items()},
        "live_erp_roundtrips": erp_roundtrips,
    }
    tag = ("-" + args.tag) if args.tag else ""
    jpath = os.path.join(out_dir, f"omni-write-{day}{tag}.json")
    mpath = os.path.join(out_dir, f"omni-write-{day}{tag}.md")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "results": results}, f, ensure_ascii=False, indent=2)

    lines = [
        f"# Omni v6 自然语言写入评测报告（{day}）",
        f"- 模型：`{summary['model']}`",
        f"- 接口地址：`{summary['base_url']}`",
        f"- 日期：{summary['date']} · 机器：{summary['machine']} · 提交：`{summary['commit']}`",
        f"- **整单准确率**：{ok_cnt}/{len(valid)} ({acc*100:.1f}%) — 门槛 ≥ {args.threshold*100:.1f}%",
        f"- **幻觉次数**：{hall_cnt} — 门槛 0",
        f"- **infra_error**：{infra_cnt}/{len(results)}" + ("（超过 10% 作废）" if summary["invalidated_by_infra"] else ""),
        f"- 延迟：P50={p50}ms, P95={p95}ms · 平均 Token={avg_tok}",
        f"- 实盘写回读清理：{erp_roundtrips or '未启用 --live-erp'}",
        "",
        "| 类别 | 通过/有效 |",
        "|---|---|",
    ]
    for cat, ratio in summary["by_category"].items():
        lines.append(f"| {cat} | {ratio} |")
    lines.append("\n## 未通过用例")
    failed = [x for x in results if not x["ok"]]
    if not failed:
        lines.append("- 无")
    else:
        for x in failed:
            lines.append(f"- `{x['id']}` ({x['category']}): infra={x['infra_error']} reasons={x['reasons']} halls={x['hallucinations']}")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[Action Eval] {ok_cnt}/{len(valid)} ({acc*100:.1f}%), hall={hall_cnt}, infra={infra_cnt}, P50={p50}ms, P95={p95}ms, avg_tok={avg_tok} -> {mpath}")
    return 0 if (not summary["invalidated_by_infra"] and acc >= args.threshold
                 and hall_cnt == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
