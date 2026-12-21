#!/usr/bin/env python3
"""可复用企业经营 SOP 技能库（v7 Reusable ERP Skills / SOPs）。

定位：
- 内置 4 套开箱即用的商业进销存 SOP（低库存补货巡检、应收账款催收核对、
  月底结账对账、老板每日经营晨报）；
- 支持用户在问答页或对话中一键沉淀自定义 SOP，持久化在 `erp_skills.json`；
- 单核 Agent 检测到用户触发某条 SOP 时，将该 SOP 的标准检查清单注入本轮执行上下文，
  保证每次调用都按同一高标准口径并发查齐数据、不漏项。
"""
import json
import os
import re
import threading
import time
import uuid

from . import config as cfgmod

MAX_CUSTOM_SKILLS = 80
_LOCK = threading.Lock()

BUILTIN_SKILLS = [
    {
        "id": "low_stock_restock",
        "name": "低库存补货巡检",
        "icon": "📦",
        "category": "库存采购",
        "description": "并行核查安全线缺口、近30天销量与库存总货值，输出可直接转采购草稿的补货清单。",
        "triggers": ["低库存补货", "补货巡检", "缺货补货", "安全库存补货", "采购巡检"],
        "tools_hint": [
            "erp_inventory(action='low_stock')",
            "erp_inventory(action='restock_suggest')",
            "erp_inventory(action='value')",
        ],
        "prompt": (
            "请执行【低库存补货巡检 SOP】：\n"
            "1. 并行调用 erp_inventory(action='low_stock')、erp_inventory(action='restock_suggest', days=30)、erp_inventory(action='value') 一次性取齐缺货清单、近30天消耗/建议补货量及当前总货值；\n"
            "2. 用清晰表格列出每个低于安全线的商品：当前库存、安全库存、缺口、近30天出库量、建议补货量；\n"
            "3. 附带当前库存总货值与积压提醒（如有），最后询问是否需要按供应商生成采购入库草稿。"
        ),
        "checklist": [
            "并行调用 erp_inventory 的 low_stock + restock_suggest + value",
            "输出安全线缺口、近30天消耗与建议补货量对照表",
            "汇总当前库存总货值，并提示可一键起草采购入库草稿",
        ],
        "builtin": True,
    },
    {
        "id": "ar_overdue_followup",
        "name": "应收催收核对",
        "icon": "💰",
        "category": "财务往来",
        "description": "汇总客户欠款排名、账面资金余额与应收应付净额，锁定优先催收对象。",
        "triggers": ["应收催收", "催收核对", "欠款清查", "应收核对", "账期核对", "催款清单"],
        "tools_hint": [
            "erp_finance(action='debts')",
            "erp_finance(action='balance')",
            "erp_bills(action='recent')",
        ],
        "prompt": (
            "请执行【应收催收核对 SOP】：\n"
            "1. 并行调用 erp_finance(action='debts') 与 erp_finance(action='balance') 获取应收/应付全量往来与各资金账户实时余额；\n"
            "2. 按欠款金额从高到低排列重点欠款客户，标明应收总额、应付总额、往来净额与当前可用资金；\n"
            "3. 给出前 3 名优先催收建议，并提示如需录入收款单可直接说「收XX货款XX元」。"
        ),
        "checklist": [
            "并行调用 erp_finance 的 debts + balance",
            "按欠款金额降序列出重点客户与资金余额",
            "给出优先催收建议与收款单起草入口",
        ],
        "builtin": True,
    },
    {
        "id": "month_end_reconcile",
        "name": "月底结账对账",
        "icon": "📊",
        "category": "月度复盘",
        "description": "一站式盘点本月进销存净额、退货情况、资金余额、往来欠款与库存总货值。",
        "triggers": ["月底对账", "月末结账", "月底结账", "月度复盘", "结账核对", "月度盘点"],
        "tools_hint": [
            "erp_report(action='month')",
            "erp_finance(action='balance')",
            "erp_finance(action='debts')",
            "erp_inventory(action='value')",
        ],
        "prompt": (
            "请执行【月底结账对账 SOP】：\n"
            "1. 并行调用 erp_report(action='month')、erp_finance(action='balance')、erp_finance(action='debts')、erp_inventory(action='value') 取齐本月收支、资金、往来与库存四大核心数据；\n"
            "2. 分模块汇报：本月销售与退货净额、采购净额、账户总余额、应收应付净额、期末库存总货值；\n"
            "3. 明确指出需重点关注的异常项（如大额退货、集中欠款或低库存风险）；如需导出报表，必须调用 "
            "erp_system(action='export', filename='YYYY-MM_月底结账对账.xlsx', "
            "headers=['模块','项目','往来/账户','单量/数量','金额','备注'], "
            "rows=[['经营汇总','本月采购','',21,2164.0,''], ...])，"
            "把前面已查到的明细按 headers 列顺序填入非空二维数组 rows，禁止传空数组。"
        ),
        "checklist": [
            "并行调用 erp_report(month) + erp_finance(balance/debts) + erp_inventory(value)",
            "区分正常单与退货单，汇报本月净成交额",
            "同步核对资金余额、往来欠款与期末库存总货值",
            "如需导出 Excel，调用 erp_system(action='export', filename=..., headers=[...], rows=[[...], ...]) 并确保 rows 含真实明细行（禁止空数组）",
        ],
        "builtin": True,
    },
    {
        "id": "daily_boss_brief",
        "name": "老板经营晨报",
        "icon": "☀️",
        "category": "每日巡检",
        "description": "30 秒掌握今日成交、账户资金、缺货预警与重点欠款四象限经营体检。",
        "triggers": ["经营晨报", "老板早报", "老板晨报", "今日经营简报", "经营体检", "每日巡检"],
        "tools_hint": [
            "erp_report(action='today')",
            "erp_finance(action='balance')",
            "erp_inventory(action='low_stock')",
            "erp_finance(action='debts')",
        ],
        "prompt": (
            "请执行【老板经营晨报 SOP】：\n"
            "1. 并行调用 erp_report(action='today')、erp_finance(action='balance')、erp_inventory(action='low_stock')、erp_finance(action='debts') 一次性取齐四象限实时数据；\n"
            "2. 按「今日成交 / 账户资金 / 缺货预警 / 重点欠款」四块精炼汇报，全部数字带单位；\n"
            "3. 最后给出 1-2 条今天最值得优先处理的经营动作建议。"
        ),
        "checklist": [
            "并行调用 erp_report(today) + erp_finance(balance/debts) + erp_inventory(low_stock)",
            "输出四象限精炼老板简报（今日成交/资金/缺货/欠款）",
            "给出 1-2 条今日优先动作建议",
        ],
        "builtin": True,
    },
]


