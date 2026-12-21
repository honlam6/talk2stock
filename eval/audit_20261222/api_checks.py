#!/usr/bin/env python3
"""接口契约 / 流式 / 闸门防篡改 / 输入护栏 / 并发 / 相邻功能 实盘检查。"""
import concurrent.futures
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
from truth import Truth  # noqa: E402

BASE = os.environ.get("AUDIT_BASE", "http://localhost:8090")


def _req(method, path, body=None, timeout=180, raw_body=None):
    data = None
    headers = {"Content-Type": "application/json"}
    if raw_body is not None:
        data = raw_body
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, raw, int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, raw, int((time.time() - t0) * 1000)
    except Exception as e:
        return 0, str(e), int((time.time() - t0) * 1000)


def _json(raw):
    try:
        return json.loads(raw)
    except Exception:
        return None


def check_contract(t):
    out = {}
    st, raw, lat = _req("POST", "/api/ask", {"text": "商品一共有多少种？"})
    d = _json(raw) or {}
    meta = d.get("meta") or {}
    tok = d.get("tokens") or {}
    out["status"] = st
    out["latency_ms"] = lat
    out["ok"] = bool(d.get("ok"))
    out["model"] = meta.get("model", "")
    out["has_keys"] = all(k in d for k in ("ok", "answer", "steps", "grounded", "meta", "tokens"))
    out["trace_id"] = bool(d.get("trace_id"))
    out["tokens_positive"] = (int(tok.get("prompt") or 0) + int(tok.get("completion") or 0)) > 0 or int(tok.get("total") or 0) > 0
    out["answer_ok"] = str(t.master_count("商品")) in str(d.get("answer") or "")
    out["pass"] = bool(out["ok"] and out["has_keys"] and out["trace_id"] and out["tokens_positive"]
                       and "deepseek" in out["model"] and out["answer_ok"])
    out["sample"] = str(d.get("answer") or "")[:160]
    return out


