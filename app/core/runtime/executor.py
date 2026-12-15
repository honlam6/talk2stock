#!/usr/bin/env python3
"""六级工具执行中间件管道：
1. 未知工具拦截；
2. 滑动窗口循环检测（防同参连调 & A->B->A->B 乒乓循环）；
3. 运行时 JSON Schema 强校验（拦截缺参/错类型/非法枚举，不进 handler）；
4. 逐工具熔断器（仅瞬态故障计数）；
5. 非阻塞守护线程单工具超时隔离 + 脏数据净化 + 只读受控重试（写工具永不自动重试）；
6. 结构化写入全链路 Trace。
"""
import concurrent.futures
import json
import math
import threading
import time

from .circuit import TOOL_CIRCUIT_BREAKER, classify_tool_error
from .validator import validate_tool_args


def _emit_safe(on_event, evt):
    if on_event is None:
        return
    try:
        on_event(evt)
    except Exception:
        pass


def _args_sig(name, args):
    try:
        canon = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        canon = repr(args)
    return (str(name or ""), canon)


class LoopDetector(object):
    """滑动窗口循环检测器：拦截连续重复及 A->B->A->B 乒乓死循环。"""

    def __init__(self, max_same_sig=2, window_size=8):
        self._lock = threading.RLock()
        self.max_same_sig = max(2, int(max_same_sig or 2))
        self.window_size = max(2, int(window_size or 8))
        self._recent = []      # list[(tool, canon_args)]
        self._cache = {}       # sig -> (data, note, ok)
        self.loop_breaks = 0

    def check(self, name, args):
        sig = _args_sig(name, args)
        with self._lock:
            count = sum(1 for item in self._recent[-self.window_size:] if item == sig)
            if count >= (self.max_same_sig - 1) and sig in self._cache:
                # 若最近一次也是相同签名，或近期窗口内已达到上限，判定循环
                if (self._recent and self._recent[-1] == sig) or count >= 1:
                    self.loop_breaks += 1
                    return True, self._cache[sig]
            return False, None

    def record(self, name, args, data, note, ok):
        sig = _args_sig(name, args)
        with self._lock:
            self._recent.append(sig)
            if len(self._recent) > self.window_size * 2:
                self._recent = self._recent[-self.window_size:]
            self._cache[sig] = (data, note, ok)


def _has_nonfinite_float(obj, depth=0):
    if depth > 6:
        return False
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_nonfinite_float(v, depth + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_nonfinite_float(x, depth + 1) for x in obj)
    return False


def _clean_json_val(obj, depth=0):
    if depth > 6:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _clean_json_val(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean_json_val(x, depth + 1) for x in obj]
    return obj


def sanitize_tool_output(raw):
    """校验并净化工具返回值，防止 None / 非元组 / NaN-Inf / 不可序列化脏数据炸穿主循环。

    返回 `(data, note, extra, ok)`。
    """
    extra = None
    if isinstance(raw, tuple):
        if len(raw) == 3:
            data, note, extra = raw
        elif len(raw) == 2:
            data, note = raw
        else:
            return (
                {"error": f"工具返回元组长度非法（{len(raw)}）", "error_code": "DIRTY_DATA_ERROR"},
                None,
                None,
                False,
            )
    else:
        return (
            {"error": f"工具返回格式异常（期望 tuple，实际 {type(raw).__name__}）", "error_code": "DIRTY_DATA_ERROR"},
            None,
            None,
            False,
        )

    if data is None:
        return (
            {"error": "工具返回空结果（脏数据已拦截）", "error_code": "DIRTY_DATA_ERROR"},
            None,
            None,
            False,
        )

    if _has_nonfinite_float(data):
        return (
            {"error": "工具返回包含非有限数值（NaN/Infinity 脏数据已拦截）", "error_code": "DIRTY_DATA_ERROR"},
            None,
            None,
            False,
        )

    data_clean = _clean_json_val(data)
    try:
        json.dumps(data_clean, ensure_ascii=False, allow_nan=False, default=str)
    except (TypeError, ValueError) as e:
        return (
            {"error": f"工具返回不可序列化脏数据：{str(e)[:120]}", "error_code": "DIRTY_DATA_ERROR"},
            None,
            None,
            False,
        )

    ok = not (isinstance(data_clean, dict) and data_clean.get("error"))
    return data_clean, note, extra, ok


def _run_with_timeout(fn, timeout_s):
    """在独立 daemon 线程中执行单次工具调用，超时立即返回而不挂死主请求。"""
    tlim = max(0.05, float(timeout_s or 25.0))
    done = threading.Event()
    box = {}

    def _target():
        try:
            box["result"] = fn()
        except BaseException as e:
            box["exc"] = e
        finally:
            done.set()

    th = threading.Thread(target=_target, daemon=True)
    th.start()
    if not done.wait(timeout=tlim):
        raise TimeoutError(f"工具执行超时（>{tlim:.2f}s）")
    if "exc" in box:
        raise box["exc"]
    return box.get("result")


