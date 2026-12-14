#!/usr/bin/env python3
"""评测报告统一模型命名。

- 解析顺序：显式入参 → 环境变量 T2S_LLM_MODEL → app 当前激活档案的 model；
- 对外展示名去掉 OpenRouter 的路由后缀（`:free` / `:batch` / `:nitro` 等），
  例如 `meta/muse-ember-1.1:free` → `meta/muse-ember-1.1`（用户指定口径）。
"""
import os
import sys

_APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if _APP not in sys.path:
    sys.path.insert(0, _APP)

_ROUTE_SUFFIXES = ("free", "batch", "nitro", "extended", "thinking", "online")


def active_model():
    try:
        from core import config as cfgmod
        prof = cfgmod.active_profile() or {}
        return str(prof.get("model") or "")
    except Exception:
        return ""


def model_label(model=None):
    m = str(model or "").strip()
    if not m:
        m = str(os.environ.get("T2S_LLM_MODEL") or "").strip()
    if not m:
        m = active_model()
    if not m:
        return "unknown"
    if ":" in m:
        head, tail = m.rsplit(":", 1)
        if tail.lower() in _ROUTE_SUFFIXES and head:
            return head
    return m


if __name__ == "__main__":
    print(model_label())