def _store_path():
    return os.path.join(cfgmod.data_dir(), "erp_skills.json")


def _load_custom_unlocked():
    path = _store_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        items = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        return [x for x in items if isinstance(x, dict) and x.get("id") and x.get("name")]
    except Exception:
        return []


def _save_custom_unlocked(items):
    path = _store_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    payload = {"version": 1, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "items": items[-MAX_CUSTOM_SKILLS:]}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def list_skills(include_builtin=True):
    """返回全部可用 SOP 技能（内置在前，自定义在后）。"""
    out = []
    if include_builtin:
        out.extend(dict(s) for s in BUILTIN_SKILLS)
    with _LOCK:
        customs = _load_custom_unlocked()
    for c in reversed(customs):
        rec = dict(c)
        rec["builtin"] = False
        out.append(rec)
    return out


def save_skill(name, prompt, description="", triggers=None, tools_hint=None,
               checklist=None, category="自定义 SOP", icon="⚡", skill_id=None):
    """新增或更新一条自定义经营 SOP 技能。"""
    nm = str(name or "").strip()[:40]
    pr = str(prompt or "").strip()[:1200]
    if not nm:
        return {"ok": False, "message": "技能名称不能为空"}
    if not pr:
        return {"ok": False, "message": "技能执行指令（prompt）不能为空"}

    builtin_ids = {s["id"] for s in BUILTIN_SKILLS}
    if skill_id and skill_id in builtin_ids:
        return {"ok": False, "message": "内置 SOP 不可覆盖，请另存为新技能"}

    trig_list = [str(t).strip() for t in (triggers or []) if str(t).strip()][:8]
    if nm not in trig_list:
        trig_list.insert(0, nm)
    tools_list = [str(t).strip() for t in (tools_hint or []) if str(t).strip()][:8]
    chk_list = [str(c).strip() for c in (checklist or []) if str(c).strip()][:6]
    if not chk_list:
        # 从 prompt 按行抽取简短步骤
        for ln in pr.splitlines():
            clean = re.sub(r"^\s*(?:\d+[.、]|[-*•])\s*", "", ln).strip()
            if len(clean) >= 4:
                chk_list.append(clean[:80])
            if len(chk_list) >= 4:
                break
    desc = str(description or "").strip()[:140] or (chk_list[0] if chk_list else pr[:80])
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    with _LOCK:
        items = _load_custom_unlocked()
        target = None
        if skill_id:
            for it in items:
                if it.get("id") == skill_id:
                    target = it
                    break
        if target is None:
            for it in items:
                if it.get("name") == nm:
                    target = it
                    break
        if target is not None:
            target.update({
                "name": nm,
                "prompt": pr,
                "description": desc,
                "triggers": trig_list,
                "tools_hint": tools_list,
                "checklist": chk_list,
                "category": str(category or "自定义 SOP")[:20],
                "icon": str(icon or "⚡")[:4],
                "updated_at": now,
            })
            saved = dict(target)
            created = False
        else:
            saved = {
                "id": "skill_" + uuid.uuid4().hex[:8],
                "name": nm,
                "icon": str(icon or "⚡")[:4],
                "category": str(category or "自定义 SOP")[:20],
                "description": desc,
                "triggers": trig_list,
                "tools_hint": tools_list,
                "prompt": pr,
                "checklist": chk_list,
                "builtin": False,
                "created_at": now,
                "updated_at": now,
            }
            items.append(saved)
            created = True
        _save_custom_unlocked(items)
    return {"ok": True, "created": created, "item": saved}


