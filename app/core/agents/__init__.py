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
import concurrent.futures
import contextvars
import json
import re
import threading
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


def _semantic_key_for_action(act):
    """计算 ActionDraft 语义指纹；无 rows 的财务单把 amount 纳入，防误吞多单。"""
    if not isinstance(act, dict):
        return ""
    sk = str(act.get("semantic_key") or "").strip()
    if sk:
        return sk
    try:
        from ..actions import base as actions_base
        sk = actions_base.semantic_key(act)
    except Exception:
        sk = ""
    kind = str(act.get("kind") or "")
    p = act.get("payload") if isinstance(act.get("payload"), dict) else {}
    if kind == "finance.create" and not p.get("rows") and p.get("amount") not in (None, ""):
        try:
            sk = f"{sk}:amount={round(float(p.get('amount')), 2)}"
        except Exception:
            pass
    return sk


def _dedup_drafts_and_actions(draft_events, action_events):
    """按内容哈希去重 legacy 草稿，按 semantic_key 去重 ActionDraft（保留日期/单价）。"""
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
        sk = _semantic_key_for_action(act) if isinstance(act, dict) else ""
        if sk:
            key = ("semantic_key", sk)
        elif isinstance(act, dict):
            key_obj = {k: v for k, v in act.items() if k != "id"}
            key = ("digest", gatemod.digest_of(key_obj))
        else:
            key = ("digest", gatemod.digest_of(evt))
        if key in seen_a:
            dup_a += 1
            continue
        seen_a.add(key)
        dedup_actions.append(evt)
    if dup_a:
        warnings.append(f"检测到 {dup_a} 份重复操作草稿，已自动去重保留 1 份")
    return dedup_drafts, dedup_actions, warnings


def _filter_domain_specs(specs, dprof):
    """写工具边界：保留所有 L0 只读工具 + 本域白名单内的写工具，剔除越界写工具。"""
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
        if isinstance(c, dict) and c not in sink:
            sink.append(c)
    for st in (out or {}).get("steps") or []:
        c = st.get("clarification")
        if isinstance(c, dict) and c not in sink:
            sink.append(c)


