#!/usr/bin/env python3
"""统一通知通道（本地留痕 + jshERP 站内消息 + 可选 Webhook，P6）。"""
import json
import os
import time
import urllib.request

from . import config as cfgmod


def _notify_path():
    return os.path.join(cfgmod.data_dir(), "notifications.jsonl")


def dispatch(title, content, erp=None, user_id=None, webhooks=None):
    """发送通知；任一通道失败绝不抛异常阻断主流程。"""
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "title": str(title or "ERP 通知")[:100],
        "content": str(content or "")[:800],
        "channels": ["local"],
    }
    try:
        path = _notify_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass

    if erp is not None and hasattr(erp, "send_msg"):
        try:
            r = erp.send_msg(rec["title"], rec["content"], user_id=user_id)
            if r.get("ok"):
                rec["channels"].append("erp_msg")
        except Exception:
            pass

    hooks = webhooks if webhooks is not None else (cfgmod.omni_config().get("webhooks") or [])
    for url in hooks:
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        try:
            data = json.dumps({"title": rec["title"], "content": rec["content"]}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(u, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5):
                rec["channels"].append("webhook")
        except Exception:
            pass
    return rec
