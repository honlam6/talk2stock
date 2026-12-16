#!/usr/bin/env python3
"""工具结果信封（单一事实来源）。

背景（根因，不是补丁）：
- 历史上 handler 有三种返回约定：`(data, note[, extra])` 元组、`{"error": ...}`、
  `{"ok": False, ...}`；而执行器 `sanitize_tool_output` 只认元组。
- 于是 v8 的 `memory` / `session_search` 每次调用都被判成 `DIRTY_DATA_ERROR`
  （**副作用已经发生**，模型却只看到报错），权限拒绝也被误报成脏数据；
  反过来 `({"ok": False, ...}, note)` 这种元组又被当成成功。

现在：所有 `ToolSpec` 在构造时统一用 `enveloped()` 包裹 handler，执行器与门面
共用 `to_envelope()` / `is_error_payload()`。任何 handler 无论返回什么形状，
都会变成同一个信封；「是否出错」也只有一套判定。
"""
import functools

#: 判定「这是错误结果」的字段（任一命中即为错误）
_ERROR_FLAG_KEYS = ("refused", "unsupported")


def is_error_payload(data):
    """统一错误判定：error / ok=False / error_code / refused / unsupported 任一命中即错误。"""
    if not isinstance(data, dict):
        return False
    if data.get("error"):
        return True
    if data.get("ok") is False:
        return True
    if data.get("error_code"):
        return True
    for k in _ERROR_FLAG_KEYS:
        if data.get(k):
            return True
    return False


def _auto_note(data):
    """从结构化结果里提炼一句人话备注（绝不倾倒原始 JSON）。"""
    if not isinstance(data, dict):
        return None
    for key in ("note", "summary", "message", "question"):
        v = data.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()[:200]
    return None


def to_envelope(raw):
    """把任意 handler 返回值规范化成 `(data, note, extra)`。

    - 元组（2/3 元）原样拆包；其他长度 → 脏数据错误
    - dict → (dict, 自动备注, None)
    - list → ({"rows": [...]}, None, None)
    - None → 空结果错误
    - 其他标量 → ({"value": ...}, None, None)
    """
    if isinstance(raw, tuple):
        if len(raw) == 3:
            data, note, extra = raw
        elif len(raw) == 2:
            data, note = raw
            extra = None
        else:
            return ({"error": "工具返回元组长度非法（%d）" % len(raw),
                     "error_code": "DIRTY_DATA_ERROR"}, None, None)
    elif isinstance(raw, dict):
        data, note, extra = raw, _auto_note(raw), None
    elif isinstance(raw, list):
        data, note, extra = {"rows": raw}, None, None
    elif raw is None:
        return ({"error": "工具返回空结果", "error_code": "EMPTY_RESULT"}, None, None)
    else:
        data, note, extra = {"value": raw}, None, None

    if data is None:
        return ({"error": "工具返回空结果（data 为 None）", "error_code": "EMPTY_RESULT"},
                None, None)
    if note is not None and not isinstance(note, str):
        note = str(note)[:200]
    # 统一 3 元组：应用内多处按 (data, note, extra) 解包，形状必须恒定
    return data, note, extra


def enveloped(fn):
    """包裹 handler：无论它返回什么，都产出统一信封。保留原签名（inspect 可见）。"""
    @functools.wraps(fn)
    def wrapper(args, ctx):
        return to_envelope(fn(args, ctx))
    return wrapper


def error_envelope(message, error_code, **extra_fields):
    """构造一个标准错误信封（门面拒绝/未知动作统一走这里，error_code 不会被改写成脏数据）。"""
    data = {"ok": False, "error": str(message), "error_code": str(error_code)}
    data.update(extra_fields)
    return data, None, None