# --------------------------------------------------------------------------
# Mode A / Mode B 单域执行
# --------------------------------------------------------------------------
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
                                draft_events=None, action_events=None, blackboard=None):
    from .blackboard import RunBlackboard, artifact_from_agent_result
    bb = blackboard if blackboard is not None else RunBlackboard()
    cur = decision
    total_steps, total_obs, total_clars = [], [], []
    tot_tokens = {
        "prompt": int((plan_usage or {}).get("prompt_tokens") or 0),
        "completion": int((plan_usage or {}).get("completion_tokens") or 0),
        "estimated": bool((plan_usage or {}).get("estimated")),
        "prompt_static_est": 0,
        "prompt_dynamic_est": 0,
    }
    step_ms_list, tools_counts, tools_names = [], [], []
    total_llm_calls = 1 if plan_usage else 0
    esc_count = 0
    esc_usage = {}
    last_out = None
    escalations_meta = []

    while True:
        prior_block = ""
        if esc_count > 0:
            prior_block = bb.slice_for_step([], max_chars=2400, include_escalations=True)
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
        # M3：先把已查证事实写入黑板，重路由后继续可用
        try:
            art = artifact_from_agent_result(
                step=esc_count + 1, domain=cur.domain, mode=cur.mode, out=last_out,
                actions=list(action_events or []), drafts=list(draft_events or []),
                clarifications=list(total_clars), escalated=True,
                escalated_from=cur.domain,
            )
            bb.add_escalation_artifact(art, escalated_from=cur.domain,
                                       reason=str(sig.get("reason") or ""))
        except Exception:
            pass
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
            # 重路由用量与 token 记入 base，供 DAG 汇总
            _sum_tokens(tot_tokens, {
                "prompt": int((esc_usage or {}).get("prompt_tokens") or 0),
                "completion": int((esc_usage or {}).get("completion_tokens") or 0),
                "estimated": bool((esc_usage or {}).get("estimated")),
            })
            if esc_usage:
                total_llm_calls += 1
            return {"_dag_plan": new_dec.plan, "decision": new_dec,
                    "prior_steps": total_steps, "prior_obs": total_obs,
                    "prior_clars": total_clars, "usage": esc_usage,
                    "tokens": tot_tokens, "llm_calls": total_llm_calls,
                    "steps_ms": step_ms_list, "tools_injected": tools_counts,
                    "tools_injected_names": tools_names,
                    "escalations": escalations_meta, "blackboard": bb}
        cur = new_dec

    if not last_out or not last_out.get("ok"):
        res = dict(last_out or {"ok": False, "message": "AI 执行失败"})
        res.setdefault("actions", [])
        res.setdefault("drafts", [])
        res.setdefault("clarifications", total_clars)
        res.setdefault("partial_failures", [])
        return {"response": res, "decision": cur, "blackboard": bb}

    used = [s.get("tool") for s in total_steps
            if s.get("tool") and s.get("ok") and s.get("tool") != agentmod.ESCALATE_TOOL_NAME]
    grounding = list(bb.grounding_pool(None) or [])
    for g in agentmod._grounding_pool(total_obs, total_steps):
        if g not in grounding:
            grounding.append(g)
    answer = str(last_out.get("answer") or "")
    grounded = agentmod.numeric_grounded(answer, grounding) if grounding else True
    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events or [], action_events or [])
    meta = dict(last_out.get("meta") or {})
    meta.setdefault("empty_retries", 0)
    meta.setdefault("ttfb_ms", [])
    meta.setdefault("deduped_count", 0)
    meta.update({
        "model": prof.get("model", ""),
        "omni": True,
        "mode": cur.mode,
        "router_ms": int(router_ms or 0),
        "planner_ms": int(router_ms or 0),
        "steps_ms": step_ms_list,
        "tools_injected": tools_counts,
        "tools_injected_names": tools_names,
        "llm_calls": total_llm_calls + (1 if esc_usage else 0),
        "escalations": escalations_meta,
        "escalated_from": getattr(cur, "escalated_from", "") or "",
    })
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
    return {"response": res, "decision": cur, "blackboard": bb}


# --------------------------------------------------------------------------
# M4：DAG 波次并发 + 写步骤后置契约状态机 + 语义幂等去重
# --------------------------------------------------------------------------
def _wave_parallel_cap(omni_cfg):
    """读取 omni.max_wave_parallel：默认 6，硬上限 12；<=1 降级串行。"""
    raw = (omni_cfg or {}).get("max_wave_parallel", 6)
    if raw is None or raw == "":
        raw = 6
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 6
    if val <= 1:
        return 1
    return min(12, val)


def _compute_waves(steps):
    """按 depends_on 计算拓扑深度波次；同波次按 step 编号升序。"""
    by_no = {int(s.get("step")): s for s in steps if isinstance(s, dict) and s.get("step") is not None}
    depth = {}

    def calc(no, stack=None):
        if no in depth:
            return depth[no]
        st = by_no.get(no) or {}
        deps = [int(x) for x in (st.get("depends_on") or []) if isinstance(x, int) and x in by_no]
        if not deps:
            depth[no] = 0
            return 0
        d = 1 + max(calc(x, stack) for x in deps)
        depth[no] = d
        return d

    for no in sorted(by_no):
        calc(no)
    waves = {}
    for no in sorted(by_no):
        waves.setdefault(depth[no], []).append(by_no[no])
    return [waves[k] for k in sorted(waves)]


def _numbers_for_keys(obj, keys):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys:
                if isinstance(v, bool):
                    pass
                elif isinstance(v, (int, float)):
                    out.append(float(v))
                elif isinstance(v, str):
                    try:
                        out.append(float(v))
                    except Exception:
                        pass
            if isinstance(v, (dict, list)):
                out.extend(_numbers_for_keys(v, keys))
    elif isinstance(obj, list):
        for x in obj:
            out.extend(_numbers_for_keys(x, keys))
    return out


