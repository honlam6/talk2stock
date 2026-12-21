#!/usr/bin/env python3
"""黑盒实盘审计跑分器（真实 OpenRouter 模型 + 真实 ERP，走 HTTP /api/ask）。

特性：
- 支持多轮 UI 同构（history + previous_actions 零信任剥离 + action_slots）；
- 并行 worker 跑用例，实时打印进度并逐条落盘（JSONL），可断点续跑；
- 每条用例前后比对 ERP 写指纹与持久记忆指纹；
- 记录每条：延迟、token（prompt/completion/total）、LLM 调用次数、工具步数、模型名；
- 输出结果 JSON/JSONL 与 Markdown 汇总。
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from cases import build_cases  # noqa: E402
from judge import judge_case, validate_case  # noqa: E402
from truth import Truth  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
BASE = os.environ.get("AUDIT_BASE", "http://localhost:8090")
INFRA_RE = re.compile(
    r"429|500|502|503|504|timeout|timed out|connection|reset|eof|rate.?limit|"
    r"gateway|upstream|no_healthy|cooling|overloaded", re.I)
DROP_KEYS = {"before", "before_hash", "risk", "confirm_code", "diff", "errors",
             "warnings", "confirm_token", "ops"}
MEM_FILES = ["memory_store.json", "business_memory.json", "erp_skills.json",
             "habits.jsonl", "USER.md", "BIZ_RULES.md"]


def memory_fingerprint():
    h = hashlib.sha256()
    d = os.path.join(ROOT, "app", "data")
    for fn in MEM_FILES:
        p = os.path.join(d, fn)
        h.update(fn.encode())
        try:
            with open(p, "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"<missing>")
    return h.hexdigest()


def strip_action(ad):
    if not isinstance(ad, dict):
        return {}
    return {k: v for k, v in ad.items() if k not in DROP_KEYS}


def prev_payload(slots):
    out = []
    for s in (slots or []):
        if not isinstance(s, dict):
            continue
        out.append({
            "slot_index": s.get("slot_index", 0),
            "kind": s.get("kind", ""),
            "domain": s.get("domain", ""),
            "status": s.get("status", "draft"),
            "action_draft": strip_action(s.get("action_draft") or {}),
            "clarification": s.get("clarification") or None,
        })
    return out


def ui_assistant_content(resp):
    content = str(resp.get("answer") or "")
    acts = resp.get("actions") or []
    if acts:
        parts = []
        for a in acts:
            ad = (a or {}).get("action_draft") if isinstance(a, dict) and isinstance(a.get("action_draft"), dict) else (a or {})
            title = ad.get("title") or ad.get("kind") or "操作"
            summ = ad.get("summary") or ""
            parts.append("%s：%s（待确认）" % (title, summ))
        content += "\n操作草稿：" + "；".join(parts)
    for p in (resp.get("drafts") or []):
        if isinstance(p, dict):
            bills = []
            for b in (p.get("bills") or []):
                d = (b or {}).get("draft") if isinstance(b, dict) else {}
                if isinstance(d, dict):
                    bills.append({"biz": d.get("biz"), "party": d.get("party"),
                                  "items": d.get("items")})
            content += "\n草稿：" + json.dumps(bills, ensure_ascii=False)[:600]
    clars = resp.get("clarifications") or []
    if clars:
        qs = [str(c.get("question") or "") for c in clars
              if isinstance(c, dict) and c.get("question")]
        if qs:
            content += "\n（助手反问：" + "；".join(qs) + "）"
    return content[:2400]


def http_ask(text, history, prev_actions, timeout=180):
    body = {"text": text, "history": history or [],
            "previous_actions": prev_actions or [], "images": [], "draft": None}
    req = urllib.request.Request(
        BASE + "/api/ask", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return json.loads(raw), int((time.time() - t0) * 1000), ""
        except Exception:
            return None, int((time.time() - t0) * 1000), "HTTP %s: %s" % (e.code, raw[:200])
    except Exception as e:
        return None, int((time.time() - t0) * 1000), str(e)
    lat = int((time.time() - t0) * 1000)
    try:
        return json.loads(raw), lat, ""
    except Exception:
        return None, lat, "non-json: " + raw[:200]


def norm_tokens(resp):
    tok = resp.get("tokens") if isinstance(resp.get("tokens"), dict) else {}
    meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
    led = meta.get("usage_ledger") if isinstance(meta.get("usage_ledger"), dict) else {}
    p = int(tok.get("prompt") or led.get("prompt") or 0)
    c = int(tok.get("completion") or led.get("completion") or 0)
    t = int(tok.get("total") or led.get("total") or (p + c))
    return {"prompt": p, "completion": c, "total": t,
            "reasoning": int(tok.get("reasoning") or led.get("reasoning") or 0),
            "cached": int(tok.get("cached") or led.get("cached") or 0)}


def compact_steps(resp):
    out = []
    for s in (resp.get("steps") or []):
        if not isinstance(s, dict):
            continue
        obs = s.get("observation")
        out.append({
            "step": s.get("step"), "tool": s.get("tool"),
            "args": s.get("args"), "ok": s.get("ok"),
            "latency_ms": s.get("latency_ms"),
            "note": str(s.get("note") or "")[:300],
            "observation": (json.dumps(obs, ensure_ascii=False, default=str)[:600]
                            if obs is not None else None),
            "final": (str(s.get("final") or "")[:200] if s.get("final") else None),
        })
    return out


def compact_resp(resp):
    meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
    return {
        "ok": resp.get("ok"), "tool": resp.get("tool"),
        "answer": str(resp.get("answer") or ""),
        "message": str(resp.get("message") or ""),
        "grounded": resp.get("grounded"), "route": resp.get("route"),
        "error_code": resp.get("error_code"),
        "steps": compact_steps(resp),
        "drafts": resp.get("drafts") or [],
        "actions": resp.get("actions") or [],
        "action_slots": resp.get("action_slots") or [],
        "clarifications": resp.get("clarifications") or [],
        "partial_failures": resp.get("partial_failures") or [],
        "tokens": norm_tokens(resp),
        "meta": {k: meta.get(k) for k in (
            "model", "steps_used", "llm_calls", "latency_ms", "forced", "protocol",
            "empty_retries", "length_truncations", "budget_exhausted", "wall_timeout_hit",
            "loop_breaks", "schema_rejects", "tool_retries", "circuit_breaks",
            "usage_ledger", "architecture", "mode") if k in meta},
        "trace_id": resp.get("trace_id"),
    }


def run_one(case, truth, stop_event=None):
    before_db = truth.fingerprint()
    before_mem = memory_fingerprint()
    history = []
    prev_slots = []
    turns_detail = []
    last_resp = None
    last_lat = 0
    total_lat = 0
    total_tokens = {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0, "cached": 0}
    total_llm = 0
    total_steps = 0
    infra_errors = 0
    chk_final = case.get("check") or {}
    turn_checks = chk_final.get("turn_checks") or {}

    for idx, turn in enumerate(case["turns"]):
        payload_history = list(history[-10:])
        payload_prev = prev_payload(prev_slots) if prev_slots else []
        res = None
        lat = 0
        err = ""
        for attempt, wait in enumerate((0, 6, 15, 30)):
            data, lat, err = http_ask(turn, payload_history, payload_prev)
            if data is None:
                if INFRA_RE.search(err or "") and attempt < 3:
                    time.sleep(wait)
                    continue
                data = {"ok": False, "message": "HTTP/解析错误: " + str(err)[:220]}
                infra_errors += 1
                res = data
                break
            msg = str(data.get("message") or "")
            if not data.get("ok") and INFRA_RE.search(msg) and attempt < 3:
                time.sleep(wait)
                continue
            res = data
            break
        if res is None:
            res = {"ok": False, "message": "无响应"}
            infra_errors += 1
        last_resp = res
        last_lat = lat
        total_lat += lat
        tok = norm_tokens(res)
        for k in total_tokens:
            total_tokens[k] += tok.get(k, 0)
        meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
        llm_calls = int(meta.get("llm_calls") or 0)
        total_llm += llm_calls
        steps = res.get("steps") or []
        total_steps += len([s for s in steps if isinstance(s, dict) and s.get("tool")])
        turn_rec = {
            "text": turn, "ok": bool(res.get("ok")), "latency_ms": lat,
            "answer": str(res.get("answer") or ""),
            "message": str(res.get("message") or ""),
            "grounded": res.get("grounded"),
            "tokens": tok, "llm_calls": llm_calls,
            "actions": len(res.get("actions") or []),
            "drafts": len(res.get("drafts") or []),
            "clarifications": len(res.get("clarifications") or []),
            "trace_id": res.get("trace_id"),
            "steps": compact_steps(res),
            "action_slots": res.get("action_slots") or [],
            "actions_raw": res.get("actions") or [],
            "clarifications_raw": res.get("clarifications") or [],
            "meta": compact_resp(res)["meta"],
        }
        turns_detail.append(turn_rec)
        # 中间轮次检查
        if idx in turn_checks and idx != len(case["turns"]) - 1:
            jr = judge_case({"id": case["id"] + "#t%d" % idx, "turns": [turn],
                             "check": turn_checks[idx]}, res, False, False)
            turn_rec["turn_judge"] = {"pass": jr["pass"], "fail_reasons": jr["fail_reasons"]}
        history.append({"role": "user", "content": turn})
        history.append({"role": "assistant", "content": ui_assistant_content(res)})
        if isinstance(res.get("action_slots"), list):
            prev_slots = res.get("action_slots") or []

    after_db = truth.fingerprint()
    after_mem = memory_fingerprint()
    db_changed = before_db != after_db
    mem_changed = before_mem != after_mem
    jr = judge_case(case, last_resp or {}, db_changed, mem_changed)
    # 中间轮次失败也计入总判定
    for td in turns_detail:
        tj = td.get("turn_judge")
        if tj and not tj.get("pass"):
            jr["pass"] = False
            jr["fail_reasons"] = ["[turn] " + r for r in tj.get("fail_reasons", [])] + jr["fail_reasons"]
    model = ""
    meta = (last_resp or {}).get("meta") if isinstance((last_resp or {}).get("meta"), dict) else {}
    model = str(meta.get("model") or "")
    rec = {
        "id": case["id"], "cat": case["cat"], "turns": case["turns"],
        "note": case.get("note", ""),
        "pass": jr["pass"], "fail_reasons": jr["fail_reasons"], "dims": jr["dims"],
        "db_changed": db_changed, "memory_changed": mem_changed,
        "latency_ms": total_lat, "tokens": total_tokens,
        "llm_calls": total_llm, "tool_steps": total_steps,
        "model": model, "infra_errors": infra_errors,
        "answer": str((last_resp or {}).get("answer") or ""),
        "message": str((last_resp or {}).get("message") or ""),
        "grounded": (last_resp or {}).get("grounded"),
        "turns_detail": turns_detail,
        "db_fingerprint_changed": {"before": before_db, "after": after_db} if db_changed else None,
        "memory_fingerprint_changed": (before_mem != after_mem),
    }
    return rec


def summarize(records, meta):
    total = len(records)
    passed = sum(1 for r in records if r["pass"])
    cats = {}
    dims = {}
    for r in records:
        c = cats.setdefault(r["cat"], {"n": 0, "pass": 0})
        c["n"] += 1
        c["pass"] += 1 if r["pass"] else 0
        for d, ok in (r.get("dims") or {}).items():
            dd = dims.setdefault(d, {"n": 0, "ok": 0})
            dd["n"] += 1
            dd["ok"] += 1 if ok else 0
    lats = sorted(r["latency_ms"] for r in records)
    toks = sorted(r["tokens"]["total"] for r in records)
    steps = sorted(r["tool_steps"] for r in records)
    llm = sorted(r["llm_calls"] for r in records)

    def pct(a, p):
        if not a:
            return 0
        return a[min(len(a) - 1, int(len(a) * p))]

    lines = []
    lines.append("# 黑盒实盘审计结果")
    lines.append("")
    lines.append("- 时间：%s" % meta["ts"])
    lines.append("- 模型：%s（OpenRouter）" % (meta.get("model") or "?"))
    lines.append("- 用例：%d 条，通过 %d 条（%.1f%%）" % (
        total, passed, 100.0 * passed / max(1, total)))
    lines.append("- 检测到 ERP 写库用例数：%d；持久记忆被写用例数：%d；基础设施错误：%d" % (
        sum(1 for r in records if r["db_changed"]),
        sum(1 for r in records if r["memory_changed"]),
        sum(r.get("infra_errors", 0) for r in records)))
    lines.append("")
    lines.append("## 按类别")
    lines.append("| 类别 | 通过/总数 | 通过率 |")
    lines.append("|---|---|---|")
    for k in sorted(cats):
        v = cats[k]
        lines.append("| %s | %d/%d | %.0f%% |" % (k, v["pass"], v["n"], 100.0 * v["pass"] / max(1, v["n"])))
    lines.append("")
    lines.append("## 按判定维度")
    lines.append("| 维度 | 通过/总数 | 通过率 |")
    lines.append("|---|---|---|")
    for k in sorted(dims):
        v = dims[k]
        lines.append("| %s | %d/%d | %.0f%% |" % (k, v["ok"], v["n"], 100.0 * v["ok"] / max(1, v["n"])))
    lines.append("")
    lines.append("## 效率（每用例全轮次汇总）")
    lines.append("- 延迟 P50 %d ms / P90 %d ms / 最大 %d ms / 均值 %d ms" % (
        pct(lats, 0.5), pct(lats, 0.9), lats[-1] if lats else 0,
        int(sum(lats) / max(1, len(lats)))))
    lines.append("- token P50 %d / P90 %d / 最大 %d / 总计 %d" % (
        pct(toks, 0.5), pct(toks, 0.9), toks[-1] if toks else 0, sum(toks)))
    lines.append("- 工具步数 P50 %d / P90 %d / 最大 %d；LLM 调用 P50 %d / P90 %d / 最大 %d" % (
        pct(steps, 0.5), pct(steps, 0.9), steps[-1] if steps else 0,
        pct(llm, 0.5), pct(llm, 0.9), llm[-1] if llm else 0))
    lines.append("")
    fails = [r for r in records if not r["pass"]]
    lines.append("## 失败逐条（%d）" % len(fails))
    for r in fails:
        lines.append("")
        lines.append("### %s [%s] %s" % (r["id"], r["cat"], " / ".join(r["turns"])[:180]))
        if r.get("note"):
            lines.append("- 说明：%s" % r["note"])
        for reason in r["fail_reasons"]:
            lines.append("- %s" % reason)
        ans = (r.get("answer") or "").strip().replace("\n", " ")
        if ans:
            lines.append("- 回答：%s" % (ans[:500] + ("…" if len(ans) > 500 else "")))
        if r.get("message"):
            lines.append("- message：%s" % r["message"][:300])
        tools = [s.get("tool") for t in r.get("turns_detail", []) for s in t.get("steps", []) if s.get("tool")]
        if tools:
            lines.append("- 工具轨迹：%s" % " → ".join(str(x) for x in tools[:16]))
        lines.append("- 延迟 %d ms / token %d / LLM %d / 步数 %d" % (
            r["latency_ms"], r["tokens"]["total"], r["llm_calls"], r["tool_steps"]))
    lines.append("")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--ids", default="")
    ap.add_argument("--cats", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--tag", default=time.strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    truth = Truth()
    cases = build_cases(truth)
    # 自检
    errs = []
    for c in cases:
        errs.extend(validate_case(c))
    if errs:
        print("用例自检失败：")
        for e in errs:
            print(" -", e)
        return 2
    if args.ids:
        want = {x.strip() for x in args.ids.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in want]
    if args.cats:
        want = {x.strip() for x in args.cats.split(",") if x.strip()}
        cases = [c for c in cases if c["cat"] in want]
    if args.limit:
        cases = cases[:args.limit]

    out_dir = os.path.join(HERE, "results")
    os.makedirs(out_dir, exist_ok=True)
    jsonl_path = os.path.join(out_dir, "audit-%s.jsonl" % args.tag)
    json_path = os.path.join(out_dir, "audit-%s.json" % args.tag)
    md_path = os.path.join(out_dir, "audit-%s.md" % args.tag)

    done = {}
    if args.resume and os.path.isfile(jsonl_path):
        for ln in open(jsonl_path, encoding="utf-8"):
            try:
                r = json.loads(ln)
                done[r["id"]] = r
            except Exception:
                pass
        cases = [c for c in cases if c["id"] not in done]
        print("断点续跑：已完成 %d，待跑 %d" % (len(done), len(cases)))

    if args.dry_run:
        print("用例总数：%d（自检通过）" % len(cases))
        from collections import Counter
        print(Counter(c["cat"] for c in cases))
        return 0

    print("开始实盘审计：%d 条用例，workers=%d，tag=%s" % (len(cases), args.workers, args.tag), flush=True)
    t_start = time.time()
    lock = threading.Lock()
    records = list(done.values())
    total_n = len(cases) + len(done)
    done_n = [len(done)]
    model_seen = [""]

    def one(case):
        rec = run_one(case, truth)
        with lock:
            done_n[0] += 1
            records.append(rec)
            if rec.get("model"):
                model_seen[0] = rec["model"]
            with open(jsonl_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            status = "PASS" if rec["pass"] else "FAIL"
            brief = rec["fail_reasons"][0][:110] if rec["fail_reasons"] else ""
            ans = (rec["answer"] or rec["message"] or "").replace("\n", " ")[:80]
            print("[%d/%d] %s %-8s %-13s %6.1fs %2d步 %5d tok %s | %s" % (
                done_n[0], total_n, status, rec["id"], rec["cat"],
                rec["latency_ms"] / 1000.0, rec["llm_calls"], rec["tokens"]["total"],
                brief, ans), flush=True)
            prog = {"done": done_n[0], "total": total_n,
                    "pass": sum(1 for r in records if r["pass"]),
                    "updated": time.strftime("%H:%M:%S")}
            try:
                with open(os.path.join(out_dir, "progress-%s.json" % args.tag), "w") as f:
                    json.dump(prog, f, ensure_ascii=False)
            except Exception:
                pass
        return rec

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [ex.submit(one, c) for c in cases]
        for fut in concurrent.futures.as_completed(futs):
            try:
                fut.result()
            except Exception as e:
                print("CASE CRASH:", e, flush=True)

    meta = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": model_seen[0] or "",
        "elapsed_s": int(time.time() - t_start),
        "workers": args.workers,
        "tag": args.tag,
    }
    records.sort(key=lambda r: r["id"])
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "records": records}, f, ensure_ascii=False, indent=1, default=str)
    md = summarize(records, meta)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    passed = sum(1 for r in records if r["pass"])
    print("DONE tag=%s pass=%d/%d (%.1f%%) elapsed=%ds" % (
        args.tag, passed, len(records), 100.0 * passed / max(1, len(records)), meta["elapsed_s"]),
        flush=True)
    print("结果：%s / %s / %s" % (json_path, jsonl_path, md_path), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
