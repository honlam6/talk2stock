#!/usr/bin/env python3
"""Omni Supervisor 与领域子 Agent 编排引擎（ADR-21 / WP-B）。

架构：
- L4 入口硬拦截（用户/角色/租户/密码/系统配置写入、物理删库、绕过审核），0 工具直接拒绝；
- 域识别（detect_domains，经单域/跨域校准）：单域且无连接词直接走快路径，不调规划模型；
- 跨域复合任务由 planner.make_plan 生成结构化计划（模型规划 + 规则校验 + 关键词兜底），
  支持 plan_confirm 人工确认/编辑与 plan_override 直接执行；
- 子 Agent 绑定专属业务规则（profiles.py）与写工具白名单，接收截断至 1500 字的前序结构化事实，
  汇总阶段执行句子级去重、草稿/ActionDraft 哈希去重与整体数字接地校验。
"""
import json
import re
import time

from .. import agent as agentmod
from .. import ask as askmod
from .. import config as cfgmod
from .. import dbread as dbmod
from .. import gate as gatemod
from .. import perms as permsmod
from .. import tools as toolsmod
from ..erp import get_client
from . import planner as plannermod
from .profiles import DOMAIN_PROFILES

from . import router as routermode
from .router import (
    DOMAIN_KEYWORDS,
    FALLBACK_DOMAIN_ORDER,
    L4_DENY_RE,
    detect_domains,
    plan_task,
)

def _extract_step_facts(step_no, sub_steps, sub_obs):
    """从子 Agent 执行结果提取结构化前序事实列表（B3）。"""
    facts = []
    obs_list = list(sub_obs or [])
    obs_idx = 0
    for st in (sub_steps or []):
        tool = st.get("tool")
        if not tool:
            continue
        note = str(st.get("note") or "").strip()
        obs_item = obs_list[obs_idx] if obs_idx < len(obs_list) else None
        obs_idx += 1
        if note:
            summary = note[:300]
        elif obs_item is not None:
            summary = json.dumps(obs_item, ensure_ascii=False, default=str)[:300]
        else:
            continue
        facts.append({"from_step": int(step_no), "tool": str(tool), "summary": summary})
    return facts


def _format_prior_facts(facts, max_chars=1500):
    """格式化前序结构化事实，总长度不超过 max_chars（超长时从最早的事实开始截断）。"""
    if not facts:
        return ""
    lines = [f"- [步骤{f['from_step']} · {f['tool']}] {f['summary']}" for f in facts]
    while lines and sum(len(x) + 1 for x in lines) > max_chars:
        if len(lines) == 1:
            lines[0] = lines[0][:max_chars]
            break
        lines.pop(0)
    return "\n".join(lines)


def _dedup_sub_answers(sub_answers):
    """对多个子 Agent 的回答做句子级去重，相同句子只保留首次出现（B4）。"""
    seen = set()
    cleaned_blocks = []
    for label, text in sub_answers:
        # 保留原有标点切分，过滤重复句子
        parts = re.split(r"(?<=[。！？\n])", str(text or ""))
        kept = []
        for seg in parts:
            norm = seg.strip()
            if not norm:
                continue
            if norm in seen:
                continue
            seen.add(norm)
            kept.append(seg)
        body = "".join(kept).strip()
        if body:
            cleaned_blocks.append(f"【{label}】{body}")
    return "\n".join(cleaned_blocks)


def _dedup_drafts_and_actions(draft_events, action_events):
    """按内容哈希（gate.digest_of）对草稿和 ActionDraft 去重，返回 (drafts, actions, warnings)。"""
    warnings = []
    consolidated = askmod._consolidate_drafts(draft_events)
    dedup_drafts = []
    seen_d = set()
    dup_d = 0
    for d in consolidated:
        h = gatemod.digest_of(d)
        if h in seen_d:
            dup_d += 1
            continue
        seen_d.add(h)
        dedup_drafts.append(d)
    if dup_d:
        warnings.append(f"检测到 {dup_d} 份重复单据草稿，已自动去重保留 1 份")

    dedup_actions = []
    seen_a = set()
    dup_a = 0
    for evt in (action_events or []):
        act = evt.get("action_draft") if isinstance(evt, dict) and "action_draft" in evt else evt
        if isinstance(act, dict):
            key_obj = {k: v for k, v in act.items() if k != "id"}
            if isinstance(key_obj.get("payload"), dict):
                key_obj["payload"] = {
                    pk: pv for pk, pv in key_obj["payload"].items()
                    if pk not in ("oper_time", "bill_time")
                }
        else:
            key_obj = act
        h = gatemod.digest_of(key_obj)
        if h in seen_a:
            dup_a += 1
            continue
        seen_a.add(h)
        dedup_actions.append(evt)
    if dup_a:
        warnings.append(f"检测到 {dup_a} 份重复操作草稿，已自动去重保留 1 份")

    return dedup_drafts, dedup_actions, warnings


