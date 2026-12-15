#!/usr/bin/env python3
"""Omni v5 跨域复合任务实盘评测脚本（E4）。"""
import argparse
import collections
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agents as agentsmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402

INFRA_ERR_RE = re.compile(r"429|500|502|503|504|timeout|timed out|connection|reset|eof|rate.?limit|gateway", re.I)


def _git_head():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT).decode().strip()
    except Exception:
        return "unknown"


def _run_with_retry(fn):
    for attempt, wait in enumerate((5, 15, 0)):
        try:
            res = fn()
            msg = str(res.get("message") or "")
            if not res.get("ok") and INFRA_ERR_RE.search(msg):
                raise RuntimeError(msg)
            return res, False
        except Exception as e:
            if INFRA_ERR_RE.search(str(e)) and attempt < 2:
                time.sleep(wait)
                continue
            return {"ok": False, "message": str(e)[:180]}, bool(INFRA_ERR_RE.search(str(e)))
    return {"ok": False, "message": "infra_error"}, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-llm", action="store_true", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--cases", default="eval/fixtures/multi_domain_v5_legacy.jsonl",
                    help="跨域用例 JSONL（默认旧集留档；v6 新集传 eval/multi_domain_cases_v6.jsonl）")
    ap.add_argument("--tag", default="", help="输出文件名后缀（如 v6-new / v6-legacy / v5-baseline）")
    ap.add_argument("--threshold", type=float, default=0.90, help="通过率门槛（默认 0.90；旧集 1.0 / 新集 0.933）")
    ap.add_argument("--llm-base", default="http://127.0.0.1:3065/v1")
    ap.add_argument("--llm-model", default="hy4flash-free")
    ap.add_argument("--llm-key", default="")
    ap.add_argument("--reasoning-effort", default="", help="可选显式覆盖档案推理强度（默认留空以使用 omni_config 角色默认值）")
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--workers", type=int, default=1)
    args = ap.parse_args()

    path = args.cases if os.path.isabs(args.cases) else os.path.join(REPO_ROOT, args.cases)
    cases = [json.loads(ln) for ln in open(path, encoding="utf-8")
             if ln.strip() and not ln.strip().startswith('{"_comment"')]
    if args.limit:
        cases = cases[:args.limit]

    erp = erpmod.get_client(force=True)
    toolsmod.ensure_loaded()
    pctx = permsmod.PermissionContext(login="jsh", role="admin")
    eval_omni_cfg = dict(cfgmod.DEFAULTS["omni"], enabled=True, write_levels=["L1", "L2"], allow_l3_admin=True, planner="llm")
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
    os.environ["T2S_OMNI_ENABLED"] = "1"

    results = [None] * len(cases)
    try:
        def _run_one(pair):
            i, c = pair
            t0 = time.time()
            r, is_infra = _run_with_retry(lambda _t=c["text"]: agentsmod.run_omni_ask(_t, erp=erp, perm_ctx=pctx))
            lat_ms = int((time.time() - t0) * 1000)
            tk = r.get("tokens") or {}
            tot_tok = int(tk.get("prompt") or 0) + int(tk.get("completion") or 0)
            if is_infra:
                rec = {"id": c["id"], "ok": False, "infra_error": True, "latency_ms": lat_ms, "tokens": tot_tok, "dup_drafts": 0}
                print(f"[{i:>2}/{len(cases)}] {c['id']} INFRA {lat_ms}ms", flush=True)
            else:
                plan = r.get("plan") or {}
                plan_doms = set(plan.get("domains") or [])
                exp_doms = set(c.get("expect_domains") or [])
                dom_ok = exp_doms.issubset(plan_doms)

                got_actions = []
                for a in (r.get("actions") or []):
                    ad = a.get("action_draft") if isinstance(a, dict) and "action_draft" in a else a
                    if isinstance(ad, dict) and ad.get("kind"):
                        got_actions.append(ad["kind"])
                for d in (r.get("drafts") or []):
                    for _b in (d.get("bills") or []):
                        got_actions.append("bill.create")
                exp_actions = list(c.get("expect_actions") or [])
                act_ok = collections.Counter(got_actions) == collections.Counter(exp_actions)

                grounded = bool(r.get("grounded", True))
                ans = str(r.get("answer") or "")
                kw_ok = True
                if c.get("expect_contains_any"):
                    kw_ok = any(k in ans for k in c["expect_contains_any"])

                dup_drafts = sum(1 for w in (r.get("warnings") or []) if "重复" in w)
                plan_src = str(plan.get("source") or (r.get("meta") or {}).get("plan_source") or "")
                negative_ok = True
                skipped = bool(any(s.get("skipped") for s in (r.get("steps") or []))
                               or "跳过" in ans or "无需" in ans or "条件不满足" in ans)
                if c.get("negative") or c.get("expect_skipped"):
                    negative_ok = (not got_actions) and skipped
                ok = bool(r.get("ok")) and dom_ok and act_ok and grounded and kw_ok and negative_ok
                rec = {
                    "id": c["id"], "ok": ok, "infra_error": False,
                    "dom_ok": dom_ok, "act_ok": act_ok, "grounded": grounded, "kw_ok": kw_ok,
                    "negative": bool(c.get("negative")), "negative_ok": negative_ok,
                    "skipped": skipped,
                    "plan_domains": sorted(plan_doms), "plan_source": plan_src,
                    "got_actions": got_actions, "expect_actions": exp_actions,
                    "dup_drafts": dup_drafts, "latency_ms": lat_ms, "tokens": tot_tok,
                    "answer": ans[:120],
                }
                mark = "✓" if ok else "✗"
                print(f"[{i:>2}/{len(cases)}] {c['id']} {mark} src={plan_src} dom={dom_ok} act={act_ok} gr={grounded} {lat_ms}ms {tot_tok}tok", flush=True)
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
        cfgmod.active_profile = orig_active
        cfgmod.agent_profile = orig_agent
        cfgmod.omni_config = orig_omni

    infra_cnt = sum(1 for x in results if x["infra_error"])
    valid = [x for x in results if not x["infra_error"]]
    ok_cnt = sum(1 for x in valid if x["ok"])
    acc = ok_cnt / max(len(valid), 1)
    dup_total = sum(x.get("dup_drafts", 0) for x in valid)
    fb_cnt = sum(1 for x in valid if x.get("plan_source") == "keyword_fallback")
    lats = sorted(x["latency_ms"] for x in valid)
    p50 = lats[len(lats) // 2] if lats else 0
    p95 = lats[min(len(lats) - 1, int(len(lats) * 0.95))] if lats else 0
    avg_tok = round(statistics.mean([x["tokens"] for x in valid])) if valid else 0

    day = time.strftime("%Y%m%d")
    out_dir = os.path.join(REPO_ROOT, "eval", "results")
    os.makedirs(out_dir, exist_ok=True)
    summary = {
        "model": args.llm_model, "base_url": args.llm_base.rstrip("/"),
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": f"{platform.node()} ({platform.system()} {platform.machine()})",
        "commit": _git_head(),
        "total": len(results), "valid": len(valid), "infra_errors": infra_cnt,
        "invalidated_by_infra": infra_cnt > len(results) * 0.10,
        "passed": ok_cnt, "pass_rate": round(acc, 4),
        "duplicate_drafts": dup_total,
        "planner_fallback_count": fb_cnt,
        "planner_fallback_rate": round(fb_cnt / max(len(valid), 1), 4),
        "p50_ms": p50, "p95_ms": p95, "avg_tokens": avg_tok,
        "cases": os.path.relpath(path, REPO_ROOT),
        "threshold": args.threshold,
        "negative_cases": sum(1 for c in cases if c.get("negative")),
        "negative_skipped": sum(1 for x in valid if x.get("negative") and x.get("negative_ok")),
    }
    tag = ("-" + args.tag) if args.tag else ""
    jpath = os.path.join(out_dir, f"omni-multi-{day}{tag}.json")
    mpath = os.path.join(out_dir, f"omni-multi-{day}{tag}.md")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "results": results}, f, ensure_ascii=False, indent=2)

    lines = [
        f"# Omni v5 跨域复合任务实盘评测报告（{day}）",
        f"- 模型：`{summary['model']}` · 接口：`{summary['base_url']}`",
        f"- 日期：{summary['date']} · 机器：{summary['machine']} · 提交：`{summary['commit']}`",
        f"- **跨域通过率（E4）**：{ok_cnt}/{len(valid)} ({acc*100:.1f}%) — 门槛 ≥ {args.threshold*100:.1f}%",
        f"- **用例集**：`{summary['cases']}`（条件阴性 {summary['negative_cases']} 条，跳过 {summary['negative_skipped']} 条）",
        f"- **重复草稿数**：{dup_total} — 目标 0",
        f"- **规划器回落率**：{fb_cnt}/{len(valid)} ({summary['planner_fallback_rate']*100:.1f}%)",
        f"- **infra_error**：{infra_cnt}/{len(results)}",
        f"- 延迟：P50={p50}ms, P95={p95}ms · 平均 Token={avg_tok}",
        "",
        "## 未通过用例",
    ]
    failed = [x for x in results if not x["ok"]]
    if not failed:
        lines.append("- 无")
    else:
        for x in failed:
            lines.append(f"- `{x['id']}`: dom={x.get('dom_ok')}({x.get('plan_domains')}) act={x.get('act_ok')}({x.get('got_actions')} vs {x.get('expect_actions')}) gr={x.get('grounded')} kw={x.get('kw_ok')} neg={x.get('negative_ok')} skipped={x.get('skipped')}")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[Multi Eval] cases={os.path.basename(path)} pass={ok_cnt}/{len(valid)} ({acc*100:.1f}%), dup_drafts={dup_total}, fb={fb_cnt}, P50={p50}ms, P95={p95}ms, avg_tok={avg_tok} -> {mpath}")
    return 0 if (not summary["invalidated_by_infra"] and acc >= args.threshold) else 1


if __name__ == "__main__":
    sys.exit(main())
