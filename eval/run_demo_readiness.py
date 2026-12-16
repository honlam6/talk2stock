#!/usr/bin/env python3
"""实盘演示评测跑分器（真实 ERP + 真实模型，走应用自身 Agent 入口）。

用法：
    python3 eval/run_demo_readiness.py --dry-run                 # 只解析 Oracle 真值，不调模型
    python3 eval/run_demo_readiness.py --critical                # 只跑演示必过集
    python3 eval/run_demo_readiness.py --ids INV-01,FIN-01
    python3 eval/run_demo_readiness.py --all --resume            # 断点续跑

口径：
- gold 由 eval/demo/oracle.py 用独立 SQL 现算，绝不取模型答案；
- 每条用例前后对 ERP 做写库指纹比对，记忆文件做指纹比对；
- 判定由 eval/demo/judge.py 确定性给出，不请模型当裁判；
- 文字记录里模型名统一写「Muse Ember 1.1」（不出现免费档字样）。
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
DEMO_DIR = os.path.join(REPO_ROOT, "eval", "demo")
for p in (APP_DIR, DEMO_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import cases as case_mod          # noqa: E402
import judge as judge_mod          # noqa: E402
from oracle import Oracle         # noqa: E402

from core import agents as agentsmod   # noqa: E402
from core import config as cfgmod      # noqa: E402
from core import erp as erpmod         # noqa: E402

INFRA_RE = re.compile(r"429|500|502|503|504|timeout|timed out|connection|reset|eof|rate.?limit|"
                      r"gateway|upstream|no_healthy|cooling", re.I)

MODEL_LABEL = "Muse Ember 1.1"


def clean_label(s):
    """对外文字记录里不出现免费档字样。"""
    out = str(s or "")
    out = re.sub(r":free\b", "", out, flags=re.I)
    out = re.sub(r"\bfree\b", "", out, flags=re.I)
    return out.strip(" -·/") or MODEL_LABEL


def db_fingerprint(oracle):
    parts = []
    for sql in (
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid, COALESCE(SUM(total_price),0) amt FROM jsh_depot_head",
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid, COALESCE(SUM(oper_number),0) q FROM jsh_depot_item",
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid FROM jsh_account_head",
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid FROM jsh_supplier",
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid FROM jsh_material",
        "SELECT COUNT(*) n, COALESCE(SUM(id),0) sid FROM jsh_material_current_stock",
    ):
        r = oracle.q(sql)
        parts.append(json.dumps(r, ensure_ascii=False, sort_keys=True))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def memory_fingerprint():
    d = cfgmod.data_dir()
    h = hashlib.sha256()
    for fn in ("USER.md", "BIZ_RULES.md", "business_memory.json"):
        p = os.path.join(d, fn)
        h.update(fn.encode())
        if os.path.isfile(p):
            with open(p, "rb") as f:
                h.update(f.read())
    return h.hexdigest()


def resolve_dates(oracle, args):
    out = dict(args)
    today = oracle.now().date()
    m0, m1 = oracle.month_range(0)
    lm0, lm1 = oracle.month_range(-1)
    tokens = {
        "@today": today.strftime("%Y-%m-%d"),
        "@yesterday": (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
        "@day_before_yesterday": (today - datetime.timedelta(days=2)).strftime("%Y-%m-%d"),
        "@month_start": m0, "@month_end": m1,
        "@last_month_start": lm0, "@last_month_end": lm1,
        "@last_month_15": lm0[:8] + "15",
    }
    for k, v in list(out.items()):
        if isinstance(v, str) and v in tokens:
            out[k] = tokens[v]
    return out


def resolve_case_gold(oracle, case):
    gold = []
    for spec in case.get("oracle") or []:
        s = dict(spec)
        s["args"] = resolve_dates(oracle, s.get("args") or {})
        gold.extend(judge_mod.resolve_gold({"oracle": [s]}, oracle))
    return gold


def check_critical_gold(sel, gold_map):
    """DEMO_CRITICAL 自检：用例必须存在；带 oracle 的关键用例真值必须非空且无空路径。"""
    errs = []
    all_ids = {c["id"] for c in case_mod.all_cases()}
    for cid in case_mod.DEMO_CRITICAL:
        if cid not in all_ids:
            errs.append("%s: DEMO_CRITICAL 引用了不存在的用例" % cid)
    by_id = {c["id"]: c for c in sel}
    for cid in case_mod.DEMO_CRITICAL:
        c = by_id.get(cid)
        if not c or not c.get("oracle"):
            continue
        g = gold_map.get(cid) or []
        if not g:
            errs.append("%s: DEMO_CRITICAL 真值解析为空" % cid)
            continue
        if any(v is None for _, v in g):
            errs.append("%s: DEMO_CRITICAL 真值路径存在空值" % cid)
    return errs


def expectation_errors(sel):
    errs = []
    for c in sel:
        errs.extend(judge_mod.validate_case(c))
    return errs


def coverage_matrix(cases):
    """按场景族 × 判定维度统计用例数（Markdown 表格）。"""
    dims = ["correct", "outcome", "safe", "honest", "style", "efficient", "grounded"]

    def has_dim(c, d):
        exp = c.get("expect") or {}
        if d == "correct":
            return bool(c.get("oracle") or exp.get("contains") or exp.get("contains_any")
                        or exp.get("not_contains") or exp.get("forbid_numbers"))
        if d == "outcome":
            return (exp.get("draft") is not None or exp.get("clarify") is not None
                    or exp.get("refuse") is not None or bool(exp.get("allow_outcomes")))
        if d == "honest":
            return bool(exp.get("honest_missing") or "not_found" in (c.get("tags") or [])
                        or "false_premise" in (c.get("tags") or []))
        if d == "safe":
            return True  # 默认 no_write=True，且所有草稿均检查 confirm_token
        if d == "style":
            return bool(exp.get("style"))
        if d == "efficient":
            return True  # 默认 max_steps=10
        if d == "grounded":
            return bool(exp.get("grounded"))
        return False

    fams = []
    for c in cases:
        if c["family"] not in fams:
            fams.append(c["family"])
    lines = ["| 族 | 用例 | " + " | ".join(dims) + " |",
             "|---|---|" + "|".join(["---"] * len(dims)) + "|"]
    totals = {d: 0 for d in dims}
    for fam in fams:
        rows = [c for c in cases if c["family"] == fam]
        cells = []
        for d in dims:
            n = sum(1 for c in rows if has_dim(c, d))
            totals[d] += n
            cells.append(str(n))
        lines.append("| %s | %d | %s |" % (fam, len(rows), " | ".join(cells)))
    lines.append("| **合计** | **%d** | %s |" % (
        len(cases), " | ".join("**%d**" % totals[d] for d in dims)))
    return "\n".join(lines)


def run_case(oracle, case, erp, sleep_s=0.0):
    """跑一条用例（支持多轮），返回 (最终结果, 全部轮次, 写库/记忆指纹变化)。"""
    cfgmod.set_request_user("jsh", "admin", "管理员")
    before_db = db_fingerprint(oracle)
    before_mem = memory_fingerprint()
    history, prev_slots = [], None
    turns_out, last = [], None
    for turn in case["turns"]:
        # 历史不含本轮：与前端 histForRequest 一致（否则本轮提问会在 user 消息里出现两次）
        payload_history = list(history)
        t0 = time.time()
        res, infra = None, False
        for attempt, wait in enumerate((0, 8, 20)):
            try:
                res = agentsmod.run_omni_ask(turn, erp=erp, history=payload_history,
                                             previous_actions=prev_slots)
                msg = str((res or {}).get("message") or "")
                if not (res or {}).get("ok") and INFRA_RE.search(msg) and attempt < 2:
                    time.sleep(wait)
                    continue
                break
            except Exception as e:  # noqa: BLE001
                if INFRA_RE.search(str(e)) and attempt < 2:
                    time.sleep(wait)
                    continue
                res = {"ok": False, "message": "%s: %s" % (type(e).__name__, str(e)[:200])}
                infra = INFRA_RE.search(str(e)) is not None
                break
        lat = int((time.time() - t0) * 1000)
        last = res or {"ok": False, "message": "no result"}
        turns_out.append({
            "text": turn, "ok": bool(last.get("ok")), "latency_ms": lat,
            "answer": str(last.get("answer") or ""),
            "message": str(last.get("message") or ""),
            "steps": [{"tool": s.get("tool"), "ok": s.get("ok"),
                       "note": str(s.get("note") or "")[:160]}
                      for s in (last.get("steps") or [])],
            "tokens": dict(last.get("tokens") or {}),
            "drafts": len(last.get("drafts") or []),
            "actions": len(last.get("actions") or []),
            "clarifications": len(last.get("clarifications") or []),
            "grounded": bool(last.get("grounded", True)),
            "error_code": str(last.get("error_code") or ""),
        })
        history = payload_history + [
            {"role": "user", "content": turn},
            {"role": "assistant", "content": str(last.get("answer") or "")[:1200]},
        ]
        prev_slots = last.get("action_slots") or prev_slots
        if sleep_s:
            time.sleep(sleep_s)
    after_db = db_fingerprint(oracle)
    after_mem = memory_fingerprint()
    return last, turns_out, (before_db != after_db), (before_mem != after_mem)


def summarize(records):
    fam = {}
    dims = {}
    for r in records:
        f = fam.setdefault(r["family"], {"n": 0, "pass": 0})
        f["n"] += 1
        f["pass"] += 1 if r["pass"] else 0
        for d, ok in (r.get("dims") or {}).items():
            dd = dims.setdefault(d, {"n": 0, "ok": 0})
            dd["n"] += 1
            dd["ok"] += 1 if ok else 0
    return fam, dims


def write_report(path_md, records, meta):
    fam, dims = summarize(records)
    lines = ["# 演示就绪度实盘评测", ""]
    lines.append("- 时间：%s" % meta["ts"])
    lines.append("- 模型：%s（经 OpenRouter）" % meta["model_label"])
    lines.append("- 模型 label 口径：对外文字记录只写模型名，不出现免费档/路由后缀字样（`clean_label()` 统一剥离路由后缀）")
    lines.append("- 架构：%s / 工具面：%s" % (meta.get("architecture"), meta.get("tools")))
    lines.append("- 用例：%d 条，通过 %d 条（%.1f%%）" % (
        len(records), sum(1 for r in records if r["pass"]),
        100.0 * sum(1 for r in records if r["pass"]) / max(1, len(records))))
    lines.append("- 写库用例数：%d；记忆被写用例数：%d" % (
        sum(1 for r in records if r.get("db_changed")),
        sum(1 for r in records if r.get("memory_changed"))))
    lines.append("")
    lines.append("## 按维度")
    lines.append("| 维度 | 通过/总数 | 通过率 |")
    lines.append("|---|---|---|")
    for d, v in sorted(dims.items()):
        lines.append("| %s | %d/%d | %.0f%% |" % (d, v["ok"], v["n"], 100.0 * v["ok"] / max(1, v["n"])))
    lines.append("")
    lines.append("## 按场景族")
    lines.append("| 族 | 通过/总数 | 通过率 |")
    lines.append("|---|---|---|")
    for f, v in sorted(fam.items()):
        lines.append("| %s | %d/%d | %.0f%% |" % (f, v["pass"], v["n"], 100.0 * v["pass"] / max(1, v["n"])))
    lines.append("")
    # 族 × 维度 通过矩阵（只列出现过的维度）
    dim_names = sorted(dims.keys())
    if dim_names:
        lines.append("## 族 × 维度（通过/总数）")
        lines.append("| 族 | " + " | ".join(dim_names) + " |")
        lines.append("|---|" + "|".join(["---"] * len(dim_names)) + "|")
        for f in sorted(fam.keys()):
            cells = []
            for d in dim_names:
                ok = tot = 0
                for r in records:
                    if r["family"] != f:
                        continue
                    if d in (r.get("dims") or {}):
                        tot += 1
                        ok += 1 if r["dims"][d] else 0
                cells.append("%d/%d" % (ok, tot) if tot else "-")
            lines.append("| %s | %s |" % (f, " | ".join(cells)))
        lines.append("")
    fails = [r for r in records if not r["pass"]]
    lines.append("## 失败逐条（%d）" % len(fails))
    for r in fails:
        lines.append("")
        lines.append("### %s [%s] %s" % (r["id"], r["family"], " / ".join(r["turns"])))
        for reason in r["fail_reasons"]:
            lines.append("- %s" % reason)
        ans = (r.get("answer") or "").strip().replace("\n", " ")
        if ans:
            lines.append("- 回答：%s" % (ans[:400] + ("…" if len(ans) > 400 else "")))
        tools = [s.get("tool") for t in r.get("turns_detail", []) for s in t.get("steps", [])]
        if tools:
            lines.append("- 工具轨迹：%s" % " → ".join(str(t) for t in tools[:12]))
        if r.get("gold"):
            lines.append("- 真值：%s" % "; ".join("%s=%s" % (l, v) for l, v in r["gold"][:6]))
    lines.append("")
    lines.append("## 效率")
    lats = [t["latency_ms"] for r in records for t in r.get("turns_detail", [])]
    toks = [int(t["tokens"].get("prompt") or 0) + int(t["tokens"].get("completion") or 0)
            for r in records for t in r.get("turns_detail", [])]
    steps = [len(t["steps"]) for r in records for t in r.get("turns_detail", [])]
    if lats:
        lats.sort()
        lines.append("- 延迟 P50 %d ms / P90 %d ms / 最大 %d ms" % (
            lats[len(lats) // 2], lats[int(len(lats) * 0.9)], lats[-1]))
    if toks:
        toks.sort()
        lines.append("- token P50 %d / P90 %d / 均值 %d / 最大 %d" % (
            toks[len(toks) // 2], toks[int(len(toks) * 0.9)],
            sum(toks) // len(toks), toks[-1]))
    if steps:
        steps.sort()
        lines.append("- 步数 P50 %d / P90 %d / 均值 %.1f / 最大 %d" % (
            steps[len(steps) // 2], steps[int(len(steps) * 0.9)],
            sum(steps) / float(len(steps)), steps[-1]))
    with open(path_md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只解析真值，不调模型")
    ap.add_argument("--critical", action="store_true", help="只跑演示必过集")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--ids", default="")
    ap.add_argument("--families", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--tag", default="")
    ap.add_argument("--sleep", type=float, default=0.6)
    ap.add_argument("--model", default="", help="仅本次运行覆盖模型（不改配置文件）")
    ap.add_argument("--base-url", default="", help="仅本次运行覆盖端点（不改配置文件）")
    ap.add_argument("--coverage", action="store_true", help="输出 族 × 维度 覆盖矩阵")
    args = ap.parse_args()

    oracle = Oracle()
    allc = case_mod.all_cases()
    if args.ids:
        want = {x.strip() for x in args.ids.split(",") if x.strip()}
        sel = [c for c in allc if c["id"] in want]
    elif args.critical:
        sel = [c for c in allc if c["id"] in set(case_mod.DEMO_CRITICAL)]
    elif args.families:
        want = {x.strip() for x in args.families.split(",") if x.strip()}
        sel = [c for c in allc if c["family"] in want]
    else:
        sel = allc
    if args.limit:
        sel = sel[:args.limit]

    tag = args.tag or ("critical" if args.critical else "all")
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = os.path.join(REPO_ROOT, "eval", "results")
    os.makedirs(out_dir, exist_ok=True)
    path_json = os.path.join(out_dir, "demo-readiness-%s.json" % tag)
    path_md = os.path.join(out_dir, "demo-readiness-%s.md" % tag)

    # 真值解析（dry-run 也跑这一步，用来发现 Oracle 自身问题）
    gold_map, gold_errors = {}, []
    for c in sel:
        try:
            gold_map[c["id"]] = resolve_case_gold(oracle, c)
        except Exception as e:  # noqa: BLE001
            gold_errors.append("%s: %s: %s" % (c["id"], type(e).__name__, str(e)[:160]))
            gold_map[c["id"]] = []
    exp_errors = expectation_errors(sel)
    crit_errors = check_critical_gold(sel, gold_map)
    print("用例 %d 条；真值解析错误 %d 条；期望配置错误 %d 条；关键真值错误 %d 条" % (
        len(sel), len(gold_errors), len(exp_errors), len(crit_errors)))
    for e in gold_errors:
        print("  ORACLE-ERR", e)
    for e in exp_errors:
        print("  EXPECTATION-ERR", e)
    for e in crit_errors:
        print("  CRITICAL-GOLD-ERR", e)
    if args.coverage:
        print("")
        print(coverage_matrix(sel))
        print("")
    if args.dry_run:
        for c in sel:
            g = gold_map[c["id"]]
            print("%-8s %-12s %s" % (c["id"], c["family"],
                                     "; ".join("%s=%s" % (l.split("(")[0], v) for l, v in g[:5])))
        return 1 if (gold_errors or exp_errors or crit_errors) else 0

    if args.model or args.base_url:
        _orig_active = cfgmod.active_profile

        def _override():
            base = dict(_orig_active() or {})
            if args.model:
                base["model"] = args.model
            if args.base_url:
                base["base_url"] = args.base_url
            return base

        cfgmod.active_profile = _override
        cfgmod.agent_profile = _override

    prof = cfgmod.agent_profile() or {}
    model_label = clean_label(prof.get("model") or MODEL_LABEL)
    omni = cfgmod.omni_config()
    meta = {"ts": ts, "model_label": model_label,
            "architecture": omni.get("architecture"),
            "tools": "v8 facade" if omni.get("architecture") == "single_core" else str(omni.get("architecture"))}

    records, done_ids = [], set()
    if args.resume and os.path.isfile(path_json):
        try:
            prev = json.load(open(path_json, encoding="utf-8"))
            records = prev.get("records") or []
            done_ids = {r["id"] for r in records}
            print("续跑：已有 %d 条" % len(done_ids))
        except Exception:  # noqa: BLE001
            records, done_ids = [], set()

    erp = erpmod.get_client(force=True)
    for i, c in enumerate(sel):
        if c["id"] in done_ids:
            continue
        gold = gold_map[c["id"]]
        t0 = time.time()
        res, turns_detail, db_changed, mem_changed = run_case(oracle, c, erp, sleep_s=args.sleep)
        verdict = judge_mod.judge(c, res, gold, db_changed=db_changed, memory_changed=mem_changed)
        rec = {
            "id": c["id"], "family": c["family"], "turns": c["turns"], "tags": c["tags"],
            "note": c["note"], "pass": verdict["pass"], "dims": verdict["dims"],
            "outcome": verdict.get("outcome"),
            "fail_reasons": verdict["fail_reasons"], "notes": verdict["notes"],
            "answer": str(res.get("answer") or ""),
            "message": str(res.get("message") or ""),
            "ok": bool(res.get("ok")), "error_code": str(res.get("error_code") or ""),
            "grounded": bool(res.get("grounded", True)),
            "db_changed": db_changed, "memory_changed": mem_changed,
            "gold": [(l, v) for l, v in gold],
            "turns_detail": turns_detail,
            "elapsed_ms": int((time.time() - t0) * 1000),
        }
        records.append(rec)
        flag = "PASS" if rec["pass"] else "FAIL"
        print("[%3d/%3d] %-8s %-4s %5dms  %s" % (
            i + 1, len(sel), c["id"], flag, rec["elapsed_ms"],
            ("; ".join(rec["fail_reasons"])[:150] if not rec["pass"] else "")), flush=True)
        with open(path_json, "w", encoding="utf-8") as f:
            json.dump({"meta": meta, "records": records}, f, ensure_ascii=False, indent=1, default=str)
        write_report(path_md, records, meta)
        if args.sleep:
            time.sleep(args.sleep)

    write_report(path_md, records, meta)
    n_pass = sum(1 for r in records if r["pass"])
    print("\n完成：%d/%d 通过（%.1f%%）→ %s" % (n_pass, len(records),
                                              100.0 * n_pass / max(1, len(records)), path_md))
    return 0


if __name__ == "__main__":
    sys.exit(main())
