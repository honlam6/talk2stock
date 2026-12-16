#!/usr/bin/env python3
"""三维统一资源预算守卫：Token 上限 + 步数上限 + 墙钟截止时间。

补充（v8 运行时健壮性）：
- `UsageLedger`：单请求级 token 成本账本（agent 循环调用 + 工具内 LLM 调用统一记账，
  prompt/completion/reasoning/cached/estimated 全量透传）；
- `CancelToken` / ContextVar：客户端断开或事件推送失败时向循环与工具执行器传播取消信号。
"""
import contextvars
import threading
import time


class UsageLedger(object):
    """单请求 token 账本（线程安全）。所有 LLM 调用（含工具内部解析/改单）都应记到这里。"""

    def __init__(self, budget=None):
        self._lock = threading.RLock()
        self.budget = budget
        self.prompt = 0
        self.completion = 0
        self.reasoning = 0
        self.cached = 0
        self.calls = 0
        self.estimated = False
        self.by_purpose = {}

    @staticmethod
    def _int(usage, *keys):
        for k in keys:
            if isinstance(usage, dict) and usage.get(k) is not None:
                try:
                    return max(0, int(usage.get(k) or 0))
                except (TypeError, ValueError):
                    return 0
        return 0

    def record(self, usage, purpose="", latency_ms=0):
        """记录一次 LLM 调用；同时从同一预算池扣减（budget.consume 幂等于此账本）。"""
        if not isinstance(usage, dict):
            return
        pt = self._int(usage, "prompt_tokens", "prompt")
        ct = self._int(usage, "completion_tokens", "completion")
        rt = self._int(usage, "reasoning_tokens", "reasoning")
        ca = self._int(usage, "cached_tokens", "cached")
        est = bool(usage.get("estimated"))
        p = str(purpose or "unknown")
        with self._lock:
            self.prompt += pt
            self.completion += ct
            self.reasoning += rt
            self.cached += ca
            self.calls += 1
            self.estimated = self.estimated or est
            agg = self.by_purpose.setdefault(p, {
                "calls": 0, "prompt": 0, "completion": 0,
                "reasoning": 0, "cached": 0, "latency_ms": 0,
            })
            agg["calls"] += 1
            agg["prompt"] += pt
            agg["completion"] += ct
            agg["reasoning"] += rt
            agg["cached"] += ca
            try:
                agg["latency_ms"] += max(0, int(latency_ms or 0))
            except (TypeError, ValueError):
                pass
            budget = self.budget
        if budget is not None and (pt or ct):
            budget.consume({"prompt_tokens": pt, "completion_tokens": ct})

    def snapshot(self):
        with self._lock:
            return {
                "prompt": self.prompt,
                "completion": self.completion,
                "reasoning": self.reasoning,
                "reasoning_tokens": self.reasoning,
                "cached": self.cached,
                "cached_tokens": self.cached,
                "estimated": bool(self.estimated),
                "calls": self.calls,
                "total": self.prompt + self.completion,
            }

    def total_tokens(self):
        with self._lock:
            return self.prompt + self.completion


class CancelToken(object):
    """轻量取消令牌：可跨线程共享。"""

    def __init__(self):
        self._event = threading.Event()

    def cancel(self, reason=""):
        self.reason = str(reason or "")
        self._event.set()

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        return self._event.wait(timeout)


_CURRENT_LEDGER = contextvars.ContextVar("t2s_usage_ledger", default=None)
_CURRENT_CANCEL = contextvars.ContextVar("t2s_cancel_token", default=None)


def current_usage_ledger():
    return _CURRENT_LEDGER.get()


def set_usage_ledger(ledger):
    return _CURRENT_LEDGER.set(ledger)


def reset_usage_ledger(token):
    try:
        _CURRENT_LEDGER.reset(token)
    except Exception:
        _CURRENT_LEDGER.set(None)


def current_cancel_token():
    return _CURRENT_CANCEL.get()


def set_cancel_token(tok):
    return _CURRENT_CANCEL.set(tok)


def reset_cancel_token(token):
    try:
        _CURRENT_CANCEL.reset(token)
    except Exception:
        _CURRENT_CANCEL.set(None)