def _filter_domain_specs(specs, dprof):
    """B2 写工具边界：保留所有 L0 只读工具 + 本域白名单内的写工具，剔除越界写工具。"""
    allowed_writes = set(dprof.get("write_tools") or set())
    return [sp for sp in specs if sp.risk == "L0" or sp.name in allowed_writes]


def _profile_for(domain):
    d = "sales" if str(domain) == "retail" else str(domain or "")
    return DOMAIN_PROFILES.get(d) or {
        "title": d or "核心",
        "domains": [d] if d else ["core"],
        "max_steps": 4,
        "write_tools": set(),
        "rules": [],
    }


def _is_row_restricted(perm_ctx):
    return bool(perm_ctx is not None and not getattr(perm_ctx, "is_admin", False)
                and (getattr(perm_ctx, "depot_flag", False) or getattr(perm_ctx, "customer_flag", False)))


def _select_specs(domain, mode, eff_perm, omni_cfg, dprof, query=""):
    """按模态精确装配工具：Mode A 挂 escalate_routing；read 步只给 L0。"""
    d = "sales" if str(domain) == "retail" else str(domain or "")
    if d in ("", "core"):
        return toolsmod.REGISTRY.route(
            query, perm_ctx=eff_perm, omni_cfg=omni_cfg, domains=None,
        )
    include_writes = mode in ("single", "revision", "write")
    include_escape = mode in ("single", "revision")
    raw = toolsmod.REGISTRY.for_domain(
        d, perm_ctx=eff_perm, omni_cfg=omni_cfg,
        include_writes=include_writes, include_escape=include_escape,
    )
    if include_writes:
        return _filter_domain_specs(raw, dprof)
    return raw


def _rules_text(dprof):
    rules = dprof.get("rules") or []
    return ("# 你的职责\n" + "\n".join(f"- {r}" for r in rules)) if rules else ""


def _sticky_for_specs(specs, mode):
    names = {s.name for s in specs}
    parts = []
    if "sql_query" in names or mode == "analytics":
        parts.append(dbmod.CORE_SQL_CHEATSHEET)
    if mode == "analytics":
        try:
            idx = dbmod.schema_index()
        except Exception:
            idx = ""
        if idx:
            parts.append(idx)
    return "\n\n".join(p for p in parts if p)


def _extract_escalation_signal(out):
    if not isinstance(out, dict):
        return None
    sig = out.get("escalate_routing")
    if isinstance(sig, dict) and (sig.get("signal") == agentmod.ESCALATE_TOOL_NAME
                                  or "reason" in sig or "suggested_domains" in sig):
        return sig
    for st in out.get("steps") or []:
        if st.get("tool") == agentmod.ESCALATE_TOOL_NAME:
            obs = st.get("observation")
            if isinstance(obs, dict) and isinstance(obs.get("escalate_routing"), dict):
                return obs["escalate_routing"]
    return None


def _sum_tokens(dst, tk):
    if not isinstance(tk, dict):
        return dst
    dst["prompt"] = int(dst.get("prompt") or 0) + int(tk.get("prompt") or 0)
    dst["completion"] = int(dst.get("completion") or 0) + int(tk.get("completion") or 0)
    dst["estimated"] = bool(dst.get("estimated")) or bool(tk.get("estimated"))
    for k in ("prompt_static_est", "prompt_dynamic_est"):
        if tk.get(k) is not None:
            dst[k] = int(dst.get(k) or 0) + int(tk.get(k) or 0)
    return dst


