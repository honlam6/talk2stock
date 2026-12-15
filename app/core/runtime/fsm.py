#!/usr/bin/env python3
"""确定性编排有限状态机（FSM）。

所有请求编排严格按预定义状态机流转，非法跃迁在代码层直接拒绝，
任何终态都包含完整的跃迁轨迹与耗时，便于 1 分钟内定位根因。
"""
import threading
import time


class FSMState(object):
    INIT = "INIT"
    GUARD_CHECK = "GUARD_CHECK"
    ROUTING = "ROUTING"
    PLANNING = "PLANNING"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    DEGRADED = "DEGRADED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


TERMINAL_STATES = frozenset({
    FSMState.COMPLETED,
    FSMState.DEGRADED,
    FSMState.REJECTED,
    FSMState.FAILED,
})

ALLOWED_TRANSITIONS = {
    FSMState.INIT: frozenset({FSMState.GUARD_CHECK, FSMState.FAILED}),
    FSMState.GUARD_CHECK: frozenset({FSMState.ROUTING, FSMState.REJECTED, FSMState.FAILED}),
    FSMState.ROUTING: frozenset({
        FSMState.PLANNING, FSMState.EXECUTING, FSMState.VERIFYING,
        FSMState.COMPLETED, FSMState.REJECTED, FSMState.DEGRADED, FSMState.FAILED,
    }),
    FSMState.PLANNING: frozenset({
        FSMState.EXECUTING, FSMState.COMPLETED, FSMState.DEGRADED,
        FSMState.REJECTED, FSMState.FAILED,
    }),
    FSMState.EXECUTING: frozenset({FSMState.VERIFYING, FSMState.DEGRADED, FSMState.FAILED}),
    FSMState.VERIFYING: frozenset({FSMState.COMPLETED, FSMState.DEGRADED, FSMState.FAILED}),
    FSMState.COMPLETED: frozenset(),
    FSMState.DEGRADED: frozenset(),
    FSMState.REJECTED: frozenset(),
    FSMState.FAILED: frozenset(),
}


class InvalidTransitionError(RuntimeError):
    """非法 FSM 状态跃迁异常。"""


class OrchestrationFSM(object):
    """线程安全的请求级编排状态机。"""

    def __init__(self, initial=FSMState.INIT):
        self._lock = threading.RLock()
        self._state = str(initial)
        self._started_mono = time.monotonic()
        self._transitions = []

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def is_terminal(self):
        with self._lock:
            return self._state in TERMINAL_STATES

    def transition(self, to_state, reason="", detail=None):
        """校验并执行状态跃迁，返回目标状态。"""
        target = str(to_state)
        with self._lock:
            allowed = ALLOWED_TRANSITIONS.get(self._state, frozenset())
            if target not in allowed:
                raise InvalidTransitionError(
                    f"非法状态跃迁: {self._state} -> {target} (reason={reason})"
                )
            now_mono = time.monotonic()
            rec = {
                "seq": len(self._transitions) + 1,
                "from_state": self._state,
                "to_state": target,
                "reason": str(reason or ""),
                "elapsed_ms": int((now_mono - self._started_mono) * 1000),
                "ts": round(time.time(), 3),
            }
            if detail is not None:
                rec["detail"] = detail
            self._transitions.append(rec)
            self._state = target
            return self._state

    def force_terminal(self, to_state=FSMState.FAILED, reason="", detail=None):
        """异常兜底安全进入终态；若已在终态则静默返回当前终态。"""
        target = str(to_state)
        if target not in TERMINAL_STATES:
            target = FSMState.FAILED
        with self._lock:
            if self._state in TERMINAL_STATES:
                return self._state
            now_mono = time.monotonic()
            rec = {
                "seq": len(self._transitions) + 1,
                "from_state": self._state,
                "to_state": target,
                "reason": str(reason or "force_terminal"),
                "elapsed_ms": int((now_mono - self._started_mono) * 1000),
                "ts": round(time.time(), 3),
                "forced": True,
            }
            if detail is not None:
                rec["detail"] = detail
            self._transitions.append(rec)
            self._state = target
            return self._state

    def snapshot(self):
        with self._lock:
            return {
                "state": self._state,
                "terminal": self._state in TERMINAL_STATES,
                "total_ms": int((time.monotonic() - self._started_mono) * 1000),
                "transitions": [dict(t) for t in self._transitions],
            }
