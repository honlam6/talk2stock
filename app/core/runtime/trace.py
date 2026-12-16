#!/usr/bin/env python3
"""全链路可观测结构化 Trace：状态跃迁、路由决策、工具调用、校验与降级记录。"""
import secrets
import threading
import time

_SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "password", "passwd", "secret",
    "confirm_token", "token", "authorization", "cookie",
})


def _sanitize(val, depth=0, max_str=240, max_list=12):
    if depth > 6:
        return "..."
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val if len(val) <= max_str else (val[:max_str] + "...[trunc]")
    if isinstance(val, dict):
        out = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 20:
                out["_truncated_keys"] = len(val) - idx
                break
            ks = str(k)
            if ks.lower() in _SENSITIVE_KEYS:
                out[ks] = "***" if v else ""
            else:
                out[ks] = _sanitize(v, depth + 1, max_str=max_str, max_list=max_list)
        return out
    if isinstance(val, (list, tuple)):
        out = [_sanitize(x, depth + 1, max_str=max_str, max_list=max_list) for x in val[:max_list]]
        if len(val) > max_list:
            out.append({"_truncated_items": len(val) - max_list})
        return out
    return str(val)[:max_str]


class RunTrace(object):
    """线程安全的全链路追踪对象。"""

    def __init__(self, text="", operator="", fsm=None):
        self._lock = threading.RLock()
        self.trace_id = f"tr_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        self.started_at = time.time()
        self.started_mono = time.monotonic()
        self.fsm = fsm
        self.request = {
            "text": str(text or "")[:300],
            "operator": str(operator or ""),
        }
        self.route = {}
        self.plan = None
        self.spans = []
        self.tool_calls = []
        self.verifications = []
        self.degradations = []

    def new_span(self, domain="", mode="single", step_no=None, goal=""):
        with self._lock:
            span_id = f"sp_{len(self.spans) + 1}_{domain or 'core'}"
            rec = {
                "span_id": span_id,
                "step_no": step_no,
                "domain": str(domain or ""),
                "mode": str(mode or "single"),
                "goal": str(goal or "")[:160],
                "status": "running",
                "latency_ms": 0,
                "tokens": {},
                "error_code": "",
                "upstream_blocked": False,
                "started_ms": int((time.monotonic() - self.started_mono) * 1000),
            }
            self.spans.append(rec)
            return span_id

    def finish_span(self, span_id, status="ok", latency_ms=0, tokens=None,
                    error_code="", upstream_blocked=False):
        with self._lock:
            for sp in self.spans:
                if sp.get("span_id") == span_id:
                    sp["status"] = str(status or "ok")
                    sp["latency_ms"] = int(latency_ms or 0)
                    if isinstance(tokens, dict):
                        sp["tokens"] = {
                            "prompt": int(tokens.get("prompt") or 0),
                            "completion": int(tokens.get("completion") or 0),
                            "reasoning": int(tokens.get("reasoning") or 0),
                            "cached": int(tokens.get("cached_tokens") or tokens.get("cached") or 0),
                        }
                    sp["error_code"] = str(error_code or "")
                    sp["upstream_blocked"] = bool(upstream_blocked)
                    break

    def record_route(self, route_dict):
        with self._lock:
            self.route = _sanitize(route_dict or {})

    def record_plan(self, plan):
        with self._lock:
            if not isinstance(plan, dict):
                self.plan = None
                return
            self.plan = {
                "source": str(plan.get("source") or ""),
                "domains": list(plan.get("domains") or []),
                "steps": [
                    {
                        "step": s.get("step"),
                        "domain": s.get("domain"),
                        "mode": s.get("mode"),
                        "depends_on": list(s.get("depends_on") or []),
                        "optional_condition": str(s.get("optional_condition") or ""),
                    }
                    for s in (plan.get("steps") or []) if isinstance(s, dict)
                ],
            }

    def record_tool_call(self, entry):
        with self._lock:
            self.tool_calls.append(_sanitize(entry or {}))

    def record_verification(self, check, passed, action="pass", detail=None):
        with self._lock:
            self.verifications.append({
                "check": str(check or ""),
                "passed": bool(passed),
                "action": str(action or "pass"),
                "detail": _sanitize(detail) if detail is not None else None,
            })

    def record_degradation(self, code, reason="", detail=None):
        with self._lock:
            self.degradations.append({
                "code": str(code or ""),
                "reason": str(reason or ""),
                "detail": _sanitize(detail) if detail is not None else None,
                "elapsed_ms": int((time.monotonic() - self.started_mono) * 1000),
            })

    def to_dict(self, budget=None):
        with self._lock:
            out = {
                "trace_id": self.trace_id,
                "started_at": round(self.started_at, 3),
                "total_ms": int((time.monotonic() - self.started_mono) * 1000),
                "request": dict(self.request),
                "fsm": self.fsm.snapshot() if self.fsm is not None else None,
                "route": dict(self.route),
                "plan": self.plan,
                "spans": [dict(s) for s in self.spans],
                "tool_calls": [dict(c) for c in self.tool_calls],
                "verifications": [dict(v) for v in self.verifications],
                "degradations": [dict(d) for d in self.degradations],
            }
            if budget is not None and hasattr(budget, "snapshot"):
                out["budget"] = budget.snapshot()
            return out
