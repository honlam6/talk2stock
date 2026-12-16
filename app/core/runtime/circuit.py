#!/usr/bin/env python3
"""工具错误分类器与逐工具熔断器（Circuit Breaker）。"""
import socket
import threading
import time
import urllib.error


def classify_tool_error(exc=None, data=None):
    """区分瞬态故障（可对只读工具安全重试/计入熔断）与确定性业务/校验错误。

    返回 `(error_code: str, is_transient: bool)`。
    """
    if isinstance(data, dict) and data.get("error_code"):
        code = str(data.get("error_code")).upper()
        if code in ("TIMEOUT", "UPSTREAM_5XX", "RATE_LIMIT", "NETWORK_ERROR"):
            return code, True
        if code in (
            "SCHEMA_VALIDATION_ERROR", "CIRCUIT_OPEN", "PERMISSION_DENIED",
            "DIRTY_DATA_ERROR", "UNKNOWN_TOOL", "BUSINESS_ERROR", "UPSTREAM_FAILED",
        ):
            return code, False

    if exc is not None:
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return "TIMEOUT", True
        if isinstance(exc, urllib.error.HTTPError):
            st = getattr(exc, "code", 0)
            if st == 429:
                return "RATE_LIMIT", True
            if 500 <= st <= 599:
                return "UPSTREAM_5XX", True
            if st in (401, 403):
                return "PERMISSION_DENIED", False
        if isinstance(exc, (ConnectionError, urllib.error.URLError, OSError)):
            return "NETWORK_ERROR", True

    msg = ""
    if exc is not None:
        msg = str(exc)
    elif isinstance(data, dict):
        msg = str(data.get("error") or data.get("message") or "")
    low = msg.lower()

    if any(k in low for k in ("timed out", "timeout", "超时")):
        return "TIMEOUT", True
    if any(k in low for k in ("http 500", "http 502", "http 503", "http 504", "502 bad gateway", "503 service", "504 gateway", "upstream 5", "status 500", "status=500", "status=502", "status=503")):
        return "UPSTREAM_5XX", True
    if "429" in low or "rate limit" in low or "限流" in low:
        return "RATE_LIMIT", True
    if any(k in low for k in ("connection refused", "connection reset", "broken pipe", "name resolution", "network is unreachable")):
        return "NETWORK_ERROR", True
    if any(k in low for k in ("权限", "无权", "forbidden", "unauthorized")):
        return "PERMISSION_DENIED", False
    return "BUSINESS_ERROR", False


class ToolCircuitBreaker(object):
    """线程安全的逐工具滑动熔断器（仅瞬态故障计数，业务报错绝不触发熔断）。

    隔离维度：`scope`（档案/租户/登录者），与外层工具名共同构成状态键；
    一个租户/档案的瞬态故障只熔断自己的工具状态，不会波及其他人。
    """

    def __init__(self, failure_threshold=3, reset_timeout_s=30.0):
        self._lock = threading.RLock()
        self.failure_threshold = max(1, int(failure_threshold or 3))
        self.reset_timeout_s = max(0.1, float(reset_timeout_s or 30.0))
        self._states = {}  # key -> {"failures": int, "state": "CLOSED"|"OPEN"|"HALF_OPEN", "opened_at": float}

    @staticmethod
    def _key(tool_name, scope=""):
        name = str(tool_name or "")
        sc = str(scope or "").strip()
        return sc + "::" + name if sc else name

    def configure(self, failure_threshold=None, reset_timeout_s=None):
        with self._lock:
            if failure_threshold is not None:
                try:
                    self.failure_threshold = max(1, int(failure_threshold or 3))
                except (TypeError, ValueError):
                    pass
            if reset_timeout_s is not None:
                try:
                    self.reset_timeout_s = max(0.1, float(reset_timeout_s or 30.0))
                except (TypeError, ValueError):
                    pass

    def allow(self, tool_name, scope=""):
        key = self._key(tool_name, scope)
        with self._lock:
            st = self._states.get(key)
            if not st or st["state"] == "CLOSED":
                return True, "CLOSED"
            if st["state"] == "OPEN":
                if (time.monotonic() - st["opened_at"]) >= self.reset_timeout_s:
                    st["state"] = "HALF_OPEN"
                    return True, "HALF_OPEN"
                return False, "OPEN"
            return True, st["state"]

    def record_success(self, tool_name, scope=""):
        key = self._key(tool_name, scope)
        with self._lock:
            self._states[key] = {"failures": 0, "state": "CLOSED", "opened_at": 0.0}

    def record_failure(self, tool_name, is_transient=True, scope=""):
        if not is_transient:
            return "CLOSED"
        key = self._key(tool_name, scope)
        with self._lock:
            st = self._states.setdefault(key, {"failures": 0, "state": "CLOSED", "opened_at": 0.0})
            if st["state"] == "HALF_OPEN":
                st["state"] = "OPEN"
                st["opened_at"] = time.monotonic()
                st["failures"] = self.failure_threshold
                return "OPEN"
            st["failures"] += 1
            if st["failures"] >= self.failure_threshold:
                st["state"] = "OPEN"
                st["opened_at"] = time.monotonic()
            return st["state"]

    def state_of(self, tool_name, scope=""):
        key = self._key(tool_name, scope)
        with self._lock:
            st = self._states.get(key)
            return st["state"] if st else "CLOSED"

    def reset(self):
        with self._lock:
            self._states.clear()


TOOL_CIRCUIT_BREAKER = ToolCircuitBreaker()
