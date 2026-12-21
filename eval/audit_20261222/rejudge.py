#!/usr/bin/env python3
"""用最新判定器/用例规格离线重判已落盘结果（不重新调用模型）。"""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cases import build_cases  # noqa: E402
from judge import judge_case  # noqa: E402
from truth import Truth  # noqa: E402


def rebuild_resp(rec):
    td = (rec.get("turns_detail") or [{}])[-1]
    meta = td.get("meta") if isinstance(td.get("meta"), dict) else {}
    return {
        "ok": True if rec.get("answer") or False else False,
        "answer": rec.get("answer") or "",
        "message": rec.get("message") or "",
        "grounded": rec.get("grounded"),
        "actions": td.get("actions_raw") or [],
        "action_slots": td.get("action_slots") or [],
        "clarifications": td.get("clarifications_raw") or [],
        "steps": td.get("steps") or [],
        "drafts": [],
        "meta": {"llm_calls": meta.get("llm_calls") or 0,
                 "steps_used": meta.get("steps_used") or 0},
    }


def main():
    t = Truth()
    cases = {c["id"]: c for c in build_cases(t)}
    records = {}
    for tag in ("full1", "wave2", "r22fix"):
        path = os.path.join(HERE, "results", "audit-%s.json" % tag)
        if not os.path.isfile(path):
            continue
        d = json.load(open(path, encoding="utf-8"))
        for r in d.get("records", []):
            records[r["id"]] = r
    # 用最新规格重判
    out = []
    for cid, r in sorted(records.items()):
        case = cases.get(cid)
        if not case:
            continue
        resp = rebuild_resp(r)
        # 中间轮次结果沿用（若原记录有）
        jr = judge_case(case, resp, bool(r.get("db_changed")), bool(r.get("memory_changed")))
        for td in r.get("turns_detail") or []:
            tj = td.get("turn_judge")
            if tj and not tj.get("pass"):
                jr["pass"] = False
                jr["fail_reasons"] = ["[turn] " + x for x in tj.get("fail_reasons", [])] + jr["fail_reasons"]
        r2 = dict(r)
        r2["pass"] = jr["pass"]
        r2["fail_reasons"] = jr["fail_reasons"]
        r2["dims"] = jr["dims"]
        out.append(r2)
    # 输出
    out_path = os.path.join(HERE, "results", "rejudged-all.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"records": out}, f, ensure_ascii=False, indent=1, default=str)
    passed = sum(1 for r in out if r["pass"])
    print("rejudged %d cases: %d pass (%.1f%%)" % (len(out), passed, 100.0 * passed / max(1, len(out))))
    bycat = {}
    for r in out:
        c = bycat.setdefault(r["cat"], [0, 0])
        c[0] += 1
        c[1] += 1 if r["pass"] else 0
    for k in sorted(bycat):
        print("  %-12s %d/%d" % (k, bycat[k][1], bycat[k][0]))
    fails = [r for r in out if not r["pass"]]
    print("\nFAILS:", len(fails))
    for r in fails:
        print("  %-8s %-11s %s :: %s" % (r["id"], r["cat"], " / ".join(r["turns"])[:60],
                                         "; ".join(r["fail_reasons"])[:180]))


if __name__ == "__main__":
    main()