def is_cancelled():
    tok = _CURRENT_CANCEL.get()
    return bool(tok is not None and tok.is_set())


def cancel_current(reason=""):
    """标记当前请求已取消（供事件/SSE 写失败时调用）。"""
    tok = _CURRENT_CANCEL.get()
    if tok is not None:
        tok.cancel(reason)
    return bool(tok is not None)


class ExecutionBudget(object):
    """线程安全的请求级预算池，兼容旧版 _TokenBudget 接口。"""

    def __init__(self, token_limit=24000, spent=0, wall_timeout_s=60.0, max_steps=12, limit=None):
        self._lock = threading.RLock()
        eff_limit = token_limit if limit is None else limit
        self.limit = max(1000, int(eff_limit or 24000))
        self.spent = max(0, int(spent or 0))
        self.max_steps = max(1, int(max_steps or 12))
        self.steps_used = 0
        self.wall_timeout_s = max(0.05, float(wall_timeout_s or 60.0))
        self.started_at = time.monotonic()
        self.deadline_at = self.started_at + self.wall_timeout_s
        self.ledger = UsageLedger(self)

    def get_ledger(self):
        return self.ledger

    def consume(self, usage):
        if not isinstance(usage, dict):
            return
        pt = int(usage.get("prompt_tokens") if "prompt_tokens" in usage else (usage.get("prompt") or 0))
        ct = int(usage.get("completion_tokens") if "completion_tokens" in usage else (usage.get("completion") or 0))
        delta = max(0, pt) + max(0, ct)
        with self._lock:
            self.spent += delta

    def record_step(self, n=1):
        with self._lock:
            self.steps_used += max(0, int(n or 0))

    def remaining_tokens(self):
        with self._lock:
            return max(0, self.limit - self.spent)

    def remaining(self):
        """兼容 _TokenBudget.remaining()."""
        return self.remaining_tokens()

    def remaining_steps(self):
        with self._lock:
            return max(0, self.max_steps - self.steps_used)

    def deadline_monotonic(self):
        with self._lock:
            return self.deadline_at

    def remaining_wall_s(self):
        with self._lock:
            return max(0.0, self.deadline_at - time.monotonic())

    def token_exhausted(self):
        with self._lock:
            return self.spent >= self.limit

    def wall_exhausted(self):
        with self._lock:
            return time.monotonic() >= self.deadline_at

    def steps_exhausted(self):
        with self._lock:
            return self.steps_used >= self.max_steps

    def exhausted(self):
        """Token 耗尽或墙钟到期即判定预算耗尽（单步 max_steps 由循环各自判断）。"""
        with self._lock:
            return (self.spent >= self.limit) or (time.monotonic() >= self.deadline_at)

    def exhaustion_reason(self):
        with self._lock:
            if time.monotonic() >= self.deadline_at:
                return "WALL_TIMEOUT"
            if self.spent >= self.limit:
                return "TOKEN_BUDGET_EXHAUSTED"
            if self.steps_used >= self.max_steps:
                return "MAX_STEPS_EXCEEDED"
            return ""

    def upgrade_token_limit(self, new_limit):
        with self._lock:
            self.limit = max(self.limit, max(1000, int(new_limit or self.limit)))

    def upgrade_limit(self, new_limit):
        """兼容 _TokenBudget.upgrade_limit()."""
        self.upgrade_token_limit(new_limit)

    def upgrade_wall_timeout(self, new_timeout_s):
        try:
            nt = max(0.05, float(new_timeout_s or self.wall_timeout_s))
        except (TypeError, ValueError):
            return
        with self._lock:
            if nt > self.wall_timeout_s:
                self.wall_timeout_s = nt
                self.deadline_at = self.started_at + nt

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            return {
                "token_limit": self.limit,
                "tokens_spent": self.spent,
                "remaining_tokens": max(0, self.limit - self.spent),
                "wall_timeout_s": round(self.wall_timeout_s, 3),
                "elapsed_s": round(max(0.0, now - self.started_at), 3),
                "remaining_wall_s": round(max(0.0, self.deadline_at - now), 3),
                "max_steps": self.max_steps,
                "steps_used": self.steps_used,
                "exhausted_reason": self.exhaustion_reason(),
            }