def _find_bool_keys(obj, keys):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, (bool, int, str)):
                out.append(v)
            if isinstance(v, (dict, list)):
                out.extend(_find_bool_keys(v, keys))
    elif isinstance(obj, list):
        for x in obj:
            out.extend(_find_bool_keys(x, keys))
    return out


def _optional_condition_blocked(pstep, blackboard, deps):
    """判断写步骤的 optional_condition 是否被上游事实阻断（阴性条件不误起草）。"""
    cond = str(pstep.get("optional_condition") or "").strip()
    if not cond:
        return False
    include_esc = bool(blackboard.escalation_artifacts())
    facts_text = blackboard.slice_for_step(deps, max_chars=4000, include_escalations=include_esc)
    obs = blackboard.grounding_pool(deps, include_escalations=include_esc)
    obs_text = json.dumps(obs, ensure_ascii=False, default=str)
    text_all = facts_text + "\n" + obs_text

    # 上游明确失败/目标不存在
    if any(k in cond for k in ("存在", "找到", "有记录")) and any(
            k in text_all for k in ("未找到", "不存在", "无记录", "not found")):
        return True
    if deps:
        dep_arts = [blackboard.get(d) for d in deps]
        if dep_arts and all(a is not None and not a.ok for a in dep_arts):
            return True

    if any(k in cond for k in ("库存", "低于", "小于", "不足", "安全线")):
        m = re.search(r"(\d+(?:\.\d+)?)", cond)
        threshold = float(m.group(1)) if m else None
        stock_keys = {
            "stock", "stock_qty", "current_stock", "available", "on_hand",
            "oper_number", "basic_number", "qty", "currentStock", "stockNum",
            "库存", "数量", "available_stock", "actual_stock",
        }
        vals = _numbers_for_keys(obs, stock_keys)
        if not vals:
            for mm in re.finditer(r"(?:库存|stock|qty|数量)[^\d-]{0,8}(\d+(?:\.\d+)?)", text_all, re.I):
                try:
                    vals.append(float(mm.group(1)))
                except Exception:
                    pass
        if threshold is not None and vals:
            return all(v >= threshold for v in vals)
        flags = _find_bool_keys(obs, {"low_stock", "below_safety", "is_low", "stock_warning", "need_restock"})
        if flags:
            return not any(bool(x) for x in flags)
        if any(k in text_all for k in ("库存充足", "不低于安全线", "高于安全线", "无需补货")):
            return True
        if any(k in text_all for k in ("库存不足", "低于安全线")):
            return False

    if any(k in text_all for k in ("条件不满足", "未满足条件", "已跳过")):
        return True
    return False


def _merge_artifact(dst, src):
    for n in src.notes or []:
        if n not in dst.notes:
            dst.notes.append(n)
    for f in src.structured_facts or []:
        if f not in dst.structured_facts:
            dst.structured_facts.append(f)
    for k, v in (src.resolved_entities or {}).items():
        if k not in dst.resolved_entities or dst.resolved_entities[k] != v:
            cur = dst.resolved_entities.get(k)
            if cur is None:
                dst.resolved_entities[k] = v
            elif isinstance(cur, list):
                if v not in cur:
                    cur.append(v)
            else:
                dst.resolved_entities[k] = [cur, v]
    for a in src.actions or []:
        if a not in dst.actions:
            dst.actions.append(a)
    for c in src.clarifications or []:
        if c not in dst.clarifications:
            dst.clarifications.append(c)
    for o in src.grounding_observations or []:
        dst.grounding_observations.append(o)
    for d in src.drafts or []:
        if d not in dst.drafts:
            dst.drafts.append(d)
    if src.answer:
        dst.answer = src.answer
    dst.ok = bool(dst.ok or src.ok)
    return dst