def _collect_clarifications(out, sink):
    for c in (out or {}).get("clarifications") or []:
        if isinstance(c, dict):
            sink.append(c)
    for st in (out or {}).get("steps") or []:
        c = st.get("clarification")
        if isinstance(c, dict) and c not in sink:
            sink.append(c)


def _run_single_once(decision, text, prof, erp, history, active_actions, eff_perm,
                     omni_cfg, native_mode, tool_ctx, emit, base_context="",
                     prior_facts_block=""):
    dom = "sales" if str(decision.domain) == "retail" else str(decision.domain or "core")
    mode = decision.mode if decision.mode in ("single", "analytics", "revision") else "single"
    if mode == "analytics" and _is_row_restricted(eff_perm):
        dom, mode = "report", "single"
    dprof = _profile_for(dom)
    specs = _select_specs(dom, mode, eff_perm, omni_cfg, dprof, query=text)
    run_tools = toolsmod.to_agent_tools(specs, tool_ctx)
    sticky = _sticky_for_specs(specs, mode)

    ctx_parts = [base_context] if base_context else []
    rtxt = _rules_text(dprof)
    if rtxt:
        ctx_parts.append(rtxt)
    if prior_facts_block:
        ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + prior_facts_block)
    step_ctx = "\n\n".join(x for x in ctx_parts if x)

    max_steps = 5 if mode == "analytics" else max(4, int(dprof.get("max_steps") or 4))
    goal = text + askmod._compound_hints(text)
    # WP-3 精简上下文会忽略 context_block 的动态文本（只从 erp/history/active_actions 构建），
    # 因此 omni 模式下把职责与黑板事实同时放进 goal，避免规则/前序事实丢失。
    if omni_cfg.get("compact_context", True) and (rtxt or prior_facts_block):
        extra = []
        if rtxt:
            extra.append(rtxt)
        if prior_facts_block:
            extra.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + prior_facts_block)
        goal = goal + "\n\n" + "\n\n".join(extra)

    t0 = time.time()
    out = agentmod.run_agent(
        goal, run_tools, max_steps=max_steps, context_block=step_ctx,
        on_event=emit, sticky_context=sticky, native_tools=native_mode,
        erp=erp, history=history, active_actions=active_actions,
    )
    ms = int((time.time() - t0) * 1000)
    return out, specs, ms