def _record_trace_call(trace, span_id, name, tool, args, ok, attempts, error_code="",
                       val_errs=None, circuit_state="CLOSED", lat_ms=0, data=None,
                       reused=False, loop_detected=False):
    if trace is None or not hasattr(trace, "record_tool_call"):
        return
    summary = ""
    if isinstance(data, dict):
        if data.get("error"):
            summary = f"error: {str(data.get('error'))[:120]}"
        elif data.get("drafted"):
            summary = f"drafted={data.get('kind')} risk={data.get('risk')}"
        elif "total_count" in data:
            summary = f"total_count={data.get('total_count')}"
        elif "count" in data:
            summary = f"count={data.get('count')}"
        else:
            summary = f"keys={list(data.keys())[:6]}"
    elif isinstance(data, list):
        summary = f"list(len={len(data)})"
    trace.record_tool_call({
        "span_id": str(span_id or ""),
        "tool": str(name or ""),
        "read_only": bool((tool or {}).get("read_only", True)),
        "risk": str((tool or {}).get("risk") or "L0"),
        "args": args,
        "validation_ok": not bool(val_errs),
        "validation_errors": list(val_errs or []),
        "attempts": int(attempts or 0),
        "retries": max(0, int(attempts or 1) - 1) if not reused else 0,
        "circuit_state": str(circuit_state or "CLOSED"),
        "reused": bool(reused),
        "loop_detected": bool(loop_detected),
        "ok": bool(ok),
        "error_code": str(error_code or ""),
        "latency_ms": int(lat_ms or 0),
        "output_summary": summary,
    })


def execute_tool_with_guard(name, args, tool, on_event=None, budget=None, trace=None,
                            span_id="", tool_timeout_s=25.0, max_retries=2,
                            circuit_breaker=None, loop_detector=None):
    """六级防御管道执行单个工具。

    返回 `(data, note, extra, ok, lat_ms, meta_dict)`。
    """
    t_all = time.time()
    breaker = circuit_breaker if circuit_breaker is not None else TOOL_CIRCUIT_BREAKER

    if not tool:
        data = {"error": f"未知工具：{name}", "error_code": "UNKNOWN_TOOL"}
        meta = {"reused": False, "loop_detected": False, "attempts": 0, "retries": 0,
                "error_code": "UNKNOWN_TOOL", "validation_errors": [], "circuit_state": "CLOSED"}
        _record_trace_call(trace, span_id, name, {}, args, False, 0, "UNKNOWN_TOOL", data=data)
        return data, None, None, False, 0, meta

    if loop_detector is not None:
        is_loop, cached = loop_detector.check(name, args)
        if is_loop and cached is not None:
            d_c, n_c, ok_c = cached
            meta = {"reused": True, "loop_detected": True, "attempts": 0, "retries": 0,
                    "error_code": "", "validation_errors": [], "circuit_state": breaker.state_of(name)}
            _record_trace_call(trace, span_id, name, tool, args, ok_c, 0,
                               reused=True, loop_detected=True, data=d_c)
            return d_c, n_c, None, ok_c, 0, meta

    schema = tool.get("args_schema")
    v_ok, cleaned_args, v_errs = validate_tool_args(schema, args)
    if not v_ok:
        data = {
            "error": "参数校验失败：" + "；".join(v_errs),
            "error_code": "SCHEMA_VALIDATION_ERROR",
            "validation_errors": v_errs,
        }
        lat_ms = int((time.time() - t_all) * 1000)
        meta = {"reused": False, "loop_detected": False, "attempts": 0, "retries": 0,
                "error_code": "SCHEMA_VALIDATION_ERROR", "validation_errors": v_errs,
                "circuit_state": breaker.state_of(name)}
        _record_trace_call(trace, span_id, name, tool, args, False, 0,
                           "SCHEMA_VALIDATION_ERROR", val_errs=v_errs, lat_ms=lat_ms, data=data)
        return data, None, None, False, lat_ms, meta

    allowed, c_state = breaker.allow(name)
    if not allowed:
        data = {
            "error": f"工具 {name} 连续故障已触发熔断保护，请稍后重试或改用其他途径",
            "error_code": "CIRCUIT_OPEN",
        }
        lat_ms = int((time.time() - t_all) * 1000)
        meta = {"reused": False, "loop_detected": False, "attempts": 0, "retries": 0,
                "error_code": "CIRCUIT_OPEN", "validation_errors": [], "circuit_state": c_state}
        _record_trace_call(trace, span_id, name, tool, cleaned_args, False, 0,
                           "CIRCUIT_OPEN", circuit_state=c_state, lat_ms=lat_ms, data=data)
        return data, None, None, False, lat_ms, meta

    read_only = bool(tool.get("read_only", True))
    # 红线：写操作（L1/L2/L3）永不自动重试，防止重复建单或变更！
    allowed_retries = max(0, int(max_retries or 0)) if read_only else 0

    _emit_safe(on_event, {"type": "action", "tool": name, "args": cleaned_args})

    attempts = 0
    last_data, last_note, last_extra, last_ok, last_code = None, None, None, False, ""
    while True:
        if budget is not None and hasattr(budget, "wall_exhausted") and budget.wall_exhausted():
            last_code = "WALL_TIMEOUT"
            last_data = {"error": "请求总耗时已达上限，已停止工具调用", "error_code": "WALL_TIMEOUT"}
            last_note, last_extra, last_ok = None, None, False
            break

        attempts += 1
        per_timeout = max(0.05, float(tool_timeout_s or 25.0))
        if budget is not None and hasattr(budget, "remaining_wall_s"):
            rem_s = budget.remaining_wall_s()
            per_timeout = min(per_timeout, max(0.05, rem_s))

        try:
            raw = _run_with_timeout(lambda: tool["run"](cleaned_args), per_timeout)
            data, note, extra, ok = sanitize_tool_output(raw)
            if ok:
                breaker.record_success(name)
                last_data, last_note, last_extra, last_ok, last_code = data, note, extra, True, ""
                break
            err_code, is_transient = classify_tool_error(data=data)
            last_data, last_note, last_extra, last_ok, last_code = data, note, extra, False, err_code
            if isinstance(last_data, dict) and not last_data.get("error_code"):
                last_data = dict(last_data, error_code=err_code)
            if is_transient:
                breaker.record_failure(name, is_transient=True)
        except Exception as e:
            # 保留上层预算耗尽异常直接穿透语义（如有）
            if e.__class__.__name__ == "_BudgetExhaustedError":
                raise
            err_code, is_transient = classify_tool_error(exc=e)
            last_data = {"error": str(e)[:200], "error_code": err_code}
            last_note, last_extra, last_ok, last_code = None, None, False, err_code
            if is_transient:
                breaker.record_failure(name, is_transient=True)

        if (not read_only) or (not is_transient) or (attempts > allowed_retries):
            break
        if breaker.allow(name)[0] is False:
            break
        backoff = min(0.15 * (2 ** (attempts - 1)), 1.0)
        if budget is not None and hasattr(budget, "remaining_wall_s"):
            rem = budget.remaining_wall_s()
            if rem <= 0.05:
                break
            backoff = min(backoff, max(0.01, rem - 0.02))
        time.sleep(backoff)

    lat_ms = int((time.time() - t_all) * 1000)
    if loop_detector is not None:
        loop_detector.record(name, args, last_data, last_note, last_ok)

    cur_circuit = breaker.state_of(name)
    meta = {
        "reused": False,
        "loop_detected": False,
        "attempts": attempts,
        "retries": max(0, attempts - 1),
        "error_code": last_code,
        "validation_errors": [],
        "circuit_state": cur_circuit,
    }
    _record_trace_call(
        trace, span_id, name, tool, cleaned_args, last_ok, attempts,
        last_code, circuit_state=cur_circuit, lat_ms=lat_ms, data=last_data,
    )
    return last_data, last_note, last_extra, last_ok, lat_ms, meta


