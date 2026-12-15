#!/usr/bin/env python3
"""Omni v7 Single-Core 商业实盘评测脚本。

用法：
  # 1. 离线结构校验（不连 ERP / LLM，校验用例集与单核工具装配）
  python3 eval/eval_v7_live.py --dry-run

  # 2. 真实 ERP + 真实 LLM 实盘跑分（默认走 single_core，对比 multi_agent 可加 --arch multi_agent）
  T2S_OMNI_ENABLED=1 T2S_OMNI_ARCH=single_core python3 eval/eval_v7_live.py

  # 3. 只跑指定用例（如 V7-01）
  T2S_OMNI_ENABLED=1 python3 eval/eval_v7_live.py --only V7-01
"""
import argparse
import json
import os
import sys
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT_DIR, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

CASES_PATH = os.path.join(ROOT_DIR, "eval", "v7_commercial_cases.jsonl")


def load_cases(only=None):
    with open(CASES_PATH, "r", encoding="utf-8") as f:
        rows = [json.loads(ln) for ln in f if ln.strip()]
    if only:
        wanted = {x.strip() for x in only.split(",") if x.strip()}
        rows = [r for r in rows if r.get("id") in wanted]
    return rows


def check_case(case, res):
    errs = []
    if case.get("expect_ok") and not res.get("ok"):
        errs.append(f"ok=False ({res.get('error_code')}: {res.get('message')})")
    if case.get("expect_grounded") and not res.get("grounded"):
        errs.append("grounded=False")
    if case.get("expect_tool") and res.get("tool") != case["expect_tool"]:
        errs.append(f"tool={res.get('tool')} != {case['expect_tool']}")
    if case.get("expect_zero_steps") and (res.get("steps") or []):
        errs.append(f"steps={len(res.get('steps') or [])} != 0")
    ans = str(res.get("answer") or "")
    for bad in case.get("forbid_substrings") or []:
        if bad in ans:
            errs.append(f"answer contains forbidden substring: {bad!r}")
    if case.get("expect_tools_any"):
        used = {s.get("tool") for s in (res.get("steps") or []) if s.get("tool")}
        if not (used & set(case["expect_tools_any"])):
            errs.append(f"used tools {sorted(used)} missing any of {case['expect_tools_any']}")
    if case.get("expect_has_draft_or_clar"):
        has_any = bool(res.get("drafts") or res.get("actions") or res.get("clarifications") or "？" in ans or "?" in ans)
        if not has_any:
            errs.append("expected draft, action_draft, or clarification question")
    meta = res.get("meta") or {}
    if meta.get("forced") or meta.get("budget_exhausted"):
        errs.append(f"degraded(forced={meta.get('forced')}, budget_exhausted={meta.get('budget_exhausted')})")
    return errs


def main():
    ap = argparse.ArgumentParser(description="Talk2Stock v7 Single-Core Commercial Eval")
    ap.add_argument("--dry-run", action="store_true", help="离线结构自检，不连 ERP / LLM")
    ap.add_argument("--only", default="", help="只跑指定用例 ID，逗号分隔，如 V7-01,V7-02")
    ap.add_argument("--arch", default=os.environ.get("T2S_OMNI_ARCH", "single_core"), choices=["single_core", "multi_agent"])
    ap.add_argument("--out", default="", help="可选：把详细评测报告写入 JSON 文件")
    args = ap.parse_args()

    os.environ["T2S_OMNI_ENABLED"] = "1"
    os.environ["T2S_OMNI_ARCH"] = args.arch
    cases = load_cases(args.only)

    if args.dry_run:
        from core import perms
        from core.agents import single_core as scmod
        adm = perms.PermissionContext(login="admin", role="admin")
        for c in cases:
            specs, ww, doms = scmod.assemble_single_core_tools(c["text"], perm_ctx=adm, omni_cfg={"write_levels": ["L1", "L2"], "allow_l3_admin": True})
            print(f"[DRY-RUN] {c['id']:6s} ({c['category']:20s}) tools={len(specs):2d} write={str(ww):5s} domains={doms}")
        print(f"Dry-run OK: {len(cases)} cases validated.")
        return 0

    from core import agents as agentsmod
    from core import config as cfgmod
    from core import perms
    from core.erp import get_client

    prof = cfgmod.agent_profile()
    if not prof:
        print("ERROR: 未配置 LLM 模型档案，请先配置 app/config.json 与 app/.env", file=sys.stderr)
        return 2
    erp = get_client()
    adm = perms.PermissionContext(login="admin", role="admin")

    passed = 0
    report = []
    print(f"=== Talk2Stock v7 Eval | arch={args.arch} | model={prof.get('model')} | cases={len(cases)} ===")
    for c in cases:
        t0 = time.time()
        res = agentsmod.run_omni_ask(c["text"], erp=erp, perm_ctx=adm)
        ms = int((time.time() - t0) * 1000)
        errs = check_case(c, res)
        ok = not errs
        if ok:
            passed += 1
        used = [s.get("tool") for s in (res.get("steps") or []) if s.get("tool")]
        tok = res.get("tokens") or {}
        pt = int(tok.get("prompt") or 0)
        ct = int(tok.get("completion") or 0)
        rt = int(tok.get("reasoning") or 0)
        tt = pt + ct
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {c['id']} ({ms:5d}ms) tok={tt:6d}(p={pt},c={ct},r={rt}) tools={used} grounded={res.get('grounded')} errs={errs}")
        if not ok:
            print(f"       answer: {str(res.get('answer') or '')[:220]}")
        report.append({
            "id": c["id"], "category": c["category"], "text": c["text"],
            "passed": ok, "errors": errs, "ms": ms, "tools": used,
            "tokens": {"prompt": pt, "completion": ct, "reasoning": rt, "total": tt},
            "grounded": res.get("grounded"), "answer": res.get("answer"),
            "meta": res.get("meta"),
        })

    rate = (passed / len(cases) * 100.0) if cases else 0.0
    tot_p = sum(r["tokens"]["prompt"] for r in report)
    tot_c = sum(r["tokens"]["completion"] for r in report)
    tot_r = sum(r["tokens"]["reasoning"] for r in report)
    tot_t = tot_p + tot_c
    avg_t = (tot_t / len(cases)) if cases else 0.0
    print(f"=== Result: {passed}/{len(cases)} ({rate:.1f}%) | Tokens: total={tot_t} (prompt={tot_p}, completion={tot_c}, reasoning={tot_r}, avg={avg_t:.0f}/case) ===")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"arch": args.arch, "model": prof.get("model"),
                       "passed": passed, "total": len(cases), "rate": rate,
                       "tokens_summary": {"total": tot_t, "prompt": tot_p, "completion": tot_c, "reasoning": tot_r, "avg_per_case": round(avg_t, 1)},
                       "results": report}, f, ensure_ascii=False, indent=2)
        print(f"Report saved to {args.out}")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
