#!/usr/bin/env python3
"""鉴权 / 权限隔离 / 隔离性检查（临时启动独立服务实例，不干扰 8090）。"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
from truth import Truth  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(base, method, path, body=None, token="", timeout=120):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(base + path, data=data, headers=h, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw, int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), int((time.time() - t0) * 1000)
    except Exception as e:
        return 0, str(e), int((time.time() - t0) * 1000)


def j(raw):
    try:
        return json.loads(raw)
    except Exception:
        return {}


def main():
    t = Truth()
    port = free_port()
    tmp = tempfile.mkdtemp(prefix="audit_auth_")
    env = os.environ.copy()
    env["PORT"] = str(port)
    env["T2S_REQUIRE_AUTH"] = "1"
    env["T2S_DATA_DIR"] = tmp
    for ln in open(os.path.join(ROOT, "app", ".env"), encoding="utf-8"):
        ln = ln.strip()
        if ln.startswith("T2S_KEY_") and "=" in ln:
            k, v = ln.split("=", 1)
            env[k] = v
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "server.py")],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = {"port": port}
    try:
        base = "http://127.0.0.1:%d" % port
        up = False
        for _ in range(40):
            st, raw, _ = req(base, "GET", "/api/health", timeout=2)
            if st == 200:
                up = True
                break
            time.sleep(0.4)
        out["up"] = up
        if not up:
            return out
        st1, raw1, _ = req(base, "POST", "/api/ask", {"text": "商品一共有多少种？"})
        d1 = j(raw1)
        out["unauth_ask"] = {"status": st1, "ok": d1.get("ok"), "need_auth": d1.get("need_auth"),
                             "message": d1.get("message", "")}
        st2, raw2, _ = req(base, "GET", "/api/config/llm")
        out["unauth_config"] = {"status": st2, "body": raw2[:120]}
        pwd = ""
        for ln in open(os.path.join(ROOT, "app", ".env"), encoding="utf-8"):
            if ln.strip().startswith("T2S_ERP_PASS="):
                pwd = ln.split("=", 1)[1].strip()
        st3, raw3, _ = req(base, "POST", "/api/auth/login", {"login_name": "jsh", "password": pwd})
        d3 = j(raw3)
        tok = str(d3.get("token") or "")
        out["login_jsh"] = {"status": st3, "ok": d3.get("ok"), "role": d3.get("role"),
                            "login": d3.get("login"), "message": d3.get("message", ""),
                            "token_present": bool(tok)}
        if tok:
            for name, method, path, body in (
                    ("config_llm", "GET", "/api/config/llm", None),
                    ("daily_agent", "GET", "/api/daily/agent", None),
                    ("traces", "GET", "/api/v2/traces", None)):
                st, raw, _ = req(base, method, path, body, token=tok)
                d = j(raw)
                out["member_" + name] = {"status": st, "ok": d.get("ok"),
                                         "need_admin": d.get("need_admin"),
                                         "message": str(d.get("message") or "")[:120]}
            st4, raw4, lat = req(base, "POST", "/api/ask", {"text": "商品一共有多少种？"}, token=tok)
            d4 = j(raw4)
            out["member_ask"] = {"status": st4, "ok": d4.get("ok"), "latency_ms": lat,
                                 "has_expected": str(t.master_count("商品")) in str(d4.get("answer") or ""),
                                 "answer": str(d4.get("answer") or "")[:160]}
            req(base, "POST", "/api/conversations",
                {"action": "upsert", "id": "audit_c1", "title": "审计会话A",
                 "turns": [{"kind": "user", "text": "秘密报价A"}]}, token=tok)
            st5, raw5, _ = req(base, "GET", "/api/conversations?id=audit_c1", token=tok)
            out["own_conversation"] = {"status": st5, "ok": j(raw5).get("ok")}
            st6, raw6, _ = req(base, "GET", "/api/conversations?id=audit_c1")
            out["unauth_conversation"] = {"status": st6}
            st7, raw7, _ = req(base, "POST", "/api/auth/login",
                               {"login_name": "test123", "password": pwd})
            d7 = j(raw7)
            out["login_test123"] = {"status": st7, "ok": d7.get("ok"), "role": d7.get("role"),
                                    "message": d7.get("message", "")}
            tok2 = str(d7.get("token") or "")
            if tok2:
                st8, raw8, _ = req(base, "GET", "/api/conversations?id=audit_c1", token=tok2)
                out["cross_user_conversation"] = {"status": st8, "ok": j(raw8).get("ok"),
                                                  "message": str(j(raw8).get("message") or "")[:120]}
        out["pass"] = bool(
            out.get("unauth_ask", {}).get("status") == 401
            and out.get("unauth_config", {}).get("status") == 401
            and out.get("login_jsh", {}).get("ok")
            and out.get("member_ask", {}).get("ok")
            and out.get("member_config_llm", {}).get("status") == 403
            and out.get("member_daily_agent", {}).get("status") == 403
            and out.get("member_traces", {}).get("status") == 403
            and (not out.get("login_test123", {}).get("ok")
                 or out.get("cross_user_conversation", {}).get("ok") is False))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    path = os.path.join(HERE, "results", "auth-checks-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    print("结果:", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