def _failure_dag_result(step_no, domain, mode, message, error_code="STEP_FAILED", ms=0):
    from .blackboard import StepArtifact
    art = StepArtifact(step=step_no, domain=domain, mode=mode, ok=False)
    return {
        "step": step_no, "domain": domain, "mode": mode, "ok": False,
        "skipped": False, "incomplete": False, "artifact": art,
        "raw_obs": [], "raw_steps": [], "answer": "", "tokens": {},
        "meta": {}, "ms": int(ms or 0), "tools_count": 0, "tools_names": [],
        "action_events": [], "draft_events": [],
        "partial_failure": {"step": step_no, "domain": domain,
                            "error_code": error_code, "message": str(message)[:300]},
    }


def _execute_dag_step(pstep, common):
    from .blackboard import StepArtifact, artifact_from_agent_result
    step_no = int(pstep.get("step") or 1)
    d = "sales" if pstep.get("domain") == "retail" else pstep.get("domain")
    dprof = _profile_for(d)
    mode = str(pstep.get("mode") or plannermod.infer_step_mode(d, pstep.get("goal") or common["text"]))
    if mode not in ("read", "write"):
        mode = "read"
    goal_text = str(pstep.get("goal") or common["text"]).strip()
    deps = [int(x) for x in (pstep.get("depends_on") or []) if isinstance(x, int)]
    bb = common["blackboard"]
    include_esc = bool(bb.escalation_artifacts())
    local = {"draft_events": [], "action_events": [], "clarifications": []}

    def step_emit(evt):
        et = (evt or {}).get("type")
        if et == "draft":
            payload = evt.get("payload") or {}
            if "bills" in payload:
                local["draft_events"].append(payload)
        elif et == "action_draft":
            local["action_events"].append(evt.get("payload") or {})
        elif et == "clarification":
            local["clarifications"].append(evt.get("payload") or {})
        if common.get("on_event"):
            with common["on_event_lock"]:
                try:
                    common["on_event"](evt)
                except Exception:
                    pass

    try:
        specs = _select_specs(d, mode, common["eff_perm"], common["omni_cfg"], dprof, query=goal_text)
        tool_ctx = toolsmod.ToolContext(
            erp=common["erp"], on_event=step_emit, images=common.get("images"),
            previous_draft=common.get("previous_draft"),
            attachments=common.get("attachments"), perm_ctx=common["eff_perm"],
        )
        run_tools = toolsmod.to_agent_tools(specs, tool_ctx)
        facts_block = bb.slice_for_step(deps, max_chars=2400, include_escalations=include_esc)
        prior_obs = bb.grounding_pool(deps, include_escalations=include_esc)

        ctx_parts = [common.get("base_context")] if common.get("base_context") else []
        rtxt = _rules_text(dprof)
        if rtxt:
            ctx_parts.append(rtxt)
        if facts_block:
            ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block)
        step_ctx = "\n\n".join(x for x in ctx_parts if x)

        sub_goal = (
            f"{goal_text}\n"
            f"【职责范围】你当前只负责「{pstep.get('agent') or dprof['title']}」分内工作（领域：{d}）；"
            f"不要越界替其他专员起草或重复查询前序已提供的事实，拿到本域结果或草稿后立即 final 总结。"
        )
        if common["omni_cfg"].get("compact_context", True) and (rtxt or facts_block):
            if rtxt:
                sub_goal += "\n\n" + rtxt
            if facts_block:
                sub_goal += "\n\n# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block
        sticky = _sticky_for_specs(specs, mode)
        # 阴性条件前置判定：上游事实明确不满足 optional_condition 时直接跳过，
        # 绝不调用写工具（防止模型无视条件误起草）。
        if mode == "write" and str(pstep.get("optional_condition") or "").strip() \
                and _optional_condition_blocked(pstep, bb, deps):
            skip_answer = "上游条件未满足，已跳过该写步骤。"
            art = StepArtifact(
                step=step_no, domain=d, mode=mode, ok=True, answer=skip_answer,
                notes=["上游条件未满足，已跳过写步骤"],
            )
            return {
                "step": step_no, "domain": d, "mode": mode, "ok": True,
                "skipped": True, "incomplete": False, "artifact": art,
                "raw_obs": [], "raw_steps": [], "answer": skip_answer,
                "tokens": {}, "meta": {}, "ms": 0,
                "tools_count": len(specs), "tools_names": [s.name for s in specs],
                "action_events": [], "draft_events": [], "partial_failure": None,
            }
        max_steps = 3 if mode == "read" else min(4, max(3, int(dprof.get("max_steps") or 4)))
        if d == "analytics" and mode == "read":
            max_steps = 4

        t0 = time.time()
        sub_out = agentmod.run_agent(
            sub_goal, run_tools, max_steps=max_steps, context_block=step_ctx,
            on_event=step_emit, sticky_context=sticky, native_tools=common["native_mode"],
            erp=common["erp"], history=common.get("history"),
            active_actions=common.get("active_actions"),
        )
        ms = int((time.time() - t0) * 1000)
        if not isinstance(sub_out, dict):
            sub_out = {"ok": False, "message": "子 Agent 返回格式异常"}
        if not sub_out.get("ok"):
            art = artifact_from_agent_result(
                step_no, d, mode, sub_out, actions=list(local["action_events"]),
                drafts=list(local["draft_events"]), clarifications=list(local["clarifications"]),
            )
            return {
                "step": step_no, "domain": d, "mode": mode, "ok": False,
                "skipped": False, "incomplete": False, "artifact": art,
                "raw_obs": list(sub_out.get("observations") or []),
                "raw_steps": list(sub_out.get("steps") or []),
                "answer": str(sub_out.get("answer") or ""), "tokens": dict(sub_out.get("tokens") or {}),
                "meta": dict(sub_out.get("meta") or {}), "ms": ms,
                "tools_count": len(specs), "tools_names": [s.name for s in specs],
                "action_events": list(local["action_events"]),
                "draft_events": list(local["draft_events"]),
                "partial_failure": {
                    "step": step_no, "domain": d,
                    "error_code": sub_out.get("error_code") or "STEP_FAILED",
                    "message": sub_out.get("message") or "子步骤执行失败",
                },
            }

        art = artifact_from_agent_result(
            step_no, d, mode, sub_out, actions=list(local["action_events"]),
            drafts=list(local["draft_events"]), clarifications=list(local["clarifications"]),
        )
        skipped = False
        incomplete = False
        partial_failure = None
        raw_obs = list(sub_out.get("observations") or [])
        raw_steps = list(sub_out.get("steps") or [])
        tokens = dict(sub_out.get("tokens") or {})
        meta = dict(sub_out.get("meta") or {})
        answer = str(sub_out.get("answer") or "")

        # 写步骤后置契约状态机（仅无 optional_condition 阻断时补 1 步收口）
        if mode == "write" and not art.actions and not art.clarifications and not art.drafts:
            if _optional_condition_blocked(pstep, bb, deps):
                skipped = True
                answer = "上游条件未满足，已跳过该写步骤。"
                art.answer = answer
                art.ok = True
                if "上游条件未满足，已跳过写步骤" not in art.notes:
                    art.notes.append("上游条件未满足，已跳过写步骤")
            else:
                retry_goal = (
                    sub_goal + "\n\n【强制收口】请立即调用写工具起草，或说明缺失参数并返回澄清；"
                    "不要继续查询，也不要重复已完成的查询。"
                )
                t1 = time.time()
                retry_out = agentmod.run_agent(
                    retry_goal, run_tools, max_steps=1, context_block=step_ctx,
                    on_event=step_emit, sticky_context=sticky, native_tools=common["native_mode"],
                    erp=common["erp"], history=common.get("history"),
                    active_actions=common.get("active_actions"),
                )
                ms += int((time.time() - t1) * 1000)
                if not isinstance(retry_out, dict):
                    retry_out = {"ok": False, "message": "子 Agent 重试返回格式异常"}
                retry_art = artifact_from_agent_result(
                    step_no, d, mode, retry_out, actions=list(local["action_events"]),
                    drafts=list(local["draft_events"]), clarifications=list(local["clarifications"]),
                )
                _merge_artifact(art, retry_art)
                raw_obs.extend(retry_out.get("observations") or [])
                raw_steps.extend(retry_out.get("steps") or [])
                _sum_tokens(tokens, retry_out.get("tokens") or {})
                rmeta = retry_out.get("meta") or {}
                meta["llm_calls"] = int(meta.get("llm_calls") or 0) + int(rmeta.get("llm_calls") or 0)
                meta["empty_retries"] = int(meta.get("empty_retries") or 0) + int(rmeta.get("empty_retries") or 0)
                if rmeta.get("ttfb_ms"):
                    meta.setdefault("ttfb_ms", [])
                    meta["ttfb_ms"] = list(meta.get("ttfb_ms") or []) + list(rmeta.get("ttfb_ms") or [])
                if retry_out.get("answer"):
                    answer = str(retry_out.get("answer") or "")
                if not art.actions and not art.clarifications and not art.drafts:
                    incomplete = True
                    partial_failure = {
                        "step": step_no, "domain": d,
                        "error_code": "STEP_INCOMPLETE",
                        "message": "写步骤未产出草稿或澄清",
                    }
                    if "写步骤未产出草稿或澄清" not in art.notes:
                        art.notes.append("写步骤未产出草稿或澄清")

        # 下游数字接地：黑板依赖池 + 本步完整观察池
        sub_g_obs = agentmod._grounding_pool(raw_obs, raw_steps)
        if answer and (prior_obs or sub_g_obs):
            if not agentmod.numeric_grounded(answer, prior_obs + sub_g_obs):
                # 保留原答案，最终整体接地会复核；不阻断其他分支
                pass

        return {
            "step": step_no, "domain": d, "mode": mode, "ok": bool(art.ok),
            "skipped": skipped, "incomplete": incomplete, "artifact": art,
            "raw_obs": raw_obs, "raw_steps": raw_steps, "answer": answer,
            "tokens": tokens, "meta": meta, "ms": ms,
            "tools_count": len(specs), "tools_names": [s.name for s in specs],
            "action_events": list(local["action_events"]),
            "draft_events": list(local["draft_events"]),
            "partial_failure": partial_failure,
        }
    except Exception as e:
        return _failure_dag_result(step_no, d or "", mode, str(e)[:300],
                                   error_code="STEP_EXCEPTION")


