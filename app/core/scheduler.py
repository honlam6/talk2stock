#!/usr/bin/env python3
"""纯标准库主动巡检调度器与待确认队列（P6）。

安全铁律：
- 任何巡检任务产生的写操作（如智能采购建议草稿、催收单草稿）只能写入 PendingQueue，
  并签发 Gate v2 确认令牌，绝不自动调用 execute_action 或直接写 ERP。
"""
import json
import os
import threading
import time
import uuid

from . import actions as actmod
from . import config as cfgmod
from . import ledger as ledgermod
from . import notify as notifymod
from . import perms as permsmod
from . import procurement as procmod
from .erp import get_client

_QUEUE_LOCK = threading.Lock()
_SCHED_THREAD = None
_SCHED_STOP = threading.Event()


def _queue_path():
    return os.path.join(cfgmod.data_dir(), "pending_actions.jsonl")


def _load_queue():
    path = _queue_path()
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        return [r for r in rows if isinstance(r, dict)]
    except Exception:
        return []


def _save_queue(rows):
    path = _queue_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    os.replace(tmp, path)


def enqueue(action_draft, source="scheduler", title="", confirm_token=""):
    with _QUEUE_LOCK:
        rows = _load_queue()
        item = {
            "task_id": uuid.uuid4().hex[:12],
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "pending",
            "source": str(source or "scheduler"),
            "title": str(title or (action_draft or {}).get("title") or "待确认任务"),
            "risk": str((action_draft or {}).get("risk") or "L1"),
            "action_draft": action_draft,
            "confirm_token": confirm_token,
        }
        rows.append(item)
        _save_queue(rows[-300:])
        return item


def list_pending(status="pending"):
    with _QUEUE_LOCK:
        rows = _load_queue()
    if status == "all":
        return list(reversed(rows))
    return [r for r in reversed(rows) if r.get("status") == status]


def get_item(task_id):
    with _QUEUE_LOCK:
        for r in _load_queue():
            if r.get("task_id") == task_id:
                return r
    return None


def mark_status(task_id, status, result=None):
    with _QUEUE_LOCK:
        rows = _load_queue()
        hit = None
        for r in rows:
            if r.get("task_id") == task_id:
                r["status"] = str(status)
                r["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if result is not None:
                    r["result"] = result
                hit = r
                break
        if hit is not None:
            _save_queue(rows)
        return hit


def _job_low_stock_restock(erp):
    res = procmod.suggest(erp=erp, limit=15)
    urgent = [it for it in (res.get("items") or []) if it.get("suggest_qty", 0) > 0]
    if not urgent:
        return {"job": "low_stock_restock", "queued": 0, "message": "库存充足，无需补货"}
    drafts = procmod.to_drafts(res, erp=erp) or []
    queued = 0
    adm_ctx = permsmod.PermissionContext(login="scheduler", role="admin")
    cfg = cfgmod.omni_config()
    for d in drafts[:5]:
        act = actmod.resolve_action("bill.create", dict(d, biz="purchase_order"), erp=erp)
        prep = actmod.prepare_action(act, meta={"source": "scheduler:low_stock_restock"},
                                     perm_ctx=adm_ctx, omni_cfg=cfg)
        if prep.get("ok"):
            enqueue(prep["action"], source="low_stock_restock",
                    title=prep["action"]["summary"], confirm_token=prep["confirm_token"])
            queued += 1
    notifymod.dispatch("库存补货巡检", f"发现 {len(urgent)} 项需补货，已生成 {queued} 条采购订单草稿进待确认队列。", erp=erp)
    return {"job": "low_stock_restock", "queued": queued, "urgent": len(urgent)}


def _job_overdue_debt_reminder(erp):
    rows = ledgermod._unpaid_rows() or []
    overdue = [r for r in rows if int(r.get("age_days") or 0) >= 30 and float(r.get("unpaid") or 0) > 0.01]
    if not overdue:
        return {"job": "overdue_debt_reminder", "overdue": 0, "message": "无超30天逾期账款"}
    tot = round(sum(float(r.get("unpaid") or 0) for r in overdue), 2)
    notifymod.dispatch("逾期应收应付预警", f"发现 {len(overdue)} 笔账龄 ≥ 30 天未结清款项，合计 {tot} 元。", erp=erp)
    return {"job": "overdue_debt_reminder", "overdue": len(overdue), "total": tot}


def _job_daily_brief(erp):
    st = ledgermod.period_stats() or {}
    m = st.get("month") or {}
    notifymod.dispatch("每日经营简报", f"本月净采购 {m.get('buy', 0)} 元，净销售 {m.get('sell', 0)} 元。", erp=erp)
    return {"job": "daily_brief", "ok": True}


def _job_monthly_reconcile(erp):
    acc = ledgermod.account_summary() or {}
    notifymod.dispatch("月度资金核对", f"当前账户总余额 {acc.get('current', 0)} 元，本月变动 {acc.get('month', 0)} 元。", erp=erp)
    return {"job": "monthly_reconcile", "ok": True}


JOBS = {
    "low_stock_restock": {"desc": "安全库存补货巡检（生成采购草稿入队列）", "fn": _job_low_stock_restock},
    "overdue_debt_reminder": {"desc": "账龄 ≥ 30 天逾期账款预警", "fn": _job_overdue_debt_reminder},
    "daily_brief": {"desc": "每日经营简报推送", "fn": _job_daily_brief},
    "monthly_reconcile": {"desc": "月度资金账户余额核对", "fn": _job_monthly_reconcile},
}


def run_job_now(job_id, erp=None):
    job = JOBS.get(str(job_id or ""))
    if not job:
        return {"ok": False, "message": f"未知巡检任务：{job_id}"}
    erp = erp or get_client()
    try:
        out = job["fn"](erp)
        return dict(out, ok=True)
    except Exception as e:
        return {"ok": False, "job": job_id, "message": str(e)[:150]}


def start_background_scheduler(interval_sec=3600):
    global _SCHED_THREAD
    if not cfgmod.omni_config().get("scheduler"):
        return False
    if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
        return True
    _SCHED_STOP.clear()

    def _loop():
        while not _SCHED_STOP.wait(interval_sec):
            for jid in ("low_stock_restock", "overdue_debt_reminder"):
                try:
                    run_job_now(jid)
                except Exception:
                    pass

    _SCHED_THREAD = threading.Thread(target=_loop, name="omni-scheduler", daemon=True)
    _SCHED_THREAD.start()
    return True
