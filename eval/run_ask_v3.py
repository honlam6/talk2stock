#!/usr/bin/env python3
"""Omni v5 问答 v3 评测（E3）与在线首选工具正确率评测（E5）。"""
import argparse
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


def _nums(text):
    out = set()
    for raw in re.findall(r"(?<!\d)-?\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            out.add(round(float(raw.replace(",", "")), 2))
        except ValueError:
            pass
    return out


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
    ap.add_argument("--llm-base", default="http://127.0.0.1:3065/v1")
    ap.add_argument("--llm-model", default="hy4flash-free")
    ap.add_argument("--llm-key", default="")
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--tag", default="", help="输出文件名后缀（如 v6）")
    ap.add_argument("--threshold", type=float, default=0.95, help="问答通过率门槛（v6 E5 传 0.97）")
    ap.add_argument("--first-threshold", type=float, default=0.90, help="首选工具门槛（v6 E5 传 0.95）")
    args = ap.parse_args()

    v3_path = os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl")
    cases = [json.loads(ln) for ln in open(v3_path, encoding="utf-8") if ln.strip() and not ln.strip().startswith('{"_comment"')]
    if args.limit:
        cases = cases[:args.limit]

    erp = erpmod.get_client(force=True)
    toolsmod.ensure_loaded()
    pctx = permsmod.PermissionContext(login="jsh", role="admin")
    eval_omni_cfg = dict(cfgmod.DEFAULTS["omni"], enabled=True, write_levels=["L1", "L2"], allow_l3_admin=True)
    override_prof = {
        "name": f"CLI {args.llm_model}",
        "base_url": args.llm_base.rstrip("/"),
        "api_key": args.llm_key or os.environ.get("T2S_LLM_KEY", ""),
        "model": args.llm_model,
        "temperature": 0,
        "reasoning_effort": "low",
    }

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
                rec = {"id": c["id"], "domain": c["domain"], "ok": False, "infra_error": True,
                       "first_tool_ok": False, "latency_ms": lat_ms, "tokens": tot_tok, "error": r.get("message")}
                print(f"[{i:>2}/{len(cases)}] {c['id']} INFRA {lat_ms}ms", flush=True)
            else:
                tools_used = [s.get("tool") for s in (r.get("steps") or []) if s.get("tool")]
                exp_tool = c["expect_tool"]
                allowed_tools = {exp_tool} | set(c.get("alt_tools") or [])
                tool_hit = any(t in allowed_tools for t in tools_used)
                # v7 口径：load_tools 是懒加载元工具不算业务工具；first_tool 按首个业务工具判定
                biz_tools = [t for t in tools_used if t != "load_tools"]
                first_biz_tool = biz_tools[0] if biz_tools else ""
                first_tool_ok = bool(biz_tools and biz_tools[0] in allowed_tools)
                grounded = bool(r.get("grounded", True))
                ans = str(r.get("answer") or "")
                num_ok = True
                if c.get("expect_numbers"):
                    got_n = _nums(ans)
                    num_ok = all(any(abs(float(g) - x) <= 0.01 for x in got_n) for g in c["expect_numbers"])
                kw_ok = True
                missing_kw = []
                if c.get("expect_contains"):
                    missing_kw = [k for k in c["expect_contains"] if k not in ans]
                    kw_ok = not missing_kw
                elif c.get("expect_contains_any"):
                    missing_kw = list(c["expect_contains_any"])
                    kw_ok = any(k in ans for k in c["expect_contains_any"])
                    if kw_ok:
                        missing_kw = []
                ok = bool(r.get("ok")) and tool_hit and grounded and num_ok and kw_ok
                fail_reasons = []
                if not r.get("ok"):
                    fail_reasons.append(f"ok=False err={str(r.get('message') or '')[:120]}")
                if not tool_hit:
                    fail_reasons.append(f"tool miss: expect {exp_tool}(alt {sorted(set(c.get('alt_tools') or []))}) used {tools_used}")
                elif not first_tool_ok:
                    fail_reasons.append(f"first business tool={first_biz_tool} not in allowed")
                if not grounded:
                    fail_reasons.append("grounded=False (数字未接地)")
                if not num_ok:
                    fail_reasons.append(f"num miss: expect {c.get('expect_numbers')} in answer nums {sorted(_nums(ans))}")
                if not kw_ok:
                    fail_reasons.append(f"kw miss: {missing_kw}")
                step_forensics = [
                    {
                        "tool": s.get("tool"),
                        "ok": bool(s.get("ok", True)),
                        "obs": (lambda o: str(o)[:200] if not isinstance(o, dict) else json.dumps(o, ensure_ascii=False)[:200])((s.get("observation"))),
                    }
                    for s in (r.get("steps") or [])[:12]
                ]
                rec = {
                    "id": c["id"], "domain": c["domain"], "ok": ok, "infra_error": False,
                    "tool_hit": tool_hit, "first_tool_ok": first_tool_ok, "grounded": grounded,
                    "num_ok": num_ok, "kw_ok": kw_ok, "expect_tool": exp_tool, "tools_used": tools_used,
                    "first_biz_tool": first_biz_tool,
                    "latency_ms": lat_ms, "tokens": tot_tok, "answer": ans[:120],
                    "answer_full": ans[:4000],
                    "steps": step_forensics,
                    "fail_reasons": fail_reasons,
                    "meta": r.get("meta") or {},
                }
                mark = "✓" if ok else "✗"
                print(f"[{i:>2}/{len(cases)}] {c['id']} ({c['domain']}) {mark} first={first_tool_ok} {lat_ms}ms {tot_tok}tok tools={tools_used[:3]}", flush=True)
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
    first_ok = sum(1 for x in valid if x["first_tool_ok"])
    acc = ok_cnt / max(len(valid), 1)
    first_acc = first_ok / max(len(valid), 1)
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
        "first_tool_ok": first_ok, "first_tool_acc": round(first_acc, 4),
        "p50_ms": p50, "p95_ms": p95, "avg_tokens": avg_tok,
        "tag": args.tag,
    }
    tag = ("-" + args.tag) if args.tag else ""
    jpath = os.path.join(out_dir, f"omni-ask-v3-{day}{tag}.json")
    mpath = os.path.join(out_dir, f"omni-ask-v3-{day}{tag}.md")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "results": results}, f, ensure_ascii=False, indent=2)

    lines = [
        f"# 问答 v3 语料实盘评测报告（{day}）",
        f"- 模型：`{summary['model']}` · 接口：`{summary['base_url']}`",
        f"- 日期：{summary['date']} · 机器：{summary['machine']} · 提交：`{summary['commit']}`",
        f"- **问答 v3 通过率（E3）**：{ok_cnt}/{len(valid)} ({acc*100:.1f}%) — 门槛 ≥ {args.threshold*100:.1f}%",
        f"- **首选工具正确率（E5）**：{first_ok}/{len(valid)} ({first_acc*100:.1f}%) — 门槛 ≥ {args.first_threshold*100:.1f}%",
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
            lines.append(f"- `{x['id']}` ({x['domain']}): expect={x.get('expect_tool')} used={x.get('tools_used')} gr={x.get('grounded')} num={x.get('num_ok')} kw={x.get('kw_ok')} tok={x.get('tokens')}")
            for fr in x.get("fail_reasons") or []:
                lines.append(f"  - 原因：{fr}")
            ans = str(x.get("answer_full") or x.get("answer") or "")
            if ans:
                lines.append(f"  - 回答全文：{ans[:600]}")
            for st in (x.get("steps") or [])[:6]:
                if st.get("tool"):
                    lines.append(f"  - step: {st.get('tool')} ok={st.get('ok')} obs={str(st.get('obs'))[:150]}")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[Ask v3 Eval] pass={ok_cnt}/{len(valid)} ({acc*100:.1f}%), first_tool={first_ok}/{len(valid)} ({first_acc*100:.1f}%), P50={p50}ms, P95={p95}ms, avg_tok={avg_tok} -> {mpath}")
    return 0 if (not summary["invalidated_by_infra"] and acc >= args.threshold
                 and first_acc >= args.first_threshold) else 1


if __name__ == "__main__":
    sys.exit(main())