def _run_dag_plan(plan, common, base_tokens=None, base_llm_calls=0,
                  base_steps_ms=None, base_tools=None, base_tools_names=None,
                  prior_steps=None, prior_obs=None, prior_clars=None,
                  escalations_meta=None, escalated_from="", plan_usage=None,
                  planner_ms=0):
    from .blackboard import RunBlackboard
    bb = common["blackboard"]
    cap = _wave_parallel_cap(common["omni_cfg"])
    waves = _compute_waves(plan.get("steps") or [])
    results_by_step = {}
    wave_meta = []
    for wi, wave_steps in enumerate(waves):
        wave_steps = sorted(wave_steps, key=lambda s: int(s.get("step") or 0))
        write_count = sum(1 for s in wave_steps
                          if str(s.get("mode") or plannermod.infer_step_mode(
                              s.get("domain"), s.get("goal") or "")) == "write")
        max_workers = min(cap, len(wave_steps))
        run_parallel = (len(wave_steps) > 1 and max_workers >= 2 and write_count <= 1)
        wave_meta.append({
            "wave": wi,
            "steps": [int(s.get("step") or 0) for s in wave_steps],
            "parallel": bool(run_parallel),
            "max_workers": max_workers if run_parallel else 1,
        })
        if run_parallel:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = []
                for pstep in wave_steps:
                    ctx = contextvars.copy_context()
                    futs.append((pstep, pool.submit(ctx.run, _execute_dag_step, pstep, common)))
                for pstep, fut in futs:
                    step_no = int(pstep.get("step") or 0)
                    try:
                        res = fut.result()
                    except Exception as e:
                        res = _failure_dag_result(
                            step_no, pstep.get("domain") or "",
                            pstep.get("mode") or "read", str(e)[:300],
                            error_code="STEP_EXCEPTION",
                        )
                    results_by_step[step_no] = res
        else:
            for pstep in wave_steps:
                step_no = int(pstep.get("step") or 0)
                results_by_step[step_no] = _execute_dag_step(pstep, common)
        # 同波次按 step 编号升序提交黑板，保证确定性
        for pstep in wave_steps:
            step_no = int(pstep.get("step") or 0)
            res = results_by_step.get(step_no)
            if res and res.get("artifact") is not None:
                bb.put(res["artifact"])

    ordered = [results_by_step[int(s.get("step") or 0)]
               for s in sorted(plan.get("steps") or [], key=lambda x: int(x.get("step") or 0))
               if int(s.get("step") or 0) in results_by_step]

    all_steps = list(prior_steps or [])
    all_obs = list(prior_obs or [])
    all_clars = list(prior_clars or [])
    sub_answers = []
    partial_failures = []
    tools_injected = list(base_tools or [])
    tools_injected_names = list(base_tools_names or [])
    steps_ms_list = list(base_steps_ms or [])
    tot_tokens = dict(base_tokens or {
        "prompt": int((plan_usage or {}).get("prompt_tokens") or 0),
        "completion": int((plan_usage or {}).get("completion_tokens") or 0),
        "estimated": bool((plan_usage or {}).get("estimated")),
    })
    tot_tokens.setdefault("prompt_static_est", 0)
    tot_tokens.setdefault("prompt_dynamic_est", 0)
    llm_calls_total = int(base_llm_calls or (1 if plan_usage else 0))
    empty_retries_total = 0
    ttfb_list = []
    deduped_count = 0
    ordered_action_events, ordered_draft_events = [], []
    any_ok = False
    any_skipped = False

    for res in ordered:
        d = res.get("domain") or ""
        dprof = _profile_for(d)
        all_steps.extend(res.get("raw_steps") or [])
        all_obs.extend(res.get("raw_obs") or [])
        if res.get("ok"):
            any_ok = True
        if res.get("skipped"):
            any_skipped = True
        if res.get("answer"):
            sub_answers.append((dprof.get("title") or d, res["answer"]))
        if res.get("partial_failure"):
            partial_failures.append(res["partial_failure"])
        tools_injected.append(int(res.get("tools_count") or 0))
        tools_injected_names.append(list(res.get("tools_names") or []))
        steps_ms_list.append(int(res.get("ms") or 0))
        _sum_tokens(tot_tokens, res.get("tokens") or {})
        rmeta = res.get("meta") or {}
        llm_calls_total += int(rmeta.get("llm_calls") or 0)
        empty_retries_total += int(rmeta.get("empty_retries") or 0)
        ttfb_list.extend(rmeta.get("ttfb_ms") or [])
        deduped_count += int(rmeta.get("deduped_count") or 0)
        ordered_action_events.extend(res.get("action_events") or [])
        ordered_draft_events.extend(res.get("draft_events") or [])

    all_clars = list(dict.fromkeys(
        [c for c in all_clars if isinstance(c, dict)]
        + [c for c in bb.clarifications if isinstance(c, dict)]
    ))

    combined = _dedup_sub_answers(sub_answers) if sub_answers else "已完成跨域分析，请核对上方草稿与操作卡片。"
    grounding_all = list(bb.grounding_pool(None) or [])
    for o in agentmod._grounding_pool(all_obs, all_steps):
        if o not in grounding_all:
            grounding_all.append(o)
    ungrounded_numbers = []
    grounded_all = True
    if grounding_all:
        if not agentmod.numeric_grounded(combined, grounding_all):
            grounded_all = False
            ungrounded_numbers = sorted(agentmod._numbers_in(combined) - agentmod._allow_numbers(grounding_all))

    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(
        ordered_draft_events, ordered_action_events,
    )
    cross_dup = max(0, len(ordered_action_events) - len(dedup_actions))
    deduped_count += cross_dup

    ok = bool(any_ok or any_skipped or dedup_actions or all_clars)
    res = {
        "ok": ok,
        "tool": "omni_supervisor",
        "answer": combined,
        "data": all_obs[0] if len(all_obs) == 1 else all_obs,
        "route": "omni_supervisor",
        "grounded": grounded_all,
        "steps": all_steps,
        "tokens": tot_tokens,
        "meta": {
            "model": common["prof"].get("model", ""),
            "omni": True,
            "mode": "dag",
            "plan_steps": len(plan.get("steps") or []),
            "plan_source": plan.get("source", ""),
            "router_ms": planner_ms,
            "planner_ms": planner_ms,
            "steps_ms": steps_ms_list,
            "waves": wave_meta,
            "max_wave_parallel": cap,
            "tools_injected": tools_injected,
            "tools_injected_names": tools_injected_names,
            "llm_calls": llm_calls_total,
            "empty_retries": empty_retries_total,
            "ttfb_ms": ttfb_list,
            "deduped_count": deduped_count,
            "escalations": list(escalations_meta or []),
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


# --------------------------------------------------------------------------
# 统一入口
# --------------------------------------------------------------------------
def run_omni_ask(text, erp=None, on_event=None, history=None, images=None,
                 previous_draft=None, attachments=None, perm_ctx=None,
                 plan_override=None):
    """Omni ERP Agent 统一入口（三模态 + 波次 DAG + RunBlackboard）。"""
    from .blackboard import RunBlackboard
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

    base_context = askmod._conversation_context(history) if history else ""
    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=_emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
    )
    blackboard = RunBlackboard()

    prior_escalation_steps = []
    prior_escalation_obs = []
    prior_escalation_clars = []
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
            blackboard=blackboard,
        )
        if single_out.get("_dag_plan") is not None:
            plan = single_out["_dag_plan"]
            route_decision = single_out["decision"]
            prior_escalation_steps = single_out.get("prior_steps") or []
            prior_escalation_obs = single_out.get("prior_obs") or []
            prior_escalation_clars = single_out.get("prior_clars") or []
            prior_escalation_tokens = single_out.get("tokens") or {}
            prior_escalation_llm_calls = int(single_out.get("llm_calls") or 0)
            prior_escalation_steps_ms = single_out.get("steps_ms") or []
            prior_escalation_tools = single_out.get("tools_injected") or []
            prior_escalation_tools_names = single_out.get("tools_injected_names") or []
            prior_escalation_meta = single_out.get("escalations") or []
            escalated_from = getattr(route_decision, "escalated_from", "") or ""
        else:
            return single_out["response"]

    _emit({"type": "plan", "plan": plan})
    common = {
        "text": text, "prof": prof, "erp": erp, "history": history,
        "active_actions": None, "eff_perm": eff_perm, "omni_cfg": omni_cfg,
        "native_mode": native_mode, "base_context": base_context,
        "blackboard": blackboard, "on_event": on_event,
        "on_event_lock": threading.Lock(), "images": images,
        "previous_draft": previous_draft, "attachments": attachments,
    }
    base_tokens = {
        "prompt": int(plan_usage.get("prompt_tokens") or 0),
        "completion": int(plan_usage.get("completion_tokens") or 0),
        "estimated": bool(plan_usage.get("estimated")),
        "prompt_static_est": 0,
        "prompt_dynamic_est": 0,
    }
    if prior_escalation_tokens:
        base_tokens = dict(prior_escalation_tokens)
    base_llm_calls = (1 if plan_usage else 0) + int(prior_escalation_llm_calls or 0)
    if prior_escalation_tokens and plan_usage:
        # prior_escalation_tokens 已包含首轮 plan_usage，避免重复计数
        base_llm_calls = int(prior_escalation_llm_calls or 0)
    res = _run_dag_plan(
        plan, common, base_tokens=base_tokens, base_llm_calls=base_llm_calls,
        base_steps_ms=prior_escalation_steps_ms,
        base_tools=prior_escalation_tools,
        base_tools_names=prior_escalation_tools_names,
        prior_steps=prior_escalation_steps,
        prior_obs=prior_escalation_obs,
        prior_clars=prior_escalation_clars,
        escalations_meta=prior_escalation_meta,
        escalated_from=escalated_from,
        plan_usage=plan_usage, planner_ms=planner_ms,
    )
    return res