def _run_single_with_escalation(decision, text, prof, erp, history, active_actions,
                                eff_perm, omni_cfg, native_mode, tool_ctx, emit,
                                base_context="", plan_usage=None, router_ms=0,
                                draft_events=None, action_events=None):
    cur = decision
    total_steps, total_obs, total_clars = [], [], []
    tot_tokens = {
        "prompt": int((plan_usage or {}).get("prompt_tokens") or 0),
        "completion": int((plan_usage or {}).get("completion_tokens") or 0),
        "estimated": bool((plan_usage or {}).get("estimated")),
    }
    step_ms_list, tools_counts, tools_names = [], [], []
    total_llm_calls = 1 if plan_usage else 0
    esc_count = 0
    esc_usage = {}
    last_out = None
    escalations_meta = []

    while True:
        prior_facts = _extract_step_facts(1, total_steps, total_obs) if total_obs else []
        prior_block = _format_prior_facts(prior_facts, max_chars=1500) if prior_facts else ""
        out, specs, ms = _run_single_once(
            cur, text, prof, erp, history, active_actions, eff_perm, omni_cfg,
            native_mode, tool_ctx, emit, base_context=base_context,
            prior_facts_block=prior_block,
        )
        last_out = out or {}
        step_ms_list.append(ms)
        tools_counts.append(len(specs))
        tools_names.append([s.name for s in specs])
        _sum_tokens(tot_tokens, last_out.get("tokens") or {})
        total_llm_calls += int((last_out.get("meta") or {}).get("llm_calls") or 0)
        total_steps.extend(last_out.get("steps") or [])
        total_obs.extend(last_out.get("observations") or [])
        _collect_clarifications(last_out, total_clars)

        sig = _extract_escalation_signal(last_out)
        if not sig or esc_count >= 1 or not last_out.get("ok", False):
            break
        new_dec = routermode.reroute_after_escalation(
            text, prof, erp=erp, perm_ctx=eff_perm, omni_cfg=omni_cfg,
            escalated_from=cur.domain, suggested_domains=sig.get("suggested_domains"),
            escalation_count=esc_count, max_escalations=1, usage_out=esc_usage,
        )
        if not new_dec:
            break
        esc_count += 1
        escalations_meta.append({"from": cur.domain, "to": new_dec.domain,
                                 "reason": str(sig.get("reason") or ""),
                                 "suggested_domains": list(sig.get("suggested_domains") or [])})
        if new_dec.mode == "dag":
            return {"_dag_plan": new_dec.plan, "decision": new_dec,
                    "prior_steps": total_steps, "prior_obs": total_obs,
                    "prior_clars": total_clars, "usage": esc_usage,
                    "tokens": tot_tokens, "llm_calls": total_llm_calls,
                    "steps_ms": step_ms_list, "tools_injected": tools_counts,
                    "tools_injected_names": tools_names,
                    "escalations": escalations_meta}
        cur = new_dec

    if not last_out or not last_out.get("ok"):
        res = dict(last_out or {"ok": False, "message": "AI 执行失败"})
        res.setdefault("actions", [])
        res.setdefault("drafts", [])
        res.setdefault("clarifications", total_clars)
        res.setdefault("partial_failures", [])
        return {"response": res, "decision": cur}

    used = [s.get("tool") for s in total_steps
            if s.get("tool") and s.get("ok") and s.get("tool") != agentmod.ESCALATE_TOOL_NAME]
    grounding = agentmod._grounding_pool(total_obs, total_steps)
    answer = str(last_out.get("answer") or "")
    grounded = agentmod.numeric_grounded(answer, grounding) if grounding else True
    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events or [], action_events or [])
    meta = dict(last_out.get("meta") or {})
    meta.update({
        "model": prof.get("model", ""),
        "omni": True,
        "mode": cur.mode,
        "router_ms": int(router_ms or 0),
        "planner_ms": int(router_ms or 0),
        "steps_ms": step_ms_list,
        "tools_injected": tools_counts,
        "tools_injected_names": tools_names,
        "llm_calls": total_llm_calls,
        "escalations": escalations_meta,
        "escalated_from": getattr(cur, "escalated_from", "") or "",
    })
    # 汇总可观测性字段（取最后一个 out 的 ttfb / empty_retries，保持列表语义）
    for k in ("empty_retries", "ttfb_ms", "deduped_count"):
        if k in meta:
            meta[k] = meta[k]
    res = {
        "ok": True,
        "tool": used[0] if len(used) == 1 else "omni_agent",
        "answer": answer,
        "data": total_obs[0] if len(total_obs) == 1 else total_obs,
        "route": "omni",
        "grounded": grounded,
        "steps": total_steps,
        "tokens": tot_tokens,
        "meta": meta,
        "drafts": dedup_drafts,
        "actions": dedup_actions,
        "clarifications": total_clars,
        "partial_failures": [],
        "plan": None,
    }
    if dedup_warns:
        res["warnings"] = dedup_warns
    return {"response": res, "decision": cur}


def _dedup_actions_semantic(action_events):
    """跨步按 semantic_key 幂等去重（保留 oper_time[:10] 与 price 维度）。"""
    try:
        from ..actions import base as actions_base
    except Exception:
        actions_base = None
    dedup = []
    seen = set()
    dup = 0
    for evt in action_events or []:
        act = evt.get("action_draft") if isinstance(evt, dict) and "action_draft" in evt else evt
        if not isinstance(act, dict):
            key = gatemod.digest_of(evt)
        else:
            sk = str(act.get("semantic_key") or "").strip()
            if not sk and actions_base is not None:
                try:
                    sk = actions_base.semantic_key(act)
                except Exception:
                    sk = ""
            key = ("sk", sk) if sk else ("digest", gatemod.digest_of({k: v for k, v in act.items() if k != "id"}))
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        dedup.append(evt)
    return dedup, dup


