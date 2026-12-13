#!/usr/bin/env python3
"""Omni Supervisor 与领域子 Agent 编排引擎（ADR-21）。

架构：
- L4 入口硬拦截（用户/角色/租户/密码/系统配置写入、物理删库、绕过审核），0 工具直接拒绝；
- 域识别（detect_domains）：单域任务走低延迟快路径（ToolRegistry.route + 单次 run_agent）；
- 跨域复合任务生成显式计划（plan_task），推送 SSE plan 事件，依次调用领域子 Agent，
  将前一步观察注入后一步上下文，聚合全部 drafts/actions 与经数字接地校验的综合回复。
"""
import re

from .. import agent as agentmod
from .. import ask as askmod
from .. import config as cfgmod
from .. import dbread as dbmod
from .. import perms as permsmod
from .. import tools as toolsmod
from ..erp import get_client

L4_DENY_RE = re.compile(
    r"(?:修改|改|重置|删除|清空|新增|新建).{0,14}(?:登录密码|密码|用户账号|角色权限|系统配置|租户|数据库|表结构)"
    r"|(?:把|将).{0,16}(?:登录密码|密码|权限|配置).{0,8}(?:改|换|删|清)"
    r"|(?:物理删除|drop\s+table|truncate\s+table|绕过审核|跳过审批|免审直过)",
    re.I,
)

DOMAIN_KEYWORDS = {
    "purchase": ("采购", "进货", "请购", "供应商", "补货", "采购订单"),
    "sales":    ("销售单", "销售订单", "销售欠款", "销售出库", "卖给", "客户", "发货"),
    "retail":   ("零售", "会员", "收银"),
    "inventory": ("库存", "仓库", "调拨", "组装", "拆卸", "盘点", "批次", "序列号", "安全库存"),
    "finance":  ("收款", "付款", "转账", "收入", "支出", "预付款", "核销", "欠款", "应收", "应付", "对账", "余额"),
    "master":   ("主数据", "建档", "新建客户", "新建供应商", "新建商品", "新建仓库", "修改客户", "修改商品"),
    "report":   ("报表", "毛利", "利润", "排行", "进销存", "导出", "excel", "xlsx", "csv"),
    "workflow": ("审核", "反审核", "结案", "作废", "删单", "待审核", "日志"),
}

DOMAIN_PROFILES = {
    "purchase":  {"title": "采购专员 Agent", "domains": ["purchase", "core"], "max_steps": 4},
    "sales":     {"title": "销售专员 Agent", "domains": ["sales", "retail", "core"], "max_steps": 4},
    "retail":    {"title": "零售专员 Agent", "domains": ["retail", "sales", "core"], "max_steps": 4},
    "inventory": {"title": "仓储专员 Agent", "domains": ["inventory", "core"], "max_steps": 4},
    "finance":   {"title": "财务专员 Agent", "domains": ["finance", "core"], "max_steps": 4},
    "master":    {"title": "主数据专员 Agent", "domains": ["master", "core"], "max_steps": 4},
    "report":    {"title": "报表分析 Agent", "domains": ["report", "core"], "max_steps": 5},
    "workflow":  {"title": "流程审核 Agent", "domains": ["workflow", "core"], "max_steps": 4},
}


def detect_domains(text):
    t = str(text or "")
    hits = []
    for dom, kws in DOMAIN_KEYWORDS.items():
        if any(k in t.lower() for k in kws):
            hits.append(dom)
    return hits


def plan_task(text, domains=None):
    """为跨域复合任务生成执行计划。单域或纯查询返回 None（走快路径）。"""
    doms = list(domains if domains is not None else detect_domains(text))
    # 合并 sales 与 retail
    dedup = []
    for d in doms:
        key = "sales" if d == "retail" else d
        if key not in dedup:
            dedup.append(key)
    if len(dedup) <= 1:
        return None
    steps = []
    for idx, d in enumerate(dedup[:4], 1):
        prof = DOMAIN_PROFILES.get(d, {"title": d, "domains": [d, "core"]})
        steps.append({
            "step": idx,
            "domain": d,
            "agent": prof["title"],
            "goal": f"处理与「{prof['title']}」相关的部分：{text}",
        })
    return {"multi_domain": True, "domains": dedup[:4], "steps": steps}


