#!/usr/bin/env python3
"""三维统一资源预算守卫：Token 上限 + 步数上限 + 墙钟截止时间。"""
import threading
import time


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