def execute_readonly_parallel(call_items, tools, on_event=None, budget=None, trace=None,
                              span_id="", tool_timeout_s=25.0, max_retries=2,
                              circuit_breaker=None, loop_detector=None, max_workers=4):
    """并行执行多个只读工具，确保每个槽位都走完整防御管道且绝不返回 None。"""
    items = list(call_items or [])
    if not items:
        return []
    for name, args in items:
        tool = (tools or {}).get(name)
        if tool:
            _emit_safe(on_event, {"type": "action", "tool": name, "args": args})

    workers = max(1, min(int(max_workers or 4), len(items)))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futs = []
    for name, args in items:
        tool = (tools or {}).get(name)
        futs.append((
            name,
            pool.submit(
                execute_tool_with_guard,
                name, args, tool,
                on_event=None,  # 已提前统一发射 action 事件
                budget=budget, trace=trace, span_id=span_id,
                tool_timeout_s=tool_timeout_s, max_retries=max_retries,
                circuit_breaker=circuit_breaker, loop_detector=loop_detector,
            ),
        ))

    out = []
    try:
        for name, fut in futs:
            wait_s = float(tool_timeout_s or 25.0) + 1.0
            if budget is not None and hasattr(budget, "remaining_wall_s"):
                wait_s = min(wait_s, max(0.1, budget.remaining_wall_s() + 0.5))
            try:
                res = fut.result(timeout=wait_s)
                if not isinstance(res, tuple) or len(res) != 6:
                    raise ValueError("并行工具返回元组结构异常")
                out.append(res)
            except concurrent.futures.TimeoutError:
                data = {"error": f"并行工具 {name} 执行超时", "error_code": "TIMEOUT"}
                meta = {"reused": False, "loop_detected": False, "attempts": 1, "retries": 0,
                        "error_code": "TIMEOUT", "validation_errors": [], "circuit_state": "CLOSED"}
                out.append((data, None, None, False, int(wait_s * 1000), meta))
            except Exception as e:
                data = {"error": str(e)[:200], "error_code": "BUSINESS_ERROR"}
                meta = {"reused": False, "loop_detected": False, "attempts": 1, "retries": 0,
                        "error_code": "BUSINESS_ERROR", "validation_errors": [], "circuit_state": "CLOSED"}
                out.append((data, None, None, False, 0, meta))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out