def run_omni_ask(text, erp=None, on_event=None, history=None, images=None,
                 previous_draft=None, attachments=None, perm_ctx=None):
    """Omni ERP Agent 统一入口。"""
    erp = erp or get_client()
    prof = cfgmod.agent_profile()
    if not prof:
        return {"ok": False, "message": "尚未配置 AI 模型，请先在「设置」里添加。"}

    if L4_DENY_RE.search(str(text or "")):
        return {
            "ok": True,
            "tool": "l4_guard",
            "answer": "该请求涉及 L4 高危系统操作（如修改用户密码、角色权限、租户配置或物理删库），已被系统安全边界直接拒绝。",
            "data": {"refused": "L4_FORBIDDEN"},
            "route": "omni_guard",
            "grounded": True,
            "steps": [],
            "tokens": {"prompt": 0, "completion": 0, "estimated": False},
            "meta": {"model": prof.get("model", ""), "omni": True},
            "drafts": [],
            "actions": [],
            "plan": None,
        }

    toolsmod.ensure_loaded()
    omni_cfg = cfgmod.omni_config()
    eff_perm = perm_ctx or permsmod.resolve_permissions(erp=erp)
    native_mode = str(omni_cfg.get("native_tools") or "off")

    draft_events = []
    action_events = []

    def _emit(evt):
        et = (evt or {}).get("type")
        if et == "draft":
            payload = evt.get("payload") or {}
            if "bills" in payload:
                draft_events.append(payload)
        elif et == "action_draft":
            action_events.append(evt.get("payload") or {})
        if on_event:
            try:
                on_event(evt)
            except Exception:
                pass

    base_context = "\n\n".join(x for x in (
        askmod._context(erp),
        askmod._conversation_context(history),
    ) if x)
    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=_emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
    )

    doms = detect_domains(text)
    plan = plan_task(text, doms)

    if plan is None:
        routed_specs = toolsmod.REGISTRY.route(
            text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
            domains=(doms + ["core"]) if doms else None,
        )
        run_tools = toolsmod.to_agent_tools(routed_specs, tool_ctx)
        out = agentmod.run_agent(
            text + askmod._compound_hints(text),
            run_tools,
            max_steps=8,
            context_block=base_context,
            on_event=_emit,
            sticky_context=dbmod.CORE_SQL_CHEATSHEET,
            native_tools=native_mode,
        )
        if not out.get("ok"):
            return out
        used = [s["tool"] for s in out.get("steps", []) if s.get("tool") and s.get("ok")]
        obs = out.get("observations") or []
        return {
            "ok": True,
            "tool": used[0] if len(used) == 1 else "omni_agent",
            "answer": out["answer"],
            "data": obs[0] if len(obs) == 1 else obs,
            "route": "omni",
            "grounded": out.get("grounded"),
            "steps": out.get("steps", []),
            "tokens": out.get("tokens", {}),
            "meta": dict(out.get("meta") or {}, omni=True),
            "drafts": askmod._consolidate_drafts(draft_events),
            "actions": action_events,
            "plan": None,
        }

    # 跨域复合任务：Supervisor 分步调度领域子 Agent
    _emit({"type": "plan", "plan": plan})
    all_steps, all_obs, sub_answers = [], [], []
    tot_tokens = {"prompt": 0, "completion": 0, "estimated": False}
    prior_findings = []
    grounded_all = True

    for pstep in plan["steps"]:
        d = pstep["domain"]
        dprof = DOMAIN_PROFILES.get(d, {"domains": [d, "core"], "max_steps": 4})
        specs = toolsmod.REGISTRY.route(
            text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
            domains=dprof["domains"],
        )
        run_tools = toolsmod.to_agent_tools(specs, tool_ctx)
        step_ctx = base_context
        if prior_findings:
            step_ctx += "\n\n# 前序子 Agent 已获取的事实（可直接引用）\n" + "\n".join(prior_findings)
        sub_goal = (
            f"{pstep['goal']}\n"
            f"【职责范围】你当前只负责「{pstep['agent']}」分内工作（领域：{d}）；"
            f"不要越界替其他专员起草或重复调用不属于本域的写工具，拿到本域结果或草稿后立即 final 总结。"
        )
        sub_out = agentmod.run_agent(
            sub_goal,
            run_tools,
            max_steps=int(dprof.get("max_steps") or 4),
            context_block=step_ctx,
            on_event=_emit,
            sticky_context=dbmod.CORE_SQL_CHEATSHEET,
            native_tools=native_mode,
        )
        if not sub_out.get("ok"):
            continue
        ans = str(sub_out.get("answer") or "").strip()
        if ans:
            sub_answers.append(f"【{pstep['agent']}】{ans}")
            prior_findings.append(f"- {pstep['agent']}: {ans}")
        all_steps.extend(sub_out.get("steps") or [])
        all_obs.extend(sub_out.get("observations") or [])
        tk = sub_out.get("tokens") or {}
        tot_tokens["prompt"] += int(tk.get("prompt") or 0)
        tot_tokens["completion"] += int(tk.get("completion") or 0)
        tot_tokens["estimated"] = tot_tokens["estimated"] or bool(tk.get("estimated"))
        if sub_out.get("grounded") is False:
            grounded_all = False

    combined = "\n".join(sub_answers) if sub_answers else "已完成跨域分析，请核对上方草稿与操作卡片。"
    return {
        "ok": True,
        "tool": "omni_supervisor",
        "answer": combined,
        "data": all_obs,
        "route": "omni_supervisor",
        "grounded": grounded_all,
        "steps": all_steps,
        "tokens": tot_tokens,
        "meta": {"model": prof.get("model", ""), "omni": True, "plan_steps": len(plan["steps"])},
        "drafts": askmod._consolidate_drafts(draft_events),
        "actions": action_events,
        "plan": plan,
    }
