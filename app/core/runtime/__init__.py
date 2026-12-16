#!/usr/bin/env python3
"""Omni 确定性工程运行态基础设施（FSM / 预算 / 链路追踪 / 参数校验 / 熔断 / 验证门）。"""
from .budget import (
    CancelToken,
    ExecutionBudget,
    UsageLedger,
    cancel_current,
    current_cancel_token,
    current_usage_ledger,
    is_cancelled,
    reset_cancel_token,
    reset_usage_ledger,
    set_cancel_token,
    set_usage_ledger,
)
from .circuit import TOOL_CIRCUIT_BREAKER, ToolCircuitBreaker, classify_tool_error
from .executor import (
    LoopDetector,
    execute_readonly_parallel,
    execute_tool_with_guard,
    sanitize_tool_output,
)
from .fsm import ALLOWED_TRANSITIONS, TERMINAL_STATES, FSMState, InvalidTransitionError, OrchestrationFSM
from . import stage_bus, trace_store
from .trace import RunTrace
from .validator import validate_tool_args
from .verifier import (
    check_zero_obs_fabrication,
    guard_write_completion_claim,
    verify_dag_grounding,
    verify_final_response,
)

__all__ = [
    "FSMState",
    "TERMINAL_STATES",
    "ALLOWED_TRANSITIONS",
    "InvalidTransitionError",
    "OrchestrationFSM",
    "ExecutionBudget",
    "UsageLedger",
    "CancelToken",
    "current_usage_ledger",
    "set_usage_ledger",
    "reset_usage_ledger",
    "current_cancel_token",
    "set_cancel_token",
    "reset_cancel_token",
    "is_cancelled",
    "cancel_current",
    "RunTrace",
    "stage_bus",
    "trace_store",
    "validate_tool_args",
    "classify_tool_error",
    "ToolCircuitBreaker",
    "TOOL_CIRCUIT_BREAKER",
    "LoopDetector",
    "sanitize_tool_output",
    "execute_tool_with_guard",
    "execute_readonly_parallel",
    "check_zero_obs_fabrication",
    "guard_write_completion_claim",
    "verify_dag_grounding",
    "verify_final_response",
]
