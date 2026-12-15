#!/usr/bin/env python3
"""Omni v6 演示舞台实时事件广播总线（纯内存，零磁盘开销，供跨设备 SSE 订阅）。

设计原则：
- 仅在内存中分发，不写 events.jsonl，避免高频思考/工具事件放大磁盘 IO；
- 所有广播事件强制经过 sanitize_stage_payload（遵循 R14，永不透传 confirm_token）；
- 每个订阅端使用有界 queue.Queue，慢消费者自动丢弃队头旧帧，绝不阻塞主业务线程。
"""
import queue
import threading
import time
import uuid

from .trace_store import sanitize_stage_payload

_LOCK = threading.Lock()
_SUBSCRIBERS = {}  # sub_id -> queue.Queue
_SEQ = 0


def subscribe(maxsize=256):
    """注册一个实时监听者，返回 (sub_id, Queue)。"""
    sub_id = uuid.uuid4().hex[:12]
    q = queue.Queue(maxsize=max(16, int(maxsize or 256)))
    with _LOCK:
        _SUBSCRIBERS[sub_id] = q
    return sub_id, q


def unsubscribe(sub_id):
    """注销监听者。"""
    with _LOCK:
        _SUBSCRIBERS.pop(sub_id, None)


def clear_subscribers():
    """清空所有监听者（单元测试清理用）。"""
    with _LOCK:
        _SUBSCRIBERS.clear()


def subscriber_count():
    with _LOCK:
        return len(_SUBSCRIBERS)


def publish(evt):
    """向所有在线舞台订阅者广播一条脱敏事件；永不抛异常、永不阻塞。"""
    global _SEQ
    if not isinstance(evt, dict):
        return None
    with _LOCK:
        if not _SUBSCRIBERS:
            return None
        _SEQ += 1
        seq = _SEQ
        queues = list(_SUBSCRIBERS.values())

    clean = sanitize_stage_payload(evt, max_str=1200, max_list=30)
    if not isinstance(clean, dict):
        return None
    clean.setdefault("ts", int(time.time() * 1000))
    clean["seq"] = seq

    for q in queues:
        try:
            q.put_nowait(clean)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(clean)
            except Exception:
                pass
        except Exception:
            pass
    return clean