def run_omni_ask(text, erp=None, on_event=None, history=None, images=None,
                 previous_draft=None, attachments=None, perm_ctx=None,
                 plan_override=None):
    """Omni ERP Agent 统一入口（三模态路由 + Mode A 逃生重路由）。"""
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
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "single"},
            "drafts": [],
            "actions": [],
            "clarifications": [],
            "partial_failures": [],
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

    # ---- 路由：plan_override 优先，否则 router.route_request（唯一 RouteDecision） ----
    plan = None
    plan_usage = {}
    planner_ms = 0
    route_decision = None
    if plan_override is not None:
        ok_ov, ov_errs = plannermod.validate_plan(plan_override)
        if not ok_ov:
            return {
                "ok": False,
                "message": "执行计划校验失败：" + "；".join(ov_errs),
                "errors": ov_errs,
                "steps": [],
                "drafts": [],
                "actions": [],
                "clarifications": [],
                "partial_failures": [],
            }
        plan = plannermod.normalize_plan(plan_override, source="override")
        route_decision = routermode.RouteDecision(
            mode="dag", domain=(plan.get("domains") or [""])[0],
            domains=plan.get("domains") or [], plan=plan, source="override",
        )
    else:
        t_route = time.time()
        route_decision = routermode.route_request(
            text, prof=prof, erp=erp, active_actions=None, history=history,
            perm_ctx=eff_perm, omni_cfg=omni_cfg,
        )
        planner_ms = int((time.time() - t_route) * 1000)
        route_decision.router_ms = int(getattr(route_decision, "router_ms", planner_ms) or planner_ms)
        if getattr(route_decision, "llm_used", False):
            plan_usage = dict(getattr(route_decision, "usage", {}) or {})
            if not plan_usage:
                rt = getattr(route_decision, "router_tokens", {}) or {}
                plan_usage = {"prompt_tokens": int(rt.get("prompt") or 0),
                              "completion_tokens": int(rt.get("completion") or 0)}
        plan = route_decision.plan if route_decision.mode == "dag" else None

    # 修订歧义：多同类草稿不瞎猜，直接返回 ClarificationRequest
    if route_decision is not None and route_decision.mode == "revision":
        clar = getattr(route_decision, "clarification", None)
        if clar:
            return {
                "ok": True,
                "tool": "clarification",
                "answer": str(clar.get("question") or "请说明要修改哪一张草稿"),
                "data": clar,
                "route": "omni_clarification",
                "grounded": True,
                "steps": [],
                "tokens": {"prompt": int(plan_usage.get("prompt_tokens") or 0),
                           "completion": int(plan_usage.get("completion_tokens") or 0),
                           "estimated": bool(plan_usage.get("estimated"))},
                "meta": {"model": prof.get("model", ""), "omni": True,
                         "mode": "revision", "router_ms": planner_ms,
                         "revision_level": getattr(route_decision, "revision_level", 4)},
                "drafts": [],
                "actions": [],
                "clarifications": [clar],
                "partial_failures": [],
                "plan": None,
            }

    # plan_confirm：跨域计划先确认
    if plan is not None and plan_override is None and omni_cfg.get("plan_confirm"):
        return {
            "ok": True,
            "need_plan_confirm": True,
            "plan": plan,
            "answer": "已生成执行计划，请确认或修改",
            "route": "omni_plan_confirm",
            "grounded": True,
            "steps": [],
            "tokens": {
                "prompt": int(plan_usage.get("prompt_tokens") or 0),
                "completion": int(plan_usage.get("completion_tokens") or 0),
                "estimated": bool(plan_usage.get("estimated")),
            },
            "meta": {"model": prof.get("model", ""), "omni": True,
                     "mode": "dag", "planner_ms": planner_ms},
            "drafts": [],
            "actions": [],
            "clarifications": [],
            "partial_failures": [],
        }

    # 请求级基础上下文：不含全库 DDL（R12）；精简上下文由 agent.py/context_builder 构建
    base_context = askmod._conversation_context(history) if history else ""
    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=_emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
    )

    prior_escalation_steps = []
    prior_escalation_obs = []
    prior_escalation_clars = []
    prior_escalation_usage = {}
    prior_escalation_tokens = {}
    prior_escalation_llm_calls = 0
    prior_escalation_steps_ms = []
    prior_escalation_tools = []
    prior_escalation_tools_names = []
    prior_escalation_meta = []
    escalated_from = ""

    if plan is None:
        single_out = _run_single_with_escalation(
            route_decision, text, prof, erp, history, None, eff_perm, omni_cfg,
            native_mode, tool_ctx, _emit, base_context=base_context,
            plan_usage=plan_usage, router_ms=planner_ms,
            draft_events=draft_events, action_events=action_events,
        )
        if single_out.get("_dag_plan") is not None:
            plan = single_out["_dag_plan"]
            route_decision = single_out["decision"]
            prior_escalation_steps = single_out.get("prior_steps") or []
            prior_escalation_obs = single_out.get("prior_obs") or []
            prior_escalation_clars = single_out.get("prior_clars") or []
            prior_escalation_usage = single_out.get("usage") or {}
            prior_escalation_tokens = single_out.get("tokens") or {}
            prior_escalation_llm_calls = int(single_out.get("llm_calls") or 0)
            prior_escalation_steps_ms = single_out.get("steps_ms") or []
            prior_escalation_tools = single_out.get("tools_injected") or []
            prior_escalation_tools_names = single_out.get("tools_injected_names") or []
            prior_escalation_meta = single_out.get("escalations") or []
            escalated_from = getattr(route_decision, "escalated_from", "") or ""
        else:
            return single_out["response"]

    # ---- 跨域复合任务：分步调度领域子 Agent（M4 将升级为波次并发 + RunBlackboard） ----
    _emit({"type": "plan", "plan": plan})
    all_steps = list(prior_escalation_steps)
    all_obs = list(prior_escalation_obs)
    all_grounding_obs = agentmod._grounding_pool(prior_escalation_obs, prior_escalation_steps) if prior_escalation_obs else []
    sub_answers = []
    step_facts_map = {}
    step_obs_map = {}
    tot_tokens = {
        "prompt": int(plan_usage.get("prompt_tokens") or 0) + int((prior_escalation_usage or {}).get("prompt_tokens") or 0),
        "completion": int(plan_usage.get("completion_tokens") or 0) + int((prior_escalation_usage or {}).get("completion_tokens") or 0),
        "estimated": bool(plan_usage.get("estimated")) or bool((prior_escalation_usage or {}).get("estimated")),
    }
    _sum_tokens(tot_tokens, prior_escalation_tokens or {})
    grounded_all = True
    tools_injected_list = list(prior_escalation_tools)
    tools_injected_names = list(prior_escalation_tools_names)
    steps_ms_list = list(prior_escalation_steps_ms)
    llm_calls_total = (1 if plan_usage else 0) + int(prior_escalation_llm_calls or 0)
    all_clars = list(prior_escalation_clars)
    partial_failures = []
    if escalated_from:
        llm_calls_total += 1 if prior_escalation_usage else 0

    for pstep in plan["steps"]:
        step_no = int(pstep.get("step") or (len(steps_ms_list) + 1))
        d = "sales" if pstep.get("domain") == "retail" else pstep.get("domain")
        dprof = _profile_for(d)
        mode = str(pstep.get("mode") or plannermod.infer_step_mode(d, pstep.get("goal") or text))
        step_goal_text = str(pstep.get("goal") or text).strip()

        specs = _select_specs(d, mode, eff_perm, omni_cfg, dprof, query=step_goal_text)
        tools_injected_list.append(len(specs))
        tools_injected_names.append([s.name for s in specs])
        run_tools = toolsmod.to_agent_tools(specs, tool_ctx)

        ctx_parts = [base_context] if base_context else []
        rtxt = _rules_text(dprof)
        if rtxt:
            ctx_parts.append(rtxt)

        deps = [int(x) for x in (pstep.get("depends_on") or []) if isinstance(x, int)]
        dep_keys = deps if deps else sorted(step_facts_map.keys())
        prior_facts, prior_obs = [], []
        for dk in dep_keys:
            prior_facts.extend(step_facts_map.get(dk) or [])
            prior_obs.extend(step_obs_map.get(dk) or [])
        facts_block = _format_prior_facts(prior_facts, max_chars=1500)
        if facts_block:
            ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block)
        step_ctx = "\n\n".join(x for x in ctx_parts if x)

        sub_goal = (
            f"{step_goal_text}\n"
            f"【职责范围】你当前只负责「{pstep.get('agent') or dprof['title']}」分内工作（领域：{d}）；"
            f"不要越界替其他专员起草或重复查询前序已提供的事实，拿到本域结果或草稿后立即 final 总结。"
        )
        if omni_cfg.get("compact_context", True) and (rtxt or facts_block):
            if rtxt:
                sub_goal += "\n\n" + rtxt
            if facts_block:
                sub_goal += "\n\n# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block
        sticky = _sticky_for_specs(specs, mode)
        t_step = time.time()
        sub_out = agentmod.run_agent(
            sub_goal, run_tools,
            max_steps=int(dprof.get("max_steps") or 4),
            context_block=step_ctx, on_event=_emit,
            sticky_context=sticky, native_tools=native_mode,
            erp=erp, history=history, active_actions=None,
        )
        steps_ms_list.append(int((time.time() - t_step) * 1000))
        if not sub_out.get("ok"):
            partial_failures.append({
                "step": step_no, "domain": d,
                "error_code": sub_out.get("error_code") or "STEP_FAILED",
                "message": sub_out.get("message") or "子步骤执行失败",
            })
            continue
        ans = str(sub_out.get("answer") or "").strip()
        sub_steps = sub_out.get("steps") or []
        sub_obs = sub_out.get("observations") or []
        _collect_clarifications(sub_out, all_clars)

        sub_g_obs = agentmod._grounding_pool(sub_obs, sub_steps)
        step_facts_map[step_no] = _extract_step_facts(step_no, sub_steps, sub_obs)
        step_obs_map[step_no] = list(sub_g_obs)
        step_grounded = sub_out.get("grounded")
        if ans and (prior_obs or sub_g_obs):
            step_grounded = agentmod.numeric_grounded(ans, prior_obs + sub_g_obs)
        if step_grounded is False:
            grounded_all = False

        if ans:
            sub_answers.append((pstep.get("agent") or dprof["title"], ans))
        all_steps.extend(sub_steps)
        all_obs.extend(sub_obs)
        all_grounding_obs.extend(sub_g_obs)
        _sum_tokens(tot_tokens, sub_out.get("tokens") or {})
        llm_calls_total += int((sub_out.get("meta") or {}).get("llm_calls") or len(sub_steps) or 1)

    combined = _dedup_sub_answers(sub_answers) if sub_answers else "已完成跨域分析，请核对上方草稿与操作卡片。"
    ungrounded_numbers = []
    if all_grounding_obs:
        if not agentmod.numeric_grounded(combined, all_grounding_obs):
            grounded_all = False
            ungrounded_numbers = sorted(agentmod._numbers_in(combined) - agentmod._allow_numbers(all_grounding_obs))
        else:
            grounded_all = True

    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events, action_events)
    # 语义幂等去重（M4 前置；保留日期/单价维度）
    dedup_actions_sem, dup_sem = _dedup_actions_semantic(dedup_actions)
    if dup_sem:
        dedup_warns.append(f"检测到 {dup_sem} 份重复操作草稿，已自动去重保留 1 份")
    dedup_actions = dedup_actions_sem

    res = {
        "ok": True,
        "tool": "omni_supervisor",
        "answer": combined,
        "data": all_obs,
        "route": "omni_supervisor",
        "grounded": grounded_all,
        "steps": all_steps,
        "tokens": tot_tokens,
        "meta": {
            "model": prof.get("model", ""),
            "omni": True,
            "mode": "dag",
            "plan_steps": len(plan["steps"]),
            "plan_source": plan.get("source", ""),
            "router_ms": planner_ms,
            "planner_ms": planner_ms,
            "steps_ms": steps_ms_list,
            "tools_injected": tools_injected_list,
            "tools_injected_names": tools_injected_names,
            "llm_calls": llm_calls_total,
            "deduped_count": int(dup_sem or 0),
            "escalations": prior_escalation_meta,
            "escalated_from": escalated_from,
        },
        "drafts": dedup_drafts,
        "actions": dedup_actions,
        "clarifications": all_clars,
        "partial_failures": partial_failures,
        "plan": plan,
    }
    if ungrounded_numbers:
        res["ungrounded_numbers"] = ungrounded_numbers
    if dedup_warns:
        res["warnings"] = dedup_warns
    return res