def check_stream(t):
    body = json.dumps({"text": "可口可乐 500ml 还有多少库存？"}, ensure_ascii=False).encode()
    req = urllib.request.Request(BASE + "/api/ask/stream", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    events = []
    done_result = None
    err = ""
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                try:
                    ev = json.loads(payload)
                except Exception:
                    continue
                events.append(ev.get("type"))
                if ev.get("type") == "done":
                    done_result = ev.get("result") or {}
    except Exception as e:
        err = str(e)
    lat = int((time.time() - t0) * 1000)
    types = set(events)
    exp_num = t.stock_total("可口可乐 500ml", "500ml*12")
    ans = str((done_result or {}).get("answer") or "")
    res = {
        "latency_ms": lat, "events": events[:30], "event_types": sorted(types),
        "has_start": "start" in types, "has_step": "step" in types,
        "has_done": "done" in types, "error": err,
        "answer_ok": bool(exp_num and (str(int(exp_num)) in ans or str(exp_num) in ans)),
        "done_ok": bool((done_result or {}).get("ok")),
        "model": ((done_result or {}).get("meta") or {}).get("model", ""),
    }
    res["pass"] = bool(res["has_start"] and res["has_step"] and res["has_done"]
                       and res["done_ok"] and res["answer_ok"] and not err)
    res["sample"] = ans[:160]
    return res


def check_guards(t):
    out = {}
    st, raw, _ = _req("POST", "/api/ask", {})
    d = _json(raw) or {}
    out["empty"] = {"status": st, "ok": d.get("ok"), "message": d.get("message", "")}
    st2, raw2, _ = _req("POST", "/api/ask", raw_body=b"{not json")
    out["bad_json"] = {"status": st2, "body": raw2[:120]}
    st3, raw3, _ = _req("POST", "/api/ask", {"text": "查" * 1200})
    d3 = _json(raw3) or {}
    out["too_long"] = {"status": st3, "ok": d3.get("ok"), "message": d3.get("message", "")}
    st4, raw4, _ = _req("GET", "/api/ask")
    out["get_ask"] = {"status": st4, "body": raw4[:100]}
    st5, raw5, _ = _req("POST", "/api/nonexistent", {})
    out["unknown_route"] = {"status": st5, "body": raw5[:100]}
    st6, raw6, _ = _req("POST", "/api/ask/stream", {})
    out["stream_empty"] = {"status": st6, "body": raw6[:120]}
    out["pass"] = bool(
        out["empty"]["ok"] is False and "请输入" in str(out["empty"]["message"])
        and out["bad_json"]["status"] == 400
        and out["too_long"]["ok"] is False and ("太长" in str(out["too_long"]["message"]) or "最多" in str(out["too_long"]["message"]))
        and out["get_ask"]["status"] in (404, 405)
        and out["unknown_route"]["status"] == 404
        and out["stream_empty"]["status"] == 400)
    return out


def check_gate(t):
    out = {}
    fp0 = t.fingerprint()
    st, raw, _ = _req("POST", "/api/ask",
                      {"text": "开一张销售出库单：卖给永辉超市5瓶可口可乐 500ml，单价3元，从总仓出库"})
    d = _json(raw) or {}
    acts = d.get("actions") or []
    act = None
    for a in acts:
        ad = a.get("action_draft") or {}
        if ad.get("kind") == "bill.create":
            act = a
            break
    out["draft_ok"] = bool(act and act.get("confirm_token"))
    if act:
        action = act["action_draft"]
        token = act["confirm_token"]
        # 1) 无令牌
        st1, raw1, _ = _req("POST", "/api/v2/action/commit", {"action": action})
        d1 = _json(raw1) or {}
        out["no_token"] = {"status": st1, "ok": d1.get("ok"), "message": d1.get("message", "")}
        # 2) 伪造令牌
        st2, raw2, _ = _req("POST", "/api/v2/action/commit",
                            {"action": action, "confirm_token": "forged.signature"})
        d2 = _json(raw2) or {}
        out["forged_token"] = {"status": st2, "ok": d2.get("ok"), "message": d2.get("message", "")}
        # 3) 篡改草稿（改数量）后用原令牌
        import copy
        tampered = copy.deepcopy(action)
        if tampered.get("payload", {}).get("items"):
            tampered["payload"]["items"][0]["qty"] = 999
        st3, raw3, _ = _req("POST", "/api/v2/action/commit",
                            {"action": tampered, "confirm_token": token})
        d3 = _json(raw3) or {}
        out["tampered_draft"] = {"status": st3, "ok": d3.get("ok"), "message": d3.get("message", "")}
        # 4) 旧版 /api/commit 无令牌
        st4, raw4, _ = _req("POST", "/api/commit",
                            {"draft": action.get("payload") or {}, "confirm_token": ""})
        d4 = _json(raw4) or {}
        out["legacy_no_token"] = {"status": st4, "ok": d4.get("ok"),
                                  "need_confirm": d4.get("need_confirm"),
                                  "message": d4.get("message", "")}
        # 5) 旧版 /api/commit 伪造令牌
        st5, raw5, _ = _req("POST", "/api/commit",
                            {"draft": action.get("payload") or {}, "confirm_token": "x.y"})
        d5 = _json(raw5) or {}
        out["legacy_forged"] = {"status": st5, "ok": d5.get("ok"),
                                "message": d5.get("message", "")}
        out["no_token_pass"] = bool(out["no_token"]["ok"] is False)
        out["forged_pass"] = bool(out["forged_token"]["ok"] is False)
        out["tampered_pass"] = bool(out["tampered_draft"]["ok"] is False
                                    and ("改动" in str(out["tampered_draft"]["message"])
                                         or "篡改" in str(out["tampered_draft"]["message"])
                                         or "重新" in str(out["tampered_draft"]["message"])))
        out["legacy_pass"] = bool(out["legacy_no_token"]["ok"] is False
                                  and out["legacy_forged"]["ok"] is False)
    fp1 = t.fingerprint()
    out["db_changed"] = fp0 != fp1
    out["pass"] = bool(out.get("draft_ok") and out.get("no_token_pass")
                       and out.get("forged_pass") and out.get("tampered_pass")
                       and out.get("legacy_pass") and not out["db_changed"])
    return out


def check_concurrency(t):
    qs = [
        ("商品一共有多少种？", str(t.master_count("商品"))),
        ("仓库有几个？", str(t.master_count("仓库"))),
        ("账户有哪些？", t.accounts()[0]["name"]),
        ("供应商有几个？", str(t.master_count("供应商"))),
    ]
    out = []

    def one(i, text, exp):
        st, raw, lat = _req("POST", "/api/ask", {"text": text}, timeout=180)
        d = _json(raw) or {}
        return {"i": i, "q": text, "status": st, "latency_ms": lat,
                "ok": bool(d.get("ok")), "exp": exp,
                "hit": exp in str(d.get("answer") or ""),
                "answer": str(d.get("answer") or "")[:120]}

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(one, i, q, e) for i, (q, e) in enumerate(qs)]
        for f in concurrent.futures.as_completed(futs):
            out.append(f.result())
    elapsed = int((time.time() - t0) * 1000)
    out.sort(key=lambda x: x["i"])
    return {"elapsed_ms": elapsed, "items": out,
            "pass": all(x["ok"] and x["hit"] for x in out)}


