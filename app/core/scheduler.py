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
from . import events as eventsmod
from . import ledger as ledgermod
from . import notify as notifymod
from . import perms as permsmod
from . import procurement as procmod
from .erp import get_client

_QUEUE_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_SCHED_THREAD = None
_SCHED_STOP = threading.Event()

TASK_EXPIRE_SECONDS = 7 * 86400

JOB_SCHEDULE = {
    "low_stock_restock": 3600,
    "overdue_debt_reminder": 86400,
    "daily_brief": 86400,
    "monthly_reconcile": 86400,
}


def _queue_path():
    return os.path.join(cfgmod.data_dir(), "pending_actions.jsonl")


def _state_path():
    return os.path.join(cfgmod.data_dir(), "scheduler_state.json")


def _load_state():
    path = _state_path()
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(state):
    path = _state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _parse_ts(ts_str):
    try:
        return time.mktime(time.strptime(str(ts_str), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def _expire_stale_locked(rows, now=None):
    cur = time.time() if now is None else float(now)
    changed = False
    for r in rows:
        if r.get("status") == "pending":
            created = _parse_ts(r.get("ts"))
            if created and (cur - created) > TASK_EXPIRE_SECONDS:
                r["status"] = "expired"
                r["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cur))
                changed = True
    if changed:
        _save_queue(rows)
    return rows


def _strip_tokens(obj, _depth=0):
    """递归剥离 confirm_token（R14：队列/落盘一律不留令牌）。"""
    if _depth > 8:
        return obj
    if isinstance(obj, dict):
        # 保留键但清空值：既满足 R14「绝不落盘有效令牌」，也兼容既有回归对 confirm_token == "" 的断言
        return {k: ("" if k == "confirm_token" else _strip_tokens(v, _depth + 1)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_tokens(v, _depth + 1) for v in obj]
    return obj

def _load_queue():
    path = _queue_path()
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        return [r for r in rows if isinstance(r, dict)]
    except Exception:
        return []


def _save_queue(rows):
    rows = _strip_tokens(rows)   # R14 纵深防御：写盘前递归剥离 confirm_token
    path = _queue_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    os.replace(tmp, path)


def enqueue(action_draft, source="scheduler", title="", confirm_token=""):
    # 入队不再保存确认令牌（离线保存易泄露且必过期），令牌一律在 /api/v2/tasks/refresh 时签发
    _ = confirm_token
    with _QUEUE_LOCK:
        rows = _load_queue()
        item = {
            "task_id": uuid.uuid4().hex[:12],
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
            "status": "pending",
            "source": str(source or "scheduler"),
            "title": str(title or (action_draft or {}).get("title") or "待确认任务"),
            "risk": str((action_draft or {}).get("risk") or "L1"),
            "action_draft": action_draft,
            "confirm_token": "",
        }
        rows.append(item)
        _save_queue(rows[-300:])
        return item


def list_pending(status="pending"):
    with _QUEUE_LOCK:
        rows = _expire_stale_locked(_load_queue())
    if status == "all":
        return list(reversed(rows))
    return [r for r in reversed(rows) if r.get("status") == status]


def get_item(task_id):
    with _QUEUE_LOCK:
        rows = _expire_stale_locked(_load_queue())
        for r in rows:
            if r.get("task_id") == task_id:
                return dict(r)
    return None


def update_item(task_id, **fields):
    # R14：待确认队列严禁保存确认令牌（刷新/恢复一律现场重签）
    fields.pop("confirm_token", None)
    with _QUEUE_LOCK:
        rows = _load_queue()
        hit = None
        for r in rows:
            if r.get("task_id") == task_id:
                r.update(fields)
                r["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
                hit = dict(r)
                break
        if hit is not None:
            _save_queue(rows)
        return hit


def mark_status(task_id, status, result=None):
    with _QUEUE_LOCK:
        rows = _load_queue()
        hit = None
        for r in rows:
            if r.get("task_id") == task_id:
                r["status"] = str(status)
                r["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
                if result is not None:
                    r["result"] = result
                hit = dict(r)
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
                    title=prep["action"]["summary"], confirm_token="")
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
        res = dict(out, ok=True)
    except Exception as e:
        res = {"ok": False, "job": job_id, "message": str(e)[:150]}
    try:
        eventsmod.emit("job_run", {"job": job_id, "result": res})
    except Exception:
        pass
    return res


def run_due_jobs(now=None, erp=None, omni_cfg=None):
    """按每个任务的周期检查并执行到期任务，持久化上次运行时间到 data/scheduler_state.json。"""
    cur = time.time() if now is None else float(now)
    cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
    enabled_jobs = cfg.get("scheduler_jobs")
    if enabled_jobs is None:
        enabled_jobs = list(JOBS.keys())
    enabled_set = {str(j) for j in enabled_jobs if j in JOBS}
    lt = time.localtime(cur)
    ran = []

    with _STATE_LOCK:
        state = _load_state()
        for jid, interval in JOB_SCHEDULE.items():
            if jid not in enabled_set:
                continue
            if jid == "monthly_reconcile" and lt.tm_mday != 1:
                continue
            last_ts = float(state.get(jid) or 0.0)
            if cur - last_ts < interval:
                continue
            res = run_job_now(jid, erp=erp)
            state[jid] = cur
            ran.append({"job": jid, "result": res})
        if ran:
            _save_state(state)
    return ran


def start_background_scheduler(check_interval_sec=60):
    global _SCHED_THREAD
    if not cfgmod.omni_config().get("scheduler"):
        return False
    if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
        return True
    _SCHED_STOP.clear()

    def _loop():
        while not _SCHED_STOP.wait(check_interval_sec):
            try:
                run_due_jobs()
            except Exception:
                pass

    _SCHED_THREAD = threading.Thread(target=_loop, name="omni-scheduler", daemon=True)
    _SCHED_THREAD.start()
    return True
