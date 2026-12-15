#!/usr/bin/env python3
"""进程内事件总线与持久化事件流水（P6）。"""
import json
import os
import threading
import time
import uuid

from . import config as cfgmod

_LOCK = threading.Lock()
_SUBSCRIBERS = {}   # event_type -> list[callable]
_MAX_BYTES = 5 * 1024 * 1024


def _events_path():
    return os.path.join(cfgmod.data_dir(), "events.jsonl")


def subscribe(event_type, fn):
    with _LOCK:
        _SUBSCRIBERS.setdefault(str(event_type), []).append(fn)


def clear_subscribers():
    with _LOCK:
        _SUBSCRIBERS.clear()


def emit(event_type, payload=None):
    """记录事件并通知订阅方；订阅方异常绝不影响主写入流程。"""
    rec = {
        "id": uuid.uuid4().hex[:12],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "type": str(event_type),
        "payload": dict(payload or {}),
    }
    try:
        path = _events_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _LOCK:
            if os.path.isfile(path) and os.path.getsize(path) > _MAX_BYTES:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            handlers = list(_SUBSCRIBERS.get(event_type, [])) + list(_SUBSCRIBERS.get("*", []))
    except Exception:
        handlers = []

    for fn in handlers:
        try:
            fn(rec)
        except Exception:
            pass
    return rec


def recent_events(limit=30):
    path = _events_path()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for ln in reversed(lines[-int(limit):]):
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out