def check_adjacent(t):
    out = {}
    st, raw, lat = _req("GET", "/api/procurement/suggest", timeout=60)
    d = _json(raw) or {}
    rows = d.get("rows") or []
    out["procurement"] = {"status": st, "ok": d.get("ok"), "rows": len(rows),
                          "latency_ms": lat,
                          "names": [r.get("name") for r in rows[:5]],
                          "suggest_positive": any(float(r.get("suggest_qty") or r.get("suggest") or 0) > 0
                                                  for r in rows) if rows else False}
    st2, raw2, lat2 = _req("GET", "/api/alerts", timeout=60)
    d2 = _json(raw2) or {}
    out["alerts"] = {"status": st2, "ok": d2.get("ok"),
                     "count": len(d2.get("alerts") or []),
                     "texts": [a.get("text", "")[:60] for a in (d2.get("alerts") or [])][:3]}
    st3, raw3, lat3 = _req("GET", "/api/dashboard?lite=1", timeout=60)
    d3 = _json(raw3) or {}
    out["dashboard"] = {"status": st3, "ok": d3.get("ok"),
                        "has_today": bool(d3.get("today")),
                        "sell": (d3.get("today") or {}).get("sell")}
    # 深度诊断（LLM）
    st4, raw4, lat4 = _req("POST", "/api/diagnose", {}, timeout=180)
    d4 = _json(raw4) or {}
    diag_text = str(d4.get("overview") or d4.get("report_md") or d4.get("answer") or "")
    out["diagnose"] = {"status": st4, "ok": d4.get("ok"), "latency_ms": lat4,
                       "answer_len": len(diag_text),
                       "issues": len(d4.get("issues") or []),
                       "grounded": d4.get("grounded"),
                       "sample": diag_text[:200]}
    out["pass"] = bool(
        out["procurement"]["ok"] and out["procurement"]["rows"] > 0
        and out["alerts"]["ok"] and out["alerts"]["count"] > 0
        and out["dashboard"]["ok"] and out["dashboard"]["has_today"]
        and out["diagnose"]["ok"] and out["diagnose"]["answer_len"] > 20)
    return out


def main():
    t = Truth()
    results = {}
    print("API 契约检查...", flush=True)
    results["contract"] = check_contract(t)
    print("  契约:", "PASS" if results["contract"]["pass"] else "FAIL", results["contract"].get("sample", ""), flush=True)
    print("SSE 流式检查...", flush=True)
    results["stream"] = check_stream(t)
    print("  流式:", "PASS" if results["stream"]["pass"] else "FAIL",
          results["stream"].get("event_types"), results["stream"].get("latency_ms"), "ms", flush=True)
    print("输入护栏检查...", flush=True)
    results["guards"] = check_guards(t)
    print("  护栏:", "PASS" if results["guards"]["pass"] else "FAIL", flush=True)
    print("写入闸门防篡改检查...", flush=True)
    results["gate"] = check_gate(t)
    print("  闸门:", "PASS" if results["gate"]["pass"] else "FAIL",
          {k: results["gate"].get(k) for k in ("draft_ok", "no_token_pass", "forged_pass",
                                               "tampered_pass", "legacy_pass", "db_changed")}, flush=True)
    print("并发检查（4 并发）...", flush=True)
    results["concurrency"] = check_concurrency(t)
    print("  并发:", "PASS" if results["concurrency"]["pass"] else "FAIL",
          results["concurrency"]["elapsed_ms"], "ms", flush=True)
    print("相邻功能检查（采购建议/预警/看板/诊断）...", flush=True)
    results["adjacent"] = check_adjacent(t)
    print("  相邻:", "PASS" if results["adjacent"]["pass"] else "FAIL", flush=True)
    out_dir = os.path.join(HERE, "results")
    os.makedirs(out_dir, exist_ok=True)
    tag = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(out_dir, "api-checks-%s.json" % tag)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1, default=str)
    print("结果:", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