def delete_skill(skill_id):
    """删除一条自定义 SOP 技能（内置 SOP 受保护不可删除）。"""
    sid = str(skill_id or "").strip()
    if not sid:
        return {"ok": False, "message": "缺少技能 ID"}
    if sid in {s["id"] for s in BUILTIN_SKILLS}:
        return {"ok": False, "message": "内置 SOP 技能不可删除"}
    with _LOCK:
        items = _load_custom_unlocked()
        kept = [it for it in items if it.get("id") != sid]
        if len(kept) == len(items):
            return {"ok": False, "message": f"未找到技能 {sid}"}
        _save_custom_unlocked(kept)
    return {"ok": True, "deleted_id": sid}


def match_skill_for_prompt(text):
    """检测当前用户请求是否命中某条可复用 SOP 技能，返回 (skill_dict, formatted_block)。"""
    q = str(text or "").strip().lower()
    if not q:
        return None, ""
    best = None
    best_score = 0
    for sk in list_skills(include_builtin=True):
        score = 0
        nm = str(sk.get("name") or "").strip().lower()
        if nm and nm in q:
            score += 10
        for trig in (sk.get("triggers") or []):
            tl = str(trig or "").strip().lower()
            if len(tl) >= 2 and tl in q:
                score += 6
        if score > best_score:
            best_score = score
            best = sk
    if not best:
        return None, ""
    steps = best.get("checklist") or []
    lines = [
        f"# 已命中标准经营 SOP：【{best['name']}】",
        f"说明：{best.get('description') or ''}",
    ]
    if best.get("tools_hint"):
        lines.append("推荐优先并行调用工具：" + "、".join(best["tools_hint"]))
    if steps:
        lines.append("必须完成的标准检查项：")
        for idx, st in enumerate(steps, 1):
            lines.append(f"{idx}. {st}")
    return best, "\n".join(lines)
