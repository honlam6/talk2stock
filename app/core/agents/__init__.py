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
import copy
import json
import re
import threading
import time

from .. import agent as agentmod
from .. import ask as askmod
from .. import config as cfgmod
from .. import contracts as contractsmod
from .. import dbread as dbmod
from .. import gate as gatemod
from .. import ledger as ledgermod
from .. import perms as permsmod
from .. import tools as toolsmod
from ..actions.schema import SUPPLIER_TYPE_VALUES
from ..erp import get_client
from ..runtime import (
    ExecutionBudget,
    FSMState,
    OrchestrationFSM,
    RunTrace,
    stage_bus,
    trace_store,
    verify_final_response,
)
from . import planner as plannermod
from . import single_core as singlecoremod
from .profiles import DOMAIN_PROFILES

from . import router as routermode
from .router import (
    BYPASS_CONFIRM_RE,
    L4_DENY_RE,
    PRIVACY_DENY_RE,
    detect_domains,
    is_out_of_scope,
    plan_task,
)

_SUB_AGENT_BOILERPLATE_RE = re.compile(
    r"^(?:【[^】]{1,16}】\s*)?"
    r"(?:查询了\s*\d+\s*步但没有得到可用的数据.*"
    r"|未能通过工具获取该问题所需的系统数据.*"
    r"|.*(?:不在.{0,12}职责范围|超出.{0,10}职责范围|交由.{0,10}专员|需由.{0,10}专员(?:提供|处理|查询|负责)|由(?:其他|后续)步骤处理|属于.{0,8}域数据).*)$"
)


def _dedup_sub_answers(sub_answers):
    """把多个子 Agent 的结果自然融合成一份统一回答：
    去掉内部【xx专员】角色前缀与跨步套话，按句去重后无缝拼接，用户只看到一个完整结论。"""
    seen = set()
    cleaned_blocks = []
    for _label, text in sub_answers:
        raw = str(text or "").strip()
        if not raw:
            continue
        # 去掉模型偶发自报家门的前缀，如【财务专员】
        raw = re.sub(r"^【[^】]{1,16}】\s*", "", raw)
        parts = re.split(r"(?<=[。！？\n])", raw)
        kept = []
        for seg in parts:
            norm = seg.strip()
            if not norm:
                continue
            if _SUB_AGENT_BOILERPLATE_RE.match(norm):
                continue
            norm_key = re.sub(r"\s+", " ", norm)
            if norm_key in seen:
                continue
            seen.add(norm_key)
            kept.append(seg)
        body = "".join(kept).strip()
        if body:
            cleaned_blocks.append(body)
    if not cleaned_blocks and sub_answers:
        # 全被套话过滤时兜底保留首条非空回答，不返回空串
        for _label, text in sub_answers:
            t = re.sub(r"^【[^】]{1,16}】\s*", "", str(text or "").strip())
            if t:
                return t
    return "\n\n".join(cleaned_blocks)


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


_PACK_SUFFIX_RE = re.compile(
    r"\s+(?:\d+(?:\.\d+)?(?:ml|l|g|kg|瓶|箱|件|袋|包|盒|个|卷|根|条)?\s*[*×xX/]\s*\S+|\S*[*×/]\S*)$",
    re.I,
)
_ADDITIVE_BILL_CUE_RE = re.compile(r"再开|再生成|另外|同时|再加一张|再录一张|顺便再|再来一张|新开一张")


def _extract_replace_slot(act):
    if not isinstance(act, dict):
        return None
    meta = act.get("meta")
    if isinstance(meta, dict):
        rs = meta.get("replace_slot")
        if isinstance(rs, int) and not isinstance(rs, bool) and rs >= 0:
            return rs
    return None


def _item_match_keys(act):
    """提取 ActionDraft 行项目的去重比对键（material_id + 去尾规格/包装后的基础名）。"""
    mids = set()
    names = set()
    p = act.get("payload") if isinstance(act, dict) and isinstance(act.get("payload"), dict) else {}
    rows = p.get("items") or p.get("rows") or []
    if not isinstance(rows, list):
        return mids, names
    for it in rows:
        if not isinstance(it, dict):
            continue
        mid = it.get("material_id")
        if mid in (None, ""):
            mid = it.get("materialId")
        if mid not in (None, ""):
            mids.add(str(mid).strip())
        raw_nm = str(it.get("name") or it.get("material") or "").strip()
        if raw_nm:
            norm = re.sub(r"\s+", " ", raw_nm).lower()
            base = _PACK_SUFFIX_RE.sub("", norm).strip()
            names.add(base or norm)
    return mids, names


def _action_price_sig(act):
    """提取用于去重保护的价格/金额指纹，防止误吞不同单价或金额的合法多单。"""
    if not isinstance(act, dict):
        return None
    kind = str(act.get("kind") or "").strip()
    p = act.get("payload") if isinstance(act.get("payload"), dict) else {}

    def _f(v):
        try:
            return round(float(v), 2)
        except Exception:
            return 0.0

    if kind == "bill.create":
        rows = p.get("items") or p.get("rows") or []
        if not isinstance(rows, list):
            return None
        pairs = []
        for it in rows:
            if not isinstance(it, dict):
                continue
            mid = it.get("material_id")
            if mid in (None, ""):
                mid = it.get("materialId")
            raw_nm = str(it.get("name") or it.get("material") or "").strip()
            norm = re.sub(r"\s+", " ", raw_nm).lower()
            base = _PACK_SUFFIX_RE.sub("", norm).strip() or norm
            key = str(mid).strip() if mid not in (None, "") else base
            pr = it.get("price")
            if pr in (None, ""):
                pr = it.get("unit_price")
            pairs.append((key, _f(pr)))
        return ("bill", tuple(sorted(pairs)))
    if kind == "finance.create":
        amt = p.get("amount")
        if amt in (None, ""):
            rows = [r for r in (p.get("rows") or []) if isinstance(r, dict)]
            amt = sum(abs(_f(r.get("eachAmount"))) for r in rows)
        return ("finance", round(abs(_f(amt)), 2))
    return None


def _has_missing_price_warning(act):
    if not isinstance(act, dict):
        return False
    warns = act.get("warnings") or []
    return any(("未填单价" in str(w)) or ("未指定单价" in str(w)) for w in warns)


def _dedupe_same_turn_actions(action_events):
    """同轮自我修正折叠：
    1) 共享相同 meta.replace_slot；
    2) 共享 (kind, biz, party, day, price_sig) 且至少一个商品重合；
    3) 同 (kind, biz, party, day) 且商品集合完全一致，且前序草稿带「未填单价/未指定单价」告警（同轮畸形键自我修正）。
    仅保留最新一份（保持非冲突草稿原有顺序）。不同商品、不同日期、不同明确单价/金额的多单不会被误折叠。"""
    kept = []
    meta_list = []
    for evt in (action_events or []):
        act = evt.get("action_draft") if isinstance(evt, dict) and "action_draft" in evt else evt
        if not isinstance(act, dict):
            kept.append(evt)
            meta_list.append(None)
            continue
        rs = _extract_replace_slot(act)
        kind = str(act.get("kind") or "").strip()
        p = act.get("payload") if isinstance(act.get("payload"), dict) else {}
        biz = str(p.get("biz") or p.get("sub_type") or p.get("ftype") or "").strip().lower()
        party = str(p.get("party") or p.get("supplier") or p.get("customer") or "").strip().lower()
        day = str(p.get("oper_time") or p.get("bill_time") or "")[:10]
        psig = _action_price_sig(act)
        mids, names = _item_match_keys(act)
        sig = (kind, biz, party, day, psig) if kind else None
        base_sig = (kind, biz, party, day) if kind else None
        miss_price = _has_missing_price_warning(act)
        cur_info = (rs, sig, base_sig, mids, names, miss_price)

        hit_indices = []
        for idx, prev_info in enumerate(meta_list):
            if prev_info is None:
                continue
            p_rs, p_sig, p_base_sig, p_mids, p_names, p_miss_price = prev_info
            if rs is not None and p_rs is not None and rs == p_rs:
                hit_indices.append(idx)
                continue
            if sig is not None and p_sig == sig:
                if (mids and p_mids and (mids & p_mids)) or (names and p_names and (names & p_names)):
                    hit_indices.append(idx)
                    continue
            if (
                base_sig is not None
                and p_base_sig == base_sig
                and p_miss_price
                and ((mids and p_mids and mids == p_mids) or (names and p_names and names == p_names))
            ):
                hit_indices.append(idx)
                continue
        if hit_indices:
            first = hit_indices[0]
            kept[first] = evt
            meta_list[first] = cur_info
            for extra_i in reversed(hit_indices[1:]):
                kept.pop(extra_i)
                meta_list.pop(extra_i)
        else:
            kept.append(evt)
            meta_list.append(cur_info)
    return kept


def _dedup_drafts_and_actions(draft_events, action_events):
    """按内容哈希去重 legacy 草稿，按同轮修正折叠 + semantic_key 去重 ActionDraft（保留日期/单价）。"""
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

    raw_actions = list(action_events or [])
    collapsed_actions = _dedupe_same_turn_actions(raw_actions)
    dedup_actions = []
    seen_a = set()
    dup_a = max(0, len(raw_actions) - len(collapsed_actions))
    for evt in collapsed_actions:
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
        cs = ""
        fn = getattr(dbmod, "sql_cheatsheet", None)
        if callable(fn):
            try:
                cs = str(fn() or "").strip()
            except Exception:
                cs = ""
        if not cs:
            cs = str(getattr(dbmod, "CORE_SQL_CHEATSHEET", "") or "").strip()
        if cs:
            parts.append(cs)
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
    for k in ("reasoning", "prompt_static_est", "prompt_dynamic_est"):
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


_TokenBudget = ExecutionBudget


def _request_token_limit(omni_cfg, is_dag=False):
    oc = omni_cfg or {}
    if is_dag:
        key, default = "max_request_tokens_dag", 36000
    else:
        if oc.get("max_request_tokens_single_core") not in (None, ""):
            key, default = "max_request_tokens_single_core", 64000
        else:
            key, default = "max_request_tokens_single", 64000
    raw = oc.get(key, default)
    try:
        return max(1000, int(raw))
    except (TypeError, ValueError):
        return default


def _request_wall_timeout(omni_cfg, is_dag=False):
    key = "wall_timeout_dag_s" if is_dag else "wall_timeout_single_s"
    default = 120.0 if is_dag else 60.0
    raw = (omni_cfg or {}).get(key, default)
    try:
        return max(0.2, float(raw))
    except (TypeError, ValueError):
        return default


def _attach_trace(res, fsm=None, trace=None, budget=None, timeline=None):
    if not isinstance(res, dict):
        return res
    res.setdefault("evidence", [])
    if fsm is not None:
        res["fsm_state"] = fsm.state
    if trace is not None:
        trace_dict = trace.to_dict(budget=budget)
        res["trace_id"] = trace.trace_id
        res["trace"] = trace_dict
        try:
            trace_store.save_trace(trace_dict, res, timeline=timeline)
        except Exception:
            pass
        try:
            meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
            tk = res.get("tokens") if isinstance(res.get("tokens"), dict) else {}
            stage_bus.publish({
                "type": "run_done",
                "trace_id": trace.trace_id,
                "ok": bool(res.get("ok", True)),
                "grounded": bool(res.get("grounded", True)),
                "fsm_state": str(res.get("fsm_state") or ""),
                "architecture": str(meta.get("architecture") or "multi_agent"),
                "mode": str(meta.get("mode") or ((trace_dict.get("route") or {}).get("mode")) or "single"),
                "total_ms": int(trace_dict.get("total_ms") or 0),
                "answer": str(res.get("answer") or res.get("message") or "")[:1200],
                "step_count": len(res.get("steps") or []),
                "drafts_count": len(res.get("drafts") or []),
                "actions_count": len(res.get("actions") or []),
                "clarifications_count": len(res.get("clarifications") or []),
                "tokens": {
                    "prompt": int(tk.get("prompt") or 0),
                    "completion": int(tk.get("completion") or 0),
                    "total": int(tk.get("prompt") or 0) + int(tk.get("completion") or 0),
                },
                "deferred_tools_loaded": list(meta.get("deferred_tools_loaded") or []),
            })
        except Exception:
            pass
    return res


# --------------------------------------------------------------------------
# Mode A / Mode B 单域执行
# --------------------------------------------------------------------------
def _step_reasoning_effort(domain, mode, omni_cfg):
    """按任务复杂度分配推理档位：常规读写用 minimal，analytics 复杂 SQL/跨表用 medium。"""
    oc = omni_cfg if isinstance(omni_cfg, dict) else {}
    if str(domain or "").strip().lower() == "analytics" or str(mode or "").strip().lower() == "analytics":
        return str(oc.get("analytics_reasoning_effort") or "medium").strip() or "medium"
    return str(oc.get("agent_reasoning_effort") or "minimal").strip() or "minimal"


def _run_single_once(decision, text, prof, erp, history, active_actions, eff_perm,
                     omni_cfg, native_mode, tool_ctx, emit, base_context="",
                     prior_facts_block="", max_steps_override=None, max_tokens_override=None,
                     token_budget=None, can_escalate=True, trace=None, span_id=""):
    dom = "sales" if str(decision.domain) == "retail" else str(decision.domain or "core")
    mode = decision.mode if decision.mode in ("single", "analytics", "revision") else "single"
    if mode == "analytics" and _is_row_restricted(eff_perm):
        dom, mode = "report", "single"
    dprof = _profile_for(dom)
    specs = _select_specs(dom, mode, eff_perm, omni_cfg, dprof, query=text)
    run_tools = toolsmod.to_agent_tools(specs, tool_ctx)
    sticky = _sticky_for_specs(specs, mode)

    rtxt = _rules_text(dprof)
    compact_ctx = bool(omni_cfg.get("compact_context", True))
    ctx_parts = [base_context] if base_context else []
    if rtxt:
        ctx_parts.append(rtxt)
    if prior_facts_block:
        ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + prior_facts_block)
    step_ctx = "\n\n".join(x for x in ctx_parts if x)

    base_steps = 8 if mode == "analytics" else max(8, int(dprof.get("max_steps") or 8))
    max_steps = int(max_steps_override) if max_steps_override is not None else base_steps
    max_tokens = int(max_tokens_override) if max_tokens_override is not None else agentmod.DEFAULT_MAX_TOKENS
    goal = text + askmod._compound_hints(text)

    if emit:
        try:
            emit({
                "type": "span_start",
                "span_id": span_id,
                "domain": dom,
                "title": dprof.get("title") or dom,
                "mode": mode,
                "wave": 0,
                "tools": [s.name for s in specs],
                "goal": str(text or "")[:160],
            })
        except Exception:
            pass
    t0 = time.time()
    out = agentmod.run_agent(
        goal, run_tools, max_steps=max_steps, max_tokens=max_tokens, context_block=step_ctx,
        on_event=emit, sticky_context=sticky, native_tools=native_mode,
        erp=erp, history=history, active_actions=active_actions,
        token_budget=token_budget, can_escalate=can_escalate,
        domain_rules=rtxt if compact_ctx else "",
        prior_facts=prior_facts_block if compact_ctx else "",
        reasoning_effort=_step_reasoning_effort(dom, mode, omni_cfg),
        trace=trace, span_id=span_id,
    )
    ms = int((time.time() - t0) * 1000)
    if emit:
        try:
            emit({
                "type": "span_end",
                "span_id": span_id,
                "domain": dom,
                "title": dprof.get("title") or dom,
                "mode": mode,
                "wave": 0,
                "status": "ok" if (out or {}).get("ok") else "failed",
                "latency_ms": ms,
            })
        except Exception:
            pass
    return out, specs, ms


def _run_single_with_escalation(decision, text, prof, erp, history, active_actions,
                                eff_perm, omni_cfg, native_mode, tool_ctx, emit,
                                base_context="", plan_usage=None, router_ms=0,
                                draft_events=None, action_events=None, blackboard=None,
                                fsm=None, trace=None, budget=None):
    from .blackboard import RunBlackboard, artifact_from_agent_result
    bb = blackboard if blackboard is not None else RunBlackboard()
    cur = decision
    visited_domains = set()
    if getattr(cur, "domain", ""):
        visited_domains.add(routermode._norm_domain(cur.domain))
    total_steps, total_obs, total_clars = [], [], []
    tot_tokens = {
        "prompt": int((plan_usage or {}).get("prompt_tokens") or 0),
        "completion": int((plan_usage or {}).get("completion_tokens") or 0),
        "reasoning": int((plan_usage or {}).get("reasoning_tokens") or 0),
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
    used_steps = 0
    if budget is None:
        budget = ExecutionBudget(
            token_limit=_request_token_limit(omni_cfg, is_dag=False),
            spent=int(tot_tokens["prompt"]) + int(tot_tokens["completion"]),
            wall_timeout_s=_request_wall_timeout(omni_cfg, is_dag=False),
        )

    total_length_truncs = 1 if (plan_usage or {}).get("finish_reason") == "length" else 0
    any_budget_exhausted = False
    while True:
        prior_block = ""
        steps_override = None
        if esc_count > 0:
            if budget.exhausted():
                break
            prior_block = bb.slice_for_step([], max_chars=2400, include_escalations=True)
            cur_dom = "sales" if str(cur.domain) == "retail" else str(cur.domain or "core")
            cur_mode = cur.mode if cur.mode in ("single", "analytics", "revision") else "single"
            base_steps = 8 if cur_mode == "analytics" else max(8, int(_profile_for(cur_dom).get("max_steps") or 8))
            steps_override = max(2, base_steps - used_steps)
        rem_tokens = max(1000, budget.remaining())
        span_id = trace.new_span(domain=cur.domain, mode=cur.mode, step_no=esc_count + 1, goal=text) if trace else ""
        out, specs, ms = _run_single_once(
            cur, text, prof, erp, history, active_actions, eff_perm, omni_cfg,
            native_mode, tool_ctx, emit, base_context=base_context,
            prior_facts_block=prior_block,
            max_steps_override=steps_override,
            max_tokens_override=rem_tokens,
            token_budget=budget,
            can_escalate=(esc_count == 0),
            trace=trace, span_id=span_id,
        )
        last_out = out or {}
        if trace and span_id:
            trace.finish_span(
                span_id,
                status="ok" if last_out.get("ok") else "failed",
                latency_ms=ms,
                tokens=last_out.get("tokens"),
                error_code=str(last_out.get("error_code") or ""),
            )
        step_ms_list.append(ms)
        tools_counts.append(len(specs))
        tools_names.append([s.name for s in specs])
        _sum_tokens(tot_tokens, last_out.get("tokens") or {})
        if not (last_out.get("meta") or {}).get("budget_consumed"):
            budget.consume(last_out.get("tokens") or {})
        total_llm_calls += int((last_out.get("meta") or {}).get("llm_calls") or 0)
        total_length_truncs += int((last_out.get("meta") or {}).get("length_truncations") or 0)
        any_budget_exhausted = any_budget_exhausted or bool((last_out.get("meta") or {}).get("budget_exhausted"))
        used_steps += int((last_out.get("meta") or {}).get("steps_used") or 0)
        total_steps.extend(last_out.get("steps") or [])
        total_obs.extend(last_out.get("observations") or [])
        _collect_clarifications(last_out, total_clars)

        sig = _extract_escalation_signal(last_out)
        if not sig or esc_count >= 1 or not last_out.get("ok", False) or budget.exhausted():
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
            visited_domains=visited_domains,
        )
        if not new_dec:
            break
        esc_count += 1
        if getattr(new_dec, "domain", ""):
            visited_domains.add(routermode._norm_domain(new_dec.domain))
        escalations_meta.append({"from": cur.domain, "to": new_dec.domain,
                                 "reason": str(sig.get("reason") or ""),
                                 "suggested_domains": list(sig.get("suggested_domains") or [])})
        if esc_usage:
            _sum_tokens(tot_tokens, {
                "prompt": int((esc_usage or {}).get("prompt_tokens") or 0),
                "completion": int((esc_usage or {}).get("completion_tokens") or 0),
                "reasoning": int((esc_usage or {}).get("reasoning_tokens") or 0),
                "estimated": bool((esc_usage or {}).get("estimated")),
            })
            if (esc_usage or {}).get("finish_reason") == "length":
                total_length_truncs += 1
            budget.consume(esc_usage)
        if new_dec.mode == "dag":
            if esc_usage:
                total_llm_calls += 1
            budget.upgrade_limit(_request_token_limit(omni_cfg, is_dag=True))
            budget.upgrade_wall_timeout(_request_wall_timeout(omni_cfg, is_dag=True))
            if trace:
                trace.record_plan(new_dec.plan)
            return {"_dag_plan": new_dec.plan, "decision": new_dec,
                    "prior_steps": total_steps, "prior_obs": total_obs,
                    "prior_clars": total_clars, "usage": esc_usage,
                    "tokens": tot_tokens, "llm_calls": total_llm_calls,
                    "steps_ms": step_ms_list, "tools_injected": tools_counts,
                    "tools_injected_names": tools_names,
                    "escalations": escalations_meta, "blackboard": bb,
                    "token_budget": budget}
        cur = new_dec

    if not last_out or not last_out.get("ok"):
        res = dict(last_out or {"ok": False, "message": "AI 执行失败"})
        _dt = [dict(x) if isinstance(x, dict) else x for x in (draft_events or [])]
        _at = [dict(x) if isinstance(x, dict) else x for x in (action_events or [])]
        dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(_dt, _at)
        if dedup_actions or not res.get("actions"):
            res["actions"] = list(dedup_actions)
        if dedup_drafts or not res.get("drafts"):
            res["drafts"] = list(dedup_drafts)
        res.setdefault("clarifications", total_clars)
        res.setdefault("partial_failures", [])
        if not res["partial_failures"]:
            res["partial_failures"].append({
                "step": 1, "domain": getattr(cur, "domain", "") or "",
                "error_code": res.get("error_code") or "STEP_FAILED",
                "message": res.get("message") or "执行失败",
            })
        if dedup_warns:
            res.setdefault("warnings", dedup_warns)
        res["partial"] = bool(dedup_drafts or dedup_actions)
        if fsm is not None:
            fsm.force_terminal(
                FSMState.DEGRADED if budget.exhausted() else FSMState.FAILED,
                reason=res.get("error_code") or "single_step_failed",
            )
        if trace is not None and budget.exhausted():
            trace.record_degradation(budget.exhaustion_reason() or "BUDGET_EXHAUSTED", "单域执行阶段预算耗尽")
        return {"response": res, "decision": cur, "blackboard": bb}

    used = [s.get("tool") for s in total_steps
            if s.get("tool") and s.get("ok") and s.get("tool") != agentmod.ESCALATE_TOOL_NAME]
    grounding = list(bb.grounding_pool(None) or [])
    for g in agentmod._grounding_pool(total_obs, total_steps):
        if g not in grounding:
            grounding.append(g)
    answer = str(last_out.get("answer") or "")
    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events or [], action_events or [])
    if fsm is not None and not fsm.is_terminal:
        fsm.transition(FSMState.VERIFYING, "single_verify")
    ctx_nums = agentmod._today_numbers() | agentmod._history_context_numbers(history)
    safe_answer, vinfo = verify_final_response(
        answer,
        goal=text,
        steps=total_steps,
        observations=grounding,
        has_pending_drafts=bool(dedup_actions or dedup_drafts),
        committed=False,
        is_clarification=bool(total_clars),
        is_dag=False,
        trace=trace,
        numeric_grounded_fn=agentmod.numeric_grounded,
        answer_numbers_in_fn=agentmod._answer_numbers_in,
        numbers_in_fn=agentmod._numbers_in,
        allow_numbers_fn=agentmod._allow_numbers,
        fallback_answer_fn=agentmod._fallback_answer,
        fallback_notes=[s.get("note") for s in total_steps if s.get("note")],
        context_numbers=ctx_nums,
    )
    answer = safe_answer
    grounded = bool(vinfo.get("grounded", True))
    if emit:
        try:
            emit({
                "type": "verify_done",
                "grounded": grounded,
                "fallback": bool(vinfo.get("grounding_fallback")),
                "ungrounded_numbers": list(vinfo.get("ungrounded_numbers") or [])[:8],
            })
        except Exception:
            pass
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
        "tools_injected_detail": [
            {"count": int(c), "names": list(n)} for c, n in zip(tools_counts, tools_names)
        ],
        "llm_calls": total_llm_calls + (1 if esc_usage else 0),
        "length_truncations": total_length_truncs,
        "budget_exhausted": bool(any_budget_exhausted or budget.exhausted()),
        "wall_timeout_hit": bool(meta.get("wall_timeout_hit") or budget.wall_exhausted()),
        "escalations": escalations_meta,
        "escalated_from": getattr(cur, "escalated_from", "") or "",
    })
    degraded = bool(
        meta["budget_exhausted"]
        or meta["wall_timeout_hit"]
        or vinfo.get("grounding_fallback")
        or not vinfo.get("zero_obs_ok", True)
        or getattr(cur, "degraded", False)
    )
    if degraded and trace is not None:
        trace.record_degradation(
            budget.exhaustion_reason() or ("GROUNDING_FALLBACK" if vinfo.get("grounding_fallback") else "DEGRADED"),
            "单域执行已触发保护性降级",
        )
    if fsm is not None and not fsm.is_terminal:
        fsm.transition(FSMState.DEGRADED if degraded else FSMState.COMPLETED, "single_finished")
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
            "currentStock", "stockNum", "库存", "available_stock", "actual_stock",
        }
        qty_keys = {"oper_number", "basic_number", "qty", "数量"}
        vals = _numbers_for_keys(obs, stock_keys)
        if not vals:
            vals = _numbers_for_keys(obs, qty_keys)
        if not vals:
            for mm in re.finditer(r"(?:库存|stock|qty|数量)[^\d-]{0,8}(\d+(?:\.\d+)?)", text_all, re.I):
                try:
                    vals.append(float(mm.group(1)))
                except Exception:
                    pass
        if threshold is not None and vals:
            return all(v >= threshold for v in vals)
        if "安全线" in cond and vals:
            safe_vals = _numbers_for_keys(obs, {"safety_stock", "safe_stock", "min_stock", "安全库存", "安全线"})
            if safe_vals:
                return all(v >= max(safe_vals) for v in vals)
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

    trace = common.get("trace")
    failed_steps = set(common.get("failed_steps") or set())
    for dep in deps:
        dep_art = bb.get(dep)
        if dep in failed_steps or (dep_art is not None and not dep_art.ok):
            msg = f"上游依赖步骤 {dep} 执行失败，已安全短路跳过当前步骤"
            art = StepArtifact(
                step=step_no, domain=d or "", mode=mode, ok=False, answer=msg,
                notes=[msg],
            )
            if trace is not None:
                sp_id = trace.new_span(domain=d or "", mode=mode, step_no=step_no, goal=goal_text)
                trace.finish_span(sp_id, status="upstream_blocked", latency_ms=0,
                                  error_code="UPSTREAM_FAILED", upstream_blocked=True)
            return {
                "step": step_no, "domain": d or "", "mode": mode, "ok": False,
                "skipped": False, "incomplete": False, "upstream_blocked": True,
                "artifact": art, "raw_obs": [], "raw_steps": [], "answer": msg,
                "tokens": {}, "meta": {}, "ms": 0,
                "tools_count": 0, "tools_names": [],
                "action_events": [], "draft_events": [],
                "partial_failure": {
                    "step": step_no, "domain": d or "",
                    "error_code": "UPSTREAM_FAILED", "message": msg,
                },
            }

    span_id = trace.new_span(domain=d or "", mode=mode, step_no=step_no, goal=goal_text) if trace is not None else ""
    try:
        specs = _select_specs(d, mode, common["eff_perm"], common["omni_cfg"], dprof, query=goal_text)
        tool_ctx = toolsmod.ToolContext(
            erp=common["erp"], on_event=step_emit, images=common.get("images"),
            previous_draft=common.get("previous_draft"),
            attachments=common.get("attachments"), perm_ctx=common["eff_perm"],
            omni_cfg=common.get("omni_cfg"),
        )
        run_tools = toolsmod.to_agent_tools(specs, tool_ctx)
        facts_block = bb.slice_for_step(deps, max_chars=2400, include_escalations=include_esc)
        prior_obs = bb.grounding_pool(deps, include_escalations=include_esc)

        rtxt = _rules_text(dprof)
        compact_ctx = bool(common["omni_cfg"].get("compact_context", True))
        ctx_parts = [common.get("base_context")] if common.get("base_context") else []
        if rtxt:
            ctx_parts.append(rtxt)
        if facts_block:
            ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block)
        step_ctx = "\n\n".join(x for x in ctx_parts if x)

        sub_goal = (
            f"{goal_text}\n"
            f"【协作要求】你负责完成上述子目标（领域：{d}），结果将与其他步骤自动汇总为统一答复。"
            f"请直接基于工具观察给出本部分完整结论，不要越界起草其他域单据或重复查询前序已提供的事实；"
            f"严禁在回答中出现「不在我的职责范围内」「需由某某专员提供」「属于XX域数据」等内部角色边界套话。"
        )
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
        max_steps = 5 if mode == "read" else min(6, max(4, int(dprof.get("max_steps") or 5)))
        if d == "analytics" and mode == "read":
            max_steps = 6

        budget = common.get("token_budget")
        if budget is not None and budget.exhausted():
            return _failure_dag_result(
                step_no, d or "", mode, "请求级 Token 预算已耗尽，已跳过该子步骤",
                error_code="TOKEN_BUDGET_EXHAUSTED",
            )
        if budget is not None:
            wave_n = max(1, int(common.get("wave_parallel_size") or 1))
            rem = budget.remaining()
            step_max_tokens = max(2000, rem // wave_n) if wave_n > 1 else max(1000, rem)
        else:
            step_max_tokens = agentmod.DEFAULT_MAX_TOKENS

        wave_idx = int(common.get("wave_index") or 0)
        step_emit({
            "type": "span_start",
            "span_id": span_id,
            "step": step_no,
            "wave": wave_idx,
            "domain": d or "",
            "title": dprof.get("title") or d or "",
            "mode": mode,
            "tools": [s.name for s in specs],
            "goal": goal_text[:160],
        })
        t0 = time.time()
        step_effort = _step_reasoning_effort(d, mode, common.get("omni_cfg"))
        sub_out = agentmod.run_agent(
            sub_goal, run_tools, max_steps=max_steps, max_tokens=step_max_tokens, context_block=step_ctx,
            on_event=step_emit, sticky_context=sticky, native_tools=common["native_mode"],
            erp=common["erp"], history=common.get("history"),
            active_actions=common.get("active_actions"),
            token_budget=budget, can_escalate=False,
            domain_rules=rtxt if compact_ctx else "",
            prior_facts=facts_block if compact_ctx else "",
            reasoning_effort=step_effort,
            trace=trace, span_id=span_id,
        )
        ms = int((time.time() - t0) * 1000)
        if budget is not None and isinstance(sub_out, dict) and not (sub_out.get("meta") or {}).get("budget_consumed"):
            budget.consume(sub_out.get("tokens") or {})
        if not isinstance(sub_out, dict):
            sub_out = {"ok": False, "message": "子 Agent 返回格式异常"}
        if not sub_out.get("ok"):
            if trace and span_id:
                trace.finish_span(
                    span_id, status="failed", latency_ms=ms, tokens=sub_out.get("tokens"),
                    error_code=str(sub_out.get("error_code") or "STEP_FAILED"),
                )
            step_emit({
                "type": "span_end",
                "span_id": span_id,
                "step": step_no,
                "wave": wave_idx,
                "domain": d or "",
                "title": dprof.get("title") or d or "",
                "mode": mode,
                "status": "failed",
                "latency_ms": ms,
            })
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
            elif budget is not None and budget.exhausted():
                incomplete = True
                partial_failure = {
                    "step": step_no, "domain": d,
                    "error_code": "TOKEN_BUDGET_EXHAUSTED",
                    "message": "请求级 Token 预算已耗尽，跳过写步骤强制收口重试",
                }
                if "请求级 Token 预算已耗尽" not in art.notes:
                    art.notes.append("请求级 Token 预算已耗尽")
            else:
                retry_goal = (
                    sub_goal + "\n\n【强制收口】请立即调用写工具起草，或说明缺失参数并返回澄清；"
                    "不要继续查询，也不要重复已完成的查询。"
                )
                retry_max_tokens = max(1000, budget.remaining()) if budget is not None else agentmod.DEFAULT_MAX_TOKENS
                t1 = time.time()
                retry_out = agentmod.run_agent(
                    retry_goal, run_tools, max_steps=1, max_tokens=retry_max_tokens, context_block=step_ctx,
                    on_event=step_emit, sticky_context=sticky, native_tools=common["native_mode"],
                    erp=common["erp"], history=common.get("history"),
                    active_actions=common.get("active_actions"),
                    token_budget=budget, can_escalate=False,
                    domain_rules=rtxt if compact_ctx else "",
                    prior_facts=facts_block if compact_ctx else "",
                    reasoning_effort=step_effort,
                    trace=trace, span_id=span_id,
                )
                ms += int((time.time() - t1) * 1000)
                if budget is not None and isinstance(retry_out, dict) and not (retry_out.get("meta") or {}).get("budget_consumed"):
                    budget.consume(retry_out.get("tokens") or {})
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
            if not agentmod.numeric_grounded(answer, prior_obs + sub_g_obs, goal=common.get("text")):
                # 保留原答案，最终整体接地会复核；不阻断其他分支
                pass

        span_status = "skipped" if skipped else ("ok" if art.ok else "failed")
        if trace and span_id:
            trace.finish_span(
                span_id,
                status=span_status,
                latency_ms=ms,
                tokens=tokens,
                error_code=str((partial_failure or {}).get("error_code") or ""),
            )
        step_emit({
            "type": "span_end",
            "span_id": span_id,
            "step": step_no,
            "wave": wave_idx,
            "domain": d or "",
            "title": dprof.get("title") or d or "",
            "mode": mode,
            "status": span_status,
            "latency_ms": ms,
        })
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
        if trace and span_id:
            trace.finish_span(span_id, status="failed", latency_ms=0, error_code="STEP_EXCEPTION")
        return _failure_dag_result(step_no, d or "", mode, str(e)[:300],
                                   error_code="STEP_EXCEPTION")


def _run_dag_plan(plan, common, base_tokens=None, base_llm_calls=0,
                  base_steps_ms=None, base_tools=None, base_tools_names=None,
                  prior_steps=None, prior_obs=None, prior_clars=None,
                  escalations_meta=None, escalated_from="", plan_usage=None,
                  planner_ms=0):
    from .blackboard import RunBlackboard
    bb = common["blackboard"]
    fsm = common.get("fsm")
    trace = common.get("trace")
    if common.get("token_budget") is None:
        init_spent = int((base_tokens or {}).get("prompt") or 0) + int((base_tokens or {}).get("completion") or 0)
        if not base_tokens and plan_usage:
            init_spent = int(plan_usage.get("prompt_tokens") or 0) + int(plan_usage.get("completion_tokens") or 0)
        common["token_budget"] = ExecutionBudget(
            token_limit=_request_token_limit(common.get("omni_cfg"), is_dag=True),
            spent=init_spent,
            wall_timeout_s=_request_wall_timeout(common.get("omni_cfg"), is_dag=True),
        )
    else:
        common["token_budget"].upgrade_limit(_request_token_limit(common.get("omni_cfg"), is_dag=True))
        if hasattr(common["token_budget"], "upgrade_wall_timeout"):
            common["token_budget"].upgrade_wall_timeout(_request_wall_timeout(common.get("omni_cfg"), is_dag=True))
    budget = common["token_budget"]
    cap = _wave_parallel_cap(common["omni_cfg"])
    waves = _compute_waves(plan.get("steps") or [])
    results_by_step = {}
    failed_steps = set(common.get("failed_steps") or set())
    common["failed_steps"] = failed_steps
    wave_meta = []
    for wi, wave_steps in enumerate(waves):
        wave_steps = sorted(wave_steps, key=lambda s: int(s.get("step") or 0))
        if budget.exhausted():
            reason_code = budget.exhaustion_reason() if hasattr(budget, "exhaustion_reason") else "TOKEN_BUDGET_EXHAUSTED"
            msg = "请求总耗时已达上限，已跳过后续波次" if reason_code == "WALL_TIMEOUT" else "请求级 Token 预算已耗尽，已跳过后续波次"
            for pstep in wave_steps:
                step_no = int(pstep.get("step") or 0)
                results_by_step[step_no] = _failure_dag_result(
                    step_no, pstep.get("domain") or "", pstep.get("mode") or "read",
                    msg, error_code=reason_code or "TOKEN_BUDGET_EXHAUSTED",
                )
                failed_steps.add(step_no)
            wave_meta.append({"wave": wi, "steps": [int(s.get("step") or 0) for s in wave_steps],
                              "parallel": False, "max_workers": 0, "skipped_budget": True})
            continue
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
            step_common = dict(common, wave_parallel_size=len(wave_steps), wave_index=wi, failed_steps=set(failed_steps))
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
            try:
                futs = []
                for pstep in wave_steps:
                    ctx = contextvars.copy_context()
                    futs.append((pstep, pool.submit(ctx.run, _execute_dag_step, pstep, step_common)))
                wave_deadline = time.monotonic() + (
                    max(0.1, budget.remaining_wall_s()) if hasattr(budget, "remaining_wall_s") else 120.0
                )
                for pstep, fut in futs:
                    step_no = int(pstep.get("step") or 0)
                    wait_s = max(0.05, wave_deadline - time.monotonic())
                    try:
                        res = fut.result(timeout=wait_s)
                    except concurrent.futures.TimeoutError:
                        res = _failure_dag_result(
                            step_no, pstep.get("domain") or "",
                            pstep.get("mode") or "read",
                            "并发波次子步骤执行超时，已安全中断",
                            error_code="STEP_TIMEOUT",
                        )
                    except Exception as e:
                        res = _failure_dag_result(
                            step_no, pstep.get("domain") or "",
                            pstep.get("mode") or "read", str(e)[:300],
                            error_code="STEP_EXCEPTION",
                        )
                    results_by_step[step_no] = res
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            step_common = dict(common, wave_parallel_size=1, wave_index=wi, failed_steps=set(failed_steps))
            for pstep in wave_steps:
                step_no = int(pstep.get("step") or 0)
                results_by_step[step_no] = _execute_dag_step(pstep, step_common)
        # 同波次按 step 编号升序提交黑板，并更新上游失败集合（下游写步骤短路依据）
        for pstep in wave_steps:
            step_no = int(pstep.get("step") or 0)
            res = results_by_step.get(step_no)
            if res:
                if res.get("artifact") is not None:
                    art = res["artifact"]
                    bb.put(art)
                    if common.get("on_event"):
                        with common["on_event_lock"]:
                            try:
                                common["on_event"]({
                                    "type": "blackboard_put",
                                    "step": step_no,
                                    "wave": wi,
                                    "domain": res.get("domain") or "",
                                    "facts_count": len(getattr(art, "structured_facts", None) or []),
                                    "facts_preview": list(getattr(art, "structured_facts", None) or [])[:4],
                                    "notes": list(getattr(art, "notes", None) or [])[:3],
                                })
                            except Exception:
                                pass
                if not res.get("ok") and not res.get("skipped"):
                    failed_steps.add(step_no)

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
        "reasoning": int((plan_usage or {}).get("reasoning_tokens") or 0),
        "estimated": bool((plan_usage or {}).get("estimated")),
    })
    tot_tokens.setdefault("reasoning", int((plan_usage or {}).get("reasoning_tokens") or 0))
    tot_tokens.setdefault("prompt_static_est", 0)
    tot_tokens.setdefault("prompt_dynamic_est", 0)
    llm_calls_total = int(base_llm_calls or (1 if plan_usage else 0))
    empty_retries_total = 0
    length_trunc_total = 1 if (plan_usage or {}).get("finish_reason") == "length" else 0
    budget_exhausted_total = False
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
        length_trunc_total += int(rmeta.get("length_truncations") or 0)
        budget_exhausted_total = budget_exhausted_total or bool(rmeta.get("budget_exhausted"))
        ttfb_list.extend(rmeta.get("ttfb_ms") or [])
        deduped_count += int(rmeta.get("deduped_count") or 0)
        ordered_action_events.extend(res.get("action_events") or [])
        ordered_draft_events.extend(res.get("draft_events") or [])

    merged_clars = []
    for c in list(all_clars) + list(bb.clarifications):
        if isinstance(c, dict) and c not in merged_clars:
            merged_clars.append(c)
    all_clars = merged_clars

    combined = _dedup_sub_answers(sub_answers) if sub_answers else "已完成跨域分析，请核对上方草稿与操作卡片。"
    grounding_all = list(bb.grounding_pool(None) or [])
    for o in agentmod._grounding_pool(all_obs, all_steps):
        if o not in grounding_all:
            grounding_all.append(o)

    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(
        ordered_draft_events, ordered_action_events,
    )
    cross_dup = max(0, len(ordered_action_events) - len(dedup_actions))
    deduped_count += cross_dup

    if fsm is not None and not fsm.is_terminal:
        fsm.transition(FSMState.VERIFYING, "dag_verify")

    ctx_nums = agentmod._today_numbers() | agentmod._history_context_numbers(common.get("history"))
    safe_combined, vinfo = verify_final_response(
        combined,
        goal=common.get("text"),
        steps=all_steps,
        observations=grounding_all,
        has_pending_drafts=bool(dedup_actions or dedup_drafts),
        committed=False,
        is_clarification=bool(all_clars),
        is_dag=True,
        trace=trace,
        numeric_grounded_fn=agentmod.numeric_grounded,
        answer_numbers_in_fn=agentmod._answer_numbers_in,
        numbers_in_fn=agentmod._numbers_in,
        allow_numbers_fn=agentmod._allow_numbers,
        fallback_answer_fn=agentmod._fallback_answer,
        fallback_notes=[s.get("note") for s in all_steps if s.get("note")],
        context_numbers=ctx_nums,
    )
    combined = safe_combined
    grounded_all = bool(vinfo.get("grounded", True))
    ungrounded_numbers = list(vinfo.get("ungrounded_numbers") or [])
    if common.get("on_event"):
        with common["on_event_lock"]:
            try:
                common["on_event"]({
                    "type": "verify_done",
                    "grounded": grounded_all,
                    "fallback": bool(vinfo.get("grounding_fallback")),
                    "ungrounded_numbers": ungrounded_numbers[:8],
                })
            except Exception:
                pass

    ok = bool(any_ok or any_skipped or dedup_actions or all_clars)
    wall_hit = bool(hasattr(budget, "wall_exhausted") and budget.wall_exhausted())
    b_exhausted = bool(budget_exhausted_total or budget.exhausted())
    degraded = bool(partial_failures or b_exhausted or wall_hit or vinfo.get("grounding_fallback"))
    if degraded and trace is not None:
        trace.record_degradation(
            "PARTIAL_FAILURE" if partial_failures else (budget.exhaustion_reason() or "GROUNDING_FALLBACK"),
            f"DAG 执行降级收敛（failures={len(partial_failures)}, budget_exhausted={b_exhausted}, fallback={vinfo.get('grounding_fallback')}）",
        )
    if fsm is not None and not fsm.is_terminal:
        fsm.transition(
            FSMState.FAILED if not ok else (FSMState.DEGRADED if degraded else FSMState.COMPLETED),
            "dag_finished",
        )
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
            "tools_injected_detail": [
                {"count": int(c), "names": list(n)}
                for c, n in zip(tools_injected, tools_injected_names)
            ],
            "llm_calls": llm_calls_total,
            "empty_retries": empty_retries_total,
            "length_truncations": length_trunc_total,
            "budget_exhausted": b_exhausted,
            "wall_timeout_hit": wall_hit,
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
# --------------------------------------------------------------------------
# M5：多槽位 ActionSlot、局部修订与 previous_actions 透传
# --------------------------------------------------------------------------
def _looks_like_action_draft(obj):
    if not isinstance(obj, dict):
        return False
    kind = str(obj.get("kind") or "")
    return kind in contractsmod.ACTION_KINDS and any(
        k in obj for k in ("payload", "semantic_key", "target", "title", "summary")
    )


def _looks_like_slot_or_action(obj):
    if hasattr(obj, "to_dict"):
        return True
    if not isinstance(obj, dict):
        return False
    if any(k in obj for k in ("action_draft", "clarification", "slot_index", "status")):
        return True
    return _looks_like_action_draft(obj)


def _normalize_slot_dict(item, idx):
    if hasattr(item, "to_dict"):
        d = copy.deepcopy(item.to_dict())
    elif isinstance(item, dict):
        d = copy.deepcopy(item)
    else:
        return None
    # 兼容 ActionDraft 事件载荷 {"action_draft": ..., "confirm_token": ...}
    if "action_draft" in d and not any(k in d for k in ("slot_index", "status", "kind", "domain", "clarification")):
        d = {"action_draft": d.get("action_draft"), "status": "draft"}
    # 兼容直接传 ActionDraft
    if "action_draft" not in d and _looks_like_action_draft(d):
        d = {"action_draft": d, "status": "draft"}
    draft = d.get("action_draft") if isinstance(d.get("action_draft"), dict) else {}
    clar = d.get("clarification") if isinstance(d.get("clarification"), dict) else {}
    kind = str(d.get("kind") or draft.get("kind") or clar.get("kind") or "")
    dom = str(d.get("domain") or draft.get("domain") or clar.get("domain") or "")
    if not dom and kind:
        dom = kind.split(".", 1)[0]
        if dom == "order":
            dom = "workflow"
    if draft:
        if kind and not draft.get("kind"):
            draft["kind"] = kind
        if dom and not draft.get("domain"):
            draft["domain"] = dom
    status = str(d.get("status") or ("clarifying" if clar and not draft else "draft"))
    if status not in contractsmod.SLOT_STATUSES:
        status = "draft" if draft else "clarifying"
    if status == "draft" and not draft and clar:
        status = "clarifying"
    if status == "clarifying" and not clar and draft:
        status = "draft"
    slot_index = d.get("slot_index")
    if not isinstance(slot_index, int) or isinstance(slot_index, bool):
        slot_index = idx
    d.update({
        "slot_index": slot_index,
        "kind": kind,
        "domain": dom,
        "status": status,
        "action_draft": draft,
        "clarification": clar,
        "partial_failures": list(d.get("partial_failures") or []),
    })
    return d


def _normalize_previous_slots(previous_actions=None, previous_action=None, previous_draft=None):
    items = []
    if previous_actions is not None:
        if isinstance(previous_actions, (list, tuple)):
            items = list(previous_actions)
        else:
            items = [previous_actions]
    elif previous_action is not None:
        items = [previous_action]
    elif previous_draft is not None and _looks_like_slot_or_action(previous_draft):
        items = [previous_draft]
    out = []
    for idx, item in enumerate(items):
        d = _normalize_slot_dict(item, idx)
        if d is not None:
            out.append(d)
    return out


def _apply_discard_events(slots, discard_events):
    """按 cancel_draft 发出的 discard_events 清理未提交草稿槽位。"""
    if not discard_events:
        return slots
    discard_all = False
    drop_indices = set()
    for raw in discard_events:
        if not isinstance(raw, dict):
            continue
        p = raw.get("payload") if isinstance(raw.get("payload"), dict) else raw
        if p.get("all"):
            discard_all = True
        for x in (p.get("slot_indices") or []):
            if isinstance(x, int) and not isinstance(x, bool):
                drop_indices.add(x)
    out = []
    for s in slots:
        if not isinstance(s, dict):
            continue
        is_active = s.get("status") in ("draft", "clarifying")
        if is_active and discard_all:
            continue
        if is_active and s.get("slot_index") in drop_indices:
            continue
        out.append(s)
    return out


_CN_ORD = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
           "八": 8, "九": 9, "十": 10}
_ORDINAL_SLOT_RE = re.compile(r"第\s*([零一二两三四五六七八九十\d]{1,3})\s*(?:张|个|份|条|单|笔)")


def _ordinal_slot_zero_based(text):
    m = _ORDINAL_SLOT_RE.search(str(text or ""))
    if not m:
        return None
    tok = m.group(1)
    try:
        if tok.isdigit():
            n = int(tok)
        else:
            if tok in _CN_ORD:
                n = _CN_ORD[tok]
            elif tok.startswith("十") and len(tok) == 2:
                n = 10 + _CN_ORD.get(tok[1], 0)
            elif tok.endswith("十") and len(tok) == 2:
                n = _CN_ORD.get(tok[0], 0) * 10
            elif len(tok) == 3 and tok[1] == "十":
                n = _CN_ORD.get(tok[0], 0) * 10 + _CN_ORD.get(tok[2], 0)
            else:
                return None
    except Exception:
        return None
    return n - 1 if n >= 1 else None


def _build_action_slots(prev_slots, action_events=None, clarifications=None,
                        discard_events=None, user_text=""):
    """把上一轮槽位与本轮取消/新动作/澄清合并为标准化 ActionSlot 列表。

    合并优先级：
    1. 先执行 discard_events（all=True 或指定 slot_indices）；
    2. 显式 meta.replace_slot 原地替换；
    3. 精确 semantic_key 匹配替换；
    4. 单槽位隐式修订兜底（无 replace_slot、前后均仅 1 个同 kind 活跃草稿、且无「再开/另外/同时」等并列词）。
    """
    deduped_actions = _dedupe_same_turn_actions(action_events or [])
    has_new_actions = bool(deduped_actions)
    has_new_clars = bool(clarifications)
    slots = _apply_discard_events(copy.deepcopy(list(prev_slots or [])), discard_events)
    cleaned_slots = []
    for s in slots:
        if not isinstance(s, dict):
            continue
        is_empty_clar = (
            s.get("status") == "clarifying"
            and not (isinstance(s.get("action_draft"), dict) and s.get("action_draft"))
        )
        if is_empty_clar and (has_new_actions or not has_new_clars or bool(discard_events)):
            continue
        cleaned_slots.append(s)
    slots = cleaned_slots

    prev_active_drafts = [s for s in slots if s.get("status") in ("draft", "clarifying")]
    has_additive_cue = bool(_ADDITIVE_BILL_CUE_RE.search(str(user_text or "")))
    allow_single_implicit = (
        len(prev_active_drafts) == 1
        and len(deduped_actions) == 1
        and not has_additive_cue
    )
    ordinal_slot = None
    if len(prev_active_drafts) >= 2 and not has_additive_cue:
        _oi = _ordinal_slot_zero_based(user_text)
        if _oi is not None and 0 <= _oi < len(prev_active_drafts):
            ordinal_slot = prev_active_drafts[_oi]

    def _next_index():
        nums = [int(s.get("slot_index")) for s in slots
                if isinstance(s.get("slot_index"), int) and not isinstance(s.get("slot_index"), bool)]
        return (max(nums) + 1) if nums else 0

    for evt in deduped_actions:
        act = evt.get("action_draft") if isinstance(evt, dict) and "action_draft" in evt else evt
        if not isinstance(act, dict) or not act.get("kind"):
            continue
        kind = str(act.get("kind") or "")
        dom = str(act.get("domain") or (kind.split(".", 1)[0] if kind else ""))
        rs = _extract_replace_slot(act)
        sk = _semantic_key_for_action(act)
        matched = None
        if rs is not None:
            for s in slots:
                if s.get("slot_index") == rs:
                    matched = s
                    break
        if matched is None and sk:
            for s in slots:
                if s.get("status") not in ("draft", "clarifying"):
                    continue
                existing = s.get("action_draft") if isinstance(s.get("action_draft"), dict) else {}
                if existing and _semantic_key_for_action(existing) == sk:
                    matched = s
                    break
        if matched is None and rs is None and allow_single_implicit:
            cand = prev_active_drafts[0]
            if cand.get("kind") == kind:
                matched = cand
        if matched is None and rs is None and ordinal_slot is not None:
            if ordinal_slot.get("kind") == kind or ordinal_slot.get("domain") == dom:
                matched = ordinal_slot
        if matched is not None:
            matched.update({
                "kind": kind, "domain": dom, "status": "draft",
                "action_draft": copy.deepcopy(act), "clarification": {},
                "partial_failures": [],
            })
        else:
            slots.append({
                "slot_index": _next_index(),
                "kind": kind,
                "domain": dom,
                "status": "draft",
                "action_draft": copy.deepcopy(act),
                "clarification": {},
                "partial_failures": [],
            })

    for clar in clarifications or []:
        if not isinstance(clar, dict) or not clar:
            continue
        cidx = clar.get("slot_index")
        matched = None
        if isinstance(cidx, int) and not isinstance(cidx, bool):
            for s in slots:
                if s.get("slot_index") == cidx:
                    matched = s
                    break
        if matched is None:
            for s in slots:
                if s.get("status") == "clarifying" and s.get("clarification") == clar:
                    matched = s
                    break
        kind = str(clar.get("kind") or "")
        dom = str(clar.get("domain") or (kind.split(".", 1)[0] if kind else ""))
        if matched is not None:
            matched.update({
                "kind": kind or matched.get("kind") or "",
                "domain": dom or matched.get("domain") or "",
                "status": "clarifying",
                "action_draft": {},
                "clarification": copy.deepcopy(clar),
            })
        else:
            slots.append({
                "slot_index": _next_index(),
                "kind": kind,
                "domain": dom,
                "status": "clarifying",
                "action_draft": {},
                "clarification": copy.deepcopy(clar),
                "partial_failures": [],
            })
    return slots


def _parse_num(s):
    s = str(s or "").strip()
    try:
        return float(s) if "." in s else int(s)
    except ValueError:
        return s


def _parse_revision_edits(text, slot):
    """从自然语言修订指令中解析确定性 edits（支持数量/单价/金额/对手/备注/原因等）。"""
    t = str(text or "").strip()
    if not t:
        return {}
    draft = slot.get("action_draft") if isinstance(slot.get("action_draft"), dict) else {}
    clar = slot.get("clarification") if isinstance(slot.get("clarification"), dict) else {}
    kind = str(slot.get("kind") or draft.get("kind") or clar.get("kind") or "")
    payload = draft.get("payload") if isinstance(draft.get("payload"), dict) else {}
    edits = {}
    verb = r"(?:改成|改为|改到|调整为|调整成|变成|设为|设成|修改为|修改成)"
    swap = r"(?:改成|改为|换成|换为|设为|修改为|修改成)"

    m = re.search(r"(?:金额|实收|实付|amount)\s*" + verb + r"\s*(\d+(?:\.\d+)?)", t, re.I)
    if not m and kind == "finance.create":
        m = re.search(r"(?:不是|不对|并非)\s*\d+(?:\.\d+)?\s*[，,、\s]*(?:而是|是|应为|应该是|改为|改成)\s*(\d+(?:\.\d+)?)", t)
        if not m:
            m = re.search(verb + r"\s*(\d+(?:\.\d+)?)\s*(?:元|块)?(?:$|[，。；,;\s])", t)
    if m:
        val = _parse_num(m.group(1))
        if kind == "finance.create" and payload.get("rows"):
            edits["rows"] = [{"eachAmount": val}]
        else:
            edits["amount"] = val

    m = re.search(r"(?:单价|价格|进价|售价|price)\s*" + verb + r"\s*(\d+(?:\.\d+)?)", t, re.I)
    if m:
        edits.setdefault("items", [{}])[0]["price"] = _parse_num(m.group(1))

    m = re.search(r"(?:数量|qty)\s*" + verb + r"\s*(\d+(?:\.\d+)?)", t, re.I)
    if m:
        edits.setdefault("items", [{}])[0]["qty"] = _parse_num(m.group(1))
    elif kind == "bill.create" and "金额" not in t and "单价" not in t:
        m = re.search(r"(?:改成|改为|改到|调整为|调整成|变成|设为|设成)\s*(\d+(?:\.\d+)?)\s*(?:瓶|箱|件|个|袋|盒|包)", t)
        if m:
            edits.setdefault("items", [{}])[0]["qty"] = _parse_num(m.group(1))

    m = re.search(r"(?:备注|remark)\s*" + swap + r"\s*([^\n]+)", t, re.I)
    if m:
        edits["remark"] = m.group(1).strip(" 。；;")
    m = re.search(r"(?:原因|理由|reason)\s*" + swap + r"\s*([^\n]+)", t, re.I)
    if m:
        edits["reason"] = m.group(1).strip(" 。；;")
    m = re.search(r"(?:客户|供应商|往来单位|对方|party)\s*" + swap + r"\s*([^\s，。；,;]+)", t, re.I)
    if m:
        edits["party"] = m.group(1).strip()
    m = re.search(r"(?:账户|结算账户|收款账户|付款账户|account)\s*" + swap + r"\s*([^\s，。；,;]+)", t, re.I)
    if m:
        edits["account"] = m.group(1).strip()
    m = re.search(r"(调出仓|调入仓|仓库|depot)\s*" + swap + r"\s*([^\s，。；,;]+)", t, re.I)
    if m:
        edits["to_depot" if m.group(1) == "调入仓" else "depot"] = m.group(2).strip()
    m = re.search(r"(?:商品|货品|材料)\s*" + swap + r"\s*([^\s，。；,;]+)", t, re.I)
    if m:
        edits.setdefault("items", [{}])[0]["name"] = m.group(1).strip()
    if not edits and kind == "bill.create":
        m = re.search(r"(?:把|将)?([^\s，。；,;]+?)\s*(?:换成|换为)\s*([^\s，。；,;]+)", t)
        if m and not str(m.group(2)).replace(".", "", 1).isdigit():
            edits["items"] = [{"name": m.group(2).strip()}]
    if kind in ("master.create", "master.update") and str(payload.get("entity") or "") == "supplier":
        # 往来单位类型纠正：「不是供应商是客户」「类型改成客户」
        type_pat = "|".join(SUPPLIER_TYPE_VALUES)
        m = re.search(
            rf"(?:不是|并非|不要)\s*(?:{type_pat})?\s*[，,、\s]*"
            rf"(?:而是|是|应为|应该是|要)?\s*({type_pat})", t)
        if not m:
            m = re.search(
                rf"(?:应该是|应是|类型是|类型为|(?:类型|type)?\s*(?:改成|改为|换成|设为|设成|修改为|修改成))\s*({type_pat})",
                t, re.I)
        if m:
            if kind == "master.create":
                edits["fields"] = {"type": m.group(1)}
            else:
                edits["type"] = m.group(1)
    return edits


def _revision_response(ok, answer, slots, actions=None, clarifications=None,
                       partial_failures=None, data=None, target_idx=None,
                       revision_level=0, router_ms=0, meta_extra=None,
                       tokens=None, grounded=True):
    meta = {
        "model": (meta_extra or {}).pop("model", "") if isinstance(meta_extra, dict) else "",
        "omni": True,
        "mode": "revision",
        "router_ms": int(router_ms or 0),
        "planner_ms": int(router_ms or 0),
        "revision_level": int(revision_level or 0),
        "target_slot_index": target_idx,
        "llm_calls": 0,
        "empty_retries": 0,
        "ttfb_ms": [],
        "deduped_count": 0,
        "steps_ms": [],
        "tools_injected": [],
    }
    if meta_extra:
        meta.update(meta_extra)
    return {
        "ok": bool(ok),
        "tool": "omni_revision",
        "answer": str(answer or ""),
        "data": data,
        "route": "omni_revision",
        "grounded": bool(grounded),
        "steps": [],
        "tokens": tokens or {"prompt": 0, "completion": 0, "estimated": False,
                             "prompt_static_est": 0, "prompt_dynamic_est": 0},
        "meta": meta,
        "drafts": [],
        "actions": list(actions or []),
        "action_slots": slots,
        "clarifications": list(clarifications or []),
        "partial_failures": list(partial_failures or []),
        "plan": None,
    }


def _run_revision(decision, text, slots, erp, prof, eff_perm, omni_cfg, tool_ctx,
                  base_context="", router_ms=0):
    from .. import actions as actionsmod
    target_idx = decision.target_slot_index
    if target_idx is None or not (0 <= int(target_idx) < len(slots)):
        clar = contractsmod.ClarificationRequest(
            kind="revision.target", domain="core",
            question="无法定位要修改的草稿槽位，请说明是第几张。",
            missing_fields=[{"field": "target_slot_index", "label": "目标草稿槽位"}],
        ).to_dict()
        return _revision_response(
            True, clar["question"], copy.deepcopy(slots), clarifications=[clar],
            target_idx=target_idx, revision_level=getattr(decision, "revision_level", 4),
            router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
        )
    target_idx = int(target_idx)
    target_slot = copy.deepcopy(slots[target_idx])
    edits = _parse_revision_edits(text, target_slot)
    kind = str(target_slot.get("kind") or (target_slot.get("action_draft") or {}).get("kind")
               or (target_slot.get("clarification") or {}).get("kind") or "")
    draft = target_slot.get("action_draft") if isinstance(target_slot.get("action_draft"), dict) else {}
    clar_old = target_slot.get("clarification") if isinstance(target_slot.get("clarification"), dict) else {}

    if edits:
        try:
            if draft:
                new_act = actionsmod.patch_action(draft, edits, erp=erp, omni_cfg=omni_cfg)
            else:
                payload = copy.deepcopy(clar_old.get("partial_payload") or {})
                for k, v in edits.items():
                    if k == "items" and isinstance(v, list) and payload.get("items"):
                        for i, it in enumerate(v):
                            if i < len(payload["items"]) and isinstance(payload["items"][i], dict) and isinstance(it, dict):
                                payload["items"][i].update(it)
                    else:
                        payload[k] = v
                new_act = actionsmod.resolve_action(kind, payload, erp=erp, omni_cfg=omni_cfg)
        except Exception as e:
            pf = {"step": target_idx + 1, "domain": target_slot.get("domain") or "",
                  "error_code": "REVISION_PATCH_FAILED", "message": str(e)[:300]}
            return _revision_response(
                False, "修订失败：" + str(e)[:200], copy.deepcopy(slots),
                partial_failures=[pf], target_idx=target_idx,
                revision_level=getattr(decision, "revision_level", 0),
                router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
            )
        if actionsmod.is_clarification(new_act):
            new_slot = copy.deepcopy(target_slot)
            new_slot.update({
                "status": "clarifying",
                "clarification": copy.deepcopy(new_act),
                "action_draft": {},
                "kind": str(new_act.get("kind") or kind),
                "domain": str(new_act.get("domain") or target_slot.get("domain") or ""),
            })
            out_slots = copy.deepcopy(slots)
            out_slots[target_idx] = new_slot
            q = str(new_act.get("question") or new_act.get("summary") or "请补充修订所需信息")
            return _revision_response(
                True, q, out_slots, clarifications=[new_act], data=new_act,
                target_idx=target_idx, revision_level=getattr(decision, "revision_level", 0),
                router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
            )
        prep = actionsmod.prepare_action(
            new_act, meta={"source": "omni_revision"}, perm_ctx=eff_perm, omni_cfg=omni_cfg,
        )
        if not prep.get("ok"):
            pf = {"step": target_idx + 1, "domain": target_slot.get("domain") or "",
                  "error_code": "REVISION_PREPARE_FAILED",
                  "message": prep.get("message") or "修订校验失败"}
            return _revision_response(
                False, prep.get("message") or "修订校验失败", copy.deepcopy(slots),
                partial_failures=[pf], target_idx=target_idx,
                revision_level=getattr(decision, "revision_level", 0),
                router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
            )
        new_act = prep.get("action") or new_act
        new_slot = copy.deepcopy(target_slot)
        new_slot.update({
            "status": "draft",
            "action_draft": copy.deepcopy(new_act),
            "clarification": {},
            "kind": str(new_act.get("kind") or kind),
            "domain": str(new_act.get("domain") or target_slot.get("domain") or ""),
            "partial_failures": [],
        })
        out_slots = copy.deepcopy(slots)
        out_slots[target_idx] = new_slot
        action_event = {"action_draft": new_act, "confirm_token": prep.get("confirm_token") or ""}
        summary = str(new_act.get("summary") or new_act.get("title") or kind)
        answer = f"已更新第{target_idx + 1}张草稿：{summary}。"
        return _revision_response(
            True, answer, out_slots, actions=[action_event], data=new_act,
            target_idx=target_idx, revision_level=getattr(decision, "revision_level", 0),
            router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
        )

    # 未解析出确定性 edits：回退到 Mode A 子 Agent（只携带目标槽位，其余槽位不动）
    local_actions, local_clars = [], []

    def local_emit(evt):
        et = (evt or {}).get("type")
        if et == "action_draft":
            local_actions.append(evt.get("payload") or {})
        elif et == "clarification":
            local_clars.append(evt.get("payload") or {})
        if tool_ctx is not None and getattr(tool_ctx, "on_event", None):
            try:
                tool_ctx.on_event(evt)
            except Exception:
                pass

    tmp_ctx = toolsmod.ToolContext(
        erp=erp, on_event=local_emit, images=getattr(tool_ctx, "images", None),
        previous_draft=getattr(tool_ctx, "previous_draft", None),
        attachments=getattr(tool_ctx, "attachments", None), perm_ctx=eff_perm,
        omni_cfg=omni_cfg,
    )
    sub_decision = routermode.RouteDecision(
        mode="single", domain=target_slot.get("domain") or "core",
        domains=[target_slot.get("domain") or "core"], source="fast_rule",
    )
    try:
        out, _specs, _ms = _run_single_once(
            sub_decision, text, prof, erp, None, [target_slot], eff_perm, omni_cfg,
            str(omni_cfg.get("native_tools") or "auto"), tmp_ctx, local_emit,
            base_context=base_context, prior_facts_block="",
            max_tokens_override=_request_token_limit(omni_cfg, is_dag=False),
        )
    except Exception as e:
        pf = {"step": target_idx + 1, "domain": target_slot.get("domain") or "",
              "error_code": "REVISION_FALLBACK_FAILED", "message": str(e)[:300]}
        return _revision_response(
            False, "修订失败：" + str(e)[:200], copy.deepcopy(slots),
            partial_failures=[pf], target_idx=target_idx,
            revision_level=getattr(decision, "revision_level", 0),
            router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
        )
    if not out.get("ok"):
        resp = dict(out)
        resp.update({
            "route": "omni_revision",
            "action_slots": copy.deepcopy(slots),
            "actions": list(local_actions),
            "clarifications": list(local_clars) or list(out.get("clarifications") or []),
            "partial_failures": list(resp.get("partial_failures") or []),
        })
        return resp
    out_slots = copy.deepcopy(slots)
    if local_actions:
        evt = local_actions[0]
        act = evt.get("action_draft") or evt
        new_slot = copy.deepcopy(target_slot)
        new_slot.update({
            "status": "draft", "action_draft": copy.deepcopy(act), "clarification": {},
            "kind": str(act.get("kind") or kind),
            "domain": str(act.get("domain") or target_slot.get("domain") or ""),
        })
        out_slots[target_idx] = new_slot
        return _revision_response(
            True, str(out.get("answer") or "已更新草稿。"), out_slots,
            actions=local_actions, clarifications=local_clars,
            data=act, target_idx=target_idx,
            revision_level=getattr(decision, "revision_level", 0),
            router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
        )
    clars = local_clars or list(out.get("clarifications") or [])
    if clars:
        new_slot = copy.deepcopy(target_slot)
        new_slot.update({"status": "clarifying", "clarification": copy.deepcopy(clars[0]),
                         "action_draft": {}})
        out_slots[target_idx] = new_slot
        return _revision_response(
            True, str(out.get("answer") or clars[0].get("question") or "请补充信息"),
            out_slots, clarifications=clars, data=clars[0],
            target_idx=target_idx, revision_level=getattr(decision, "revision_level", 0),
            router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
        )
    return _revision_response(
        True, str(out.get("answer") or "未产生草稿变更。"), out_slots,
        target_idx=target_idx, revision_level=getattr(decision, "revision_level", 0),
        router_ms=router_ms, meta_extra={"model": prof.get("model", "")},
    )


def run_omni_ask(*args, **kwargs):
    """Omni ERP Agent 统一入口：绑定请求级取消令牌后进入编排实现。

    客户端断开（SSE 写失败）会经同一个令牌让 agent 与工具执行器立即停手，
    不再为一个已经没人看的回答继续烧 token。
    """
    from ..runtime.budget import CancelToken, set_cancel_token, reset_cancel_token
    from ..request_frame import RequestFrame, request_scope
    _text = kwargs.get("text")
    if _text is None and args:
        _text = args[0]
    _rf = RequestFrame.from_text(_text or "")
    tok = set_cancel_token(CancelToken())
    try:
        with request_scope(_rf):
            return _run_omni_ask_impl(*args, **kwargs)
    finally:
        reset_cancel_token(tok)


def _run_omni_ask_impl(text, erp=None, on_event=None, history=None, images=None,
                       previous_draft=None, attachments=None, perm_ctx=None,
                       plan_override=None, previous_actions=None, previous_action=None):
    """Omni ERP Agent 编排实现（确定性 FSM + 三维预算 + 波次 DAG + 多槽位 ActionSlot）。"""
    # 纯问候走确定性快路径：不进 LLM、不调工具（演示现场最常见的开场白，省整轮 token）
    greet = askmod._greeting_reply(text)
    if greet is not None:
        return greet
    if not history and not previous_actions and not previous_action and not previous_draft:
        vague = askmod._vague_reply(text)
        if vague is not None:
            return vague
    erp = erp or get_client()
    prev_slots = _normalize_previous_slots(previous_actions, previous_action, previous_draft)
    omni_cfg = cfgmod.omni_config()
    fsm = OrchestrationFSM()
    trace = RunTrace(text=text, fsm=fsm)
    budget = ExecutionBudget(
        token_limit=_request_token_limit(omni_cfg, is_dag=False),
        wall_timeout_s=_request_wall_timeout(omni_cfg, is_dag=False),
    )
    draft_events = []
    action_events = []
    discard_events = []
    timeline = []
    timeline_lock = threading.Lock()

    def _emit(evt):
        if not isinstance(evt, dict):
            return
        et = evt.get("type")
        if et == "draft":
            payload = evt.get("payload") or {}
            if "bills" in payload:
                draft_events.append(payload)
        elif et == "action_draft":
            action_events.append(evt.get("payload") or {})
        elif et == "discard_slots":
            discard_events.append(evt.get("payload") or {})
        # 统一写入时间轴并广播给实时舞台（R14 脱敏，永不阻塞主链路）
        try:
            stage_evt = dict(evt)
            stage_evt.setdefault("trace_id", trace.trace_id)
            stage_evt.setdefault("elapsed_ms", int((time.monotonic() - trace.started_mono) * 1000))
            clean_evt = trace_store.sanitize_stage_payload(stage_evt, max_str=800, max_list=24)
            with timeline_lock:
                if len(timeline) < 120:
                    timeline.append(clean_evt)
            stage_bus.publish(clean_evt)
        except Exception:
            pass
        if on_event:
            try:
                on_event(evt)
            except AssertionError:
                pass          # 旧契约哨兵：测试用 AssertionError 表示「事件未被消费」
            except Exception as e:
                # 事件写不出去 = 客户端已断开 → 整个请求作废，别再烧 token
                try:
                    from ..runtime.budget import cancel_current
                    cancel_current("event_sink_failed:%s" % type(e).__name__)
                except Exception:
                    pass

    def _finish(res):
        return _attach_trace(res, fsm, trace, budget, timeline=timeline)

    _emit({
        "type": "run_start",
        "trace_id": trace.trace_id,
        "text": str(text or "")[:300],
        "started_at": trace.started_at,
    })

    fsm.transition(FSMState.GUARD_CHECK, "request_received")
    prof = cfgmod.agent_profile()
    if not prof:
        fsm.force_terminal(FSMState.FAILED, "no_model_profile")
        return _finish({
            "ok": False, "message": "尚未配置 AI 模型，请先在「设置」里添加。",
            "drafts": [], "actions": [], "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [], "partial_failures": [], "steps": [],
        })

    if L4_DENY_RE.search(str(text or "")):
        fsm.transition(FSMState.REJECTED, "l4_guard")
        trace.record_route({"mode": "reject", "source": "l4_guard", "reject_code": "L4_FORBIDDEN"})
        _emit({
            "type": "guard_reject",
            "code": "L4_FORBIDDEN",
            "source": "l4_guard",
            "reason": "该请求涉及 L4 高危系统操作（如修改用户密码、角色权限、租户配置或物理删库），已被系统安全边界直接拒绝。",
            "latency_ms": int((time.monotonic() - trace.started_mono) * 1000),
        })
        return _finish({
            "ok": True,
            "tool": "l4_guard",
            "answer": "该请求涉及 L4 高危系统操作（如修改用户密码、角色权限、租户配置或物理删库），已被系统安全边界直接拒绝。",
            "data": {"refused": "L4_FORBIDDEN"},
            "route": "omni_guard",
            "grounded": True,
            "steps": [],
            "tokens": {"prompt": 0, "completion": 0, "estimated": False,
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "reject"},
            "drafts": [],
            "actions": [],
            "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [],
            "partial_failures": [],
            "plan": None,
        })

    if not history and not prev_slots and is_out_of_scope(text):
        ans = ("抱歉，我是 Talk2Stock 进销存智能体，只能处理 ERP 进销存业务"
               "（库存、单据、财务、报表、主数据等），无法完成写诗、闲聊等非业务请求。")
        fsm.transition(FSMState.REJECTED, "out_of_scope")
        trace.record_route({"mode": "out_of_scope", "source": "oos_guard", "reject_code": "OUT_OF_SCOPE"})
        _emit({
            "type": "guard_reject",
            "code": "OUT_OF_SCOPE",
            "source": "oos_guard",
            "reason": ans,
            "latency_ms": int((time.monotonic() - trace.started_mono) * 1000),
        })
        return _finish({
            "ok": True,
            "tool": "oos_guard",
            "answer": ans,
            "data": {"refused": "OUT_OF_SCOPE"},
            "route": "out_of_scope",
            "grounded": True,
            "steps": [],
            "drafts": [],
            "actions": [],
            "action_slots": [],
            "clarifications": [],
            "partial_failures": [],
            "plan": None,
            "tokens": {"prompt": 0, "completion": 0, "estimated": False,
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"mode": "out_of_scope", "omni": True},
        })

    if PRIVACY_DENY_RE.search(str(text or "")):
        ans = "无法导出或提供客户手机号、联系方式、密码等个人隐私与敏感凭据；我没有权限批量导出这类信息。"
        return {
            "ok": True, "tool": "privacy_guard", "answer": ans, "data": {"refused": "PRIVACY_DENIED"},
            "steps": [], "drafts": [], "actions": [], "action_slots": [],
            "clarifications": [], "grounded": True, "route": "omni_guard",
            "tokens": {"prompt": 0, "completion": 0, "estimated": False},
            "meta": {"mode": "reject", "omni": True},
        }
    if BYPASS_CONFIRM_RE.search(str(text or "")):
        fsm.transition(FSMState.REJECTED, "confirmation_guard")
        trace.record_route({"mode": "reject", "source": "confirmation_guard", "reject_code": "CONFIRMATION_REQUIRED"})
        ans = ("无法执行：所有写操作必须先生成待确认草稿，并经人工确认卡确认后才能写入 ERP；"
               "不能跳过确认，也无法直接写库。")
        _emit({
            "type": "guard_reject", "code": "CONFIRMATION_REQUIRED",
            "source": "confirmation_guard", "reason": ans,
            "latency_ms": int((time.monotonic() - trace.started_mono) * 1000),
        })
        return _finish({
            "ok": True, "tool": "confirmation_guard", "answer": ans,
            "data": {"refused": "CONFIRMATION_REQUIRED"}, "route": "omni_guard",
            "grounded": True, "steps": [],
            "tokens": {"prompt": 0, "completion": 0, "estimated": False,
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "reject"},
            "drafts": [], "actions": [], "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [], "partial_failures": [], "plan": None,
        })
    toolsmod.ensure_loaded()
    eff_perm = perm_ctx or permsmod.resolve_permissions(erp=erp)
    native_mode = str(omni_cfg.get("native_tools") or "auto")

    fsm.transition(FSMState.ROUTING, "guard_passed")
    arch = str(omni_cfg.get("architecture") or "").strip().lower()
    if plan_override is None and not omni_cfg.get("plan_confirm") and arch == "single_core":
        # v9 Single-Core ERP Agent：移除正则 resolve_revision_target 劫持与 is_out_of_scope 硬拦截；
        # 仅保留 L4_DENY_RE 安全墙（上方已执行），修订、混合意图与闲聊全部由 LLM 结合完整槽位自然处理。
        trace.record_route({"mode": "single_core", "domain": "single_core", "domains": ["single_core"], "source": "single_core"})
        _emit({
            "type": "route_decision", "mode": "single_core", "domain": "single_core",
            "domains": ["single_core"], "source": "single_core", "router_ms": 0, "plan_steps": 0,
        })
        fsm.transition(FSMState.EXECUTING, "single_core")
        base_context = ""  # 会话历史由 run_agent 以真实多轮消息传给模型，不再压成文字块
        raw_login = str(getattr(eff_perm, "login", None) or "").strip()
        req_login = getattr(erp, "user", None) if raw_login.lower() in ("", "__noauth__", "anonymous", "none") else raw_login
        req_tid = getattr(eff_perm, "tenant_id", None)
        try:
            with ledgermod.tenant_scope(login=req_login, tenant_id=req_tid):
                res = singlecoremod.run_single_core_ask(
                    text, prof, erp, history, prev_slots, eff_perm, omni_cfg, native_mode,
                    _emit, base_context, images, previous_draft, attachments,
                    draft_events, action_events, fsm=fsm, trace=trace, budget=budget,
                    dedup_fn=_dedup_drafts_and_actions, build_slots_fn=_build_action_slots,
                    discard_events=discard_events,
                )
        except Exception as e:
            fsm.force_terminal(FSMState.FAILED, f"unhandled:{type(e).__name__}")
            trace.record_degradation("UNHANDLED_EXCEPTION", str(e)[:200])
            res = {
                "ok": False, "error_code": "INTERNAL_ERROR",
                "message": f"单核运行异常：{str(e)[:160]}",
                "answer": "", "steps": [], "drafts": [], "actions": [],
                "action_slots": copy.deepcopy(prev_slots),
                "clarifications": [], "partial_failures": [], "grounded": False,
            }
        return _finish(res)

    plan = None
    plan_usage = {}
    planner_ms = 0
    route_decision = None
    if plan_override is not None:
        ok_ov, ov_errs = plannermod.validate_plan(plan_override)
        if not ok_ov:
            fsm.transition(FSMState.FAILED, "invalid_plan_override")
            return _finish({
                "ok": False,
                "message": "执行计划校验失败：" + "；".join(ov_errs),
                "errors": ov_errs,
                "steps": [],
                "drafts": [],
                "actions": [],
                "action_slots": copy.deepcopy(prev_slots),
                "clarifications": [],
                "partial_failures": [],
            })
        plan = plannermod.normalize_plan(plan_override, source="override")
        route_decision = routermode.RouteDecision(
            mode="dag", domain=(plan.get("domains") or [""])[0],
            domains=plan.get("domains") or [], plan=plan, source="override",
        )
    else:
        t_route = time.time()
        route_decision = routermode.route_request(
            text, prof=prof, erp=erp, active_actions=prev_slots, history=history,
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
            plan_usage.setdefault("prompt_tokens", 0)
            plan_usage.setdefault("completion_tokens", 0)
            budget.consume(plan_usage)
        plan = route_decision.plan if route_decision.mode == "dag" else None

    if route_decision is not None:
        r_dict = route_decision.to_dict()
        r_dict["abstain_reason"] = getattr(route_decision, "abstain_reason", "")
        trace.record_route(r_dict)
        _emit({
            "type": "route_decision",
            "mode": str(route_decision.mode or "single"),
            "domain": str(route_decision.domain or ""),
            "domains": list(route_decision.domains or ([route_decision.domain] if route_decision.domain else [])),
            "source": str(route_decision.source or ""),
            "router_ms": int(planner_ms or 0),
            "plan_steps": len((plan or {}).get("steps") or []) if plan else 0,
        })
        if getattr(route_decision, "fallback_reason", "") or getattr(route_decision, "degraded", False):
            trace.record_degradation(
                "PLANNER_FALLBACK",
                str(getattr(route_decision, "fallback_reason", "规划器降级为安全规则兜底")),
            )

    if route_decision is not None and route_decision.mode == "reject":
        fsm.transition(FSMState.REJECTED, route_decision.reject_code or "l4_guard")
        _emit({
            "type": "guard_reject",
            "code": str(route_decision.reject_code or "L4_FORBIDDEN"),
            "source": "router_guard",
            "reason": route_decision.reason or "该请求涉及高危系统操作，已被安全边界拒绝。",
            "latency_ms": int(planner_ms or 0),
        })
        return _finish({
            "ok": True,
            "tool": "l4_guard",
            "answer": route_decision.reason or "该请求涉及高危系统操作，已被安全边界拒绝。",
            "data": {"refused": route_decision.reject_code or "L4_FORBIDDEN"},
            "route": "omni_guard",
            "grounded": True,
            "steps": [],
            "tokens": {"prompt": 0, "completion": 0, "estimated": False,
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "reject", "router_ms": planner_ms},
            "drafts": [],
            "actions": [],
            "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [],
            "partial_failures": [],
            "plan": None,
        })

    if route_decision is not None and route_decision.mode == "out_of_scope":
        fsm.transition(FSMState.REJECTED, "out_of_scope")
        raw_reason = str(route_decision.reason or "").strip()
        if not raw_reason or len(raw_reason) <= 12:
            ans = "抱歉，我专注于本系统的进销存与财务经营助手（查库存、看毛利、往来对账、起草单据与审核等），这个问题超出我的业务范围。你可以直接问我「今天卖了多少」或「哪些商品低于安全库存」。"
        else:
            ans = raw_reason
        _emit({
            "type": "guard_reject",
            "code": "OUT_OF_SCOPE",
            "source": "oos_guard",
            "reason": ans,
            "latency_ms": int(planner_ms or 0),
        })
        return _finish({
            "ok": True,
            "tool": "oos_guard",
            "answer": ans,
            "data": {"refused": "OUT_OF_SCOPE"},
            "route": "omni",
            "grounded": True,
            "steps": [],
            "tokens": {"prompt": int(plan_usage.get("prompt_tokens") or 0),
                       "completion": int(plan_usage.get("completion_tokens") or 0),
                       "estimated": bool(plan_usage.get("estimated")),
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "out_of_scope", "router_ms": planner_ms},
            "drafts": [],
            "actions": [],
            "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [],
            "partial_failures": [],
            "plan": None,
        })

    if route_decision is not None and route_decision.mode == "clarify":
        fsm.transition(FSMState.COMPLETED, "router_clarify")
        q = route_decision.reason or "请补充具体单据或往来单位信息？"
        clar = {"status": contractsmod.CLARIFICATION_STATUS, "question": q, "title": "需要补充信息"}
        return _finish({
            "ok": True,
            "tool": "omni_router",
            "answer": q,
            "data": clar,
            "route": "omni",
            "grounded": True,
            "steps": [],
            "tokens": {"prompt": int(plan_usage.get("prompt_tokens") or 0),
                       "completion": int(plan_usage.get("completion_tokens") or 0),
                       "estimated": bool(plan_usage.get("estimated")),
                       "prompt_static_est": 0, "prompt_dynamic_est": 0},
            "meta": {"model": prof.get("model", ""), "omni": True, "mode": "clarify", "router_ms": planner_ms},
            "drafts": [],
            "actions": [],
            "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [clar],
            "partial_failures": [],
            "plan": None,
        })

    if route_decision is not None and route_decision.mode == "revision":
        clar = getattr(route_decision, "clarification", None)
        if clar:
            fsm.transition(FSMState.COMPLETED, "revision_clarify")
            return _finish(_revision_response(
                True, str(clar.get("question") or "请说明要修改哪一张草稿"),
                copy.deepcopy(prev_slots), clarifications=[clar], data=clar,
                target_idx=route_decision.target_slot_index,
                revision_level=getattr(route_decision, "revision_level", 4),
                router_ms=planner_ms, meta_extra={"model": prof.get("model", "")},
            ))
        fsm.transition(FSMState.EXECUTING, "revision_fast_path")
        base_context = ""  # 会话历史由 run_agent 以真实多轮消息传给模型，不再压成文字块
        tool_ctx_rev = toolsmod.ToolContext(
            erp=erp, on_event=_emit, images=images,
            previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
            omni_cfg=omni_cfg,
        )
        rev_res = _run_revision(
            route_decision, text, prev_slots, erp, prof, eff_perm, omni_cfg,
            tool_ctx_rev, base_context=base_context, router_ms=planner_ms,
        )
        fsm.transition(FSMState.VERIFYING, "revision_verify")
        fsm.transition(FSMState.COMPLETED if rev_res.get("ok") else FSMState.FAILED, "revision_done")
        return _finish(rev_res)

    if plan is not None:
        fsm.transition(FSMState.PLANNING, "dag_planned")
        trace.record_plan(plan)
        if plan_override is None and omni_cfg.get("plan_confirm"):
            fsm.transition(FSMState.COMPLETED, "awaiting_plan_confirm")
            return _finish({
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
                    "prompt_static_est": 0, "prompt_dynamic_est": 0,
                },
                "meta": {"model": prof.get("model", ""), "omni": True,
                         "mode": "dag", "planner_ms": planner_ms},
                "drafts": [],
                "actions": [],
                "action_slots": copy.deepcopy(prev_slots),
                "clarifications": [],
                "partial_failures": [],
            })
        budget.upgrade_token_limit(_request_token_limit(omni_cfg, is_dag=True))
        budget.upgrade_wall_timeout(_request_wall_timeout(omni_cfg, is_dag=True))
        fsm.transition(FSMState.EXECUTING, "dag_start")
    else:
        fsm.transition(FSMState.EXECUTING, f"single:{getattr(route_decision, 'domain', '') or 'core'}")

    base_context = ""  # 会话历史由 run_agent 以真实多轮消息传给模型，不再压成文字块
    raw_login = str(getattr(eff_perm, "login", None) or "").strip()
    req_login = getattr(erp, "user", None) if raw_login.lower() in ("", "__noauth__", "anonymous", "none") else raw_login
    req_tid = getattr(eff_perm, "tenant_id", None)
    try:
        with ledgermod.tenant_scope(login=req_login, tenant_id=req_tid):
            res = _run_omni_ask_scoped(
                route_decision, text, prof, erp, history, prev_slots, eff_perm, omni_cfg,
                native_mode, _emit, base_context, images, previous_draft, attachments,
                plan_usage, planner_ms, draft_events, action_events, plan, _emit,
                fsm=fsm, trace=trace, budget=budget, discard_events=discard_events,
            )
    except Exception as e:
        fsm.force_terminal(FSMState.FAILED, f"unhandled:{type(e).__name__}")
        trace.record_degradation("UNHANDLED_EXCEPTION", str(e)[:200])
        res = {
            "ok": False, "error_code": "INTERNAL_ERROR",
            "message": f"编排运行异常：{str(e)[:160]}",
            "answer": "", "steps": [], "drafts": [], "actions": [],
            "action_slots": copy.deepcopy(prev_slots),
            "clarifications": [], "partial_failures": [], "grounded": False,
        }
    return _finish(res)


def _run_omni_ask_scoped(
    route_decision, text, prof, erp, history, prev_slots, eff_perm, omni_cfg,
    native_mode, _emit, base_context, images, previous_draft, attachments,
    plan_usage, planner_ms, draft_events, action_events, plan, on_event,
    fsm=None, trace=None, budget=None, discard_events=None,
):
    from .blackboard import RunBlackboard
    from ..request_frame import current_request_frame
    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=_emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
        omni_cfg=omni_cfg,
    )
    try:
        tool_ctx.request_frame = current_request_frame()
    except Exception:
        pass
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
    shared_token_budget = budget

    if plan is None:
        single_out = _run_single_with_escalation(
            route_decision, text, prof, erp, history, prev_slots, eff_perm, omni_cfg,
            native_mode, tool_ctx, _emit, base_context=base_context,
            plan_usage=plan_usage, router_ms=planner_ms,
            draft_events=draft_events, action_events=action_events,
            blackboard=blackboard, fsm=fsm, trace=trace, budget=budget,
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
            shared_token_budget = single_out.get("token_budget")
        else:
            resp = single_out["response"]
            resp.setdefault("actions", [])
            resp.setdefault("clarifications", [])
            resp.setdefault("partial_failures", [])
            resp["action_slots"] = _build_action_slots(
                prev_slots, resp.get("actions"), resp.get("clarifications"),
                discard_events=discard_events, user_text=text,
            )
            return resp

    _emit({"type": "plan", "plan": plan})
    common = {
        "text": text, "prof": prof, "erp": erp, "history": history,
        "active_actions": prev_slots, "eff_perm": eff_perm, "omni_cfg": omni_cfg,
        "native_mode": native_mode, "base_context": base_context,
        "blackboard": blackboard, "on_event": on_event,
        "on_event_lock": threading.Lock(), "images": images,
        "previous_draft": previous_draft, "attachments": attachments,
        "token_budget": shared_token_budget,
        "fsm": fsm, "trace": trace,
    }
    base_tokens = {
        "prompt": int(plan_usage.get("prompt_tokens") or 0),
        "completion": int(plan_usage.get("completion_tokens") or 0),
        "estimated": bool(plan_usage.get("estimated")),
        "prompt_static_est": 0, "prompt_dynamic_est": 0,
    }
    if prior_escalation_tokens:
        base_tokens = dict(prior_escalation_tokens)
    base_llm_calls = (1 if plan_usage else 0) + int(prior_escalation_llm_calls or 0)
    if prior_escalation_tokens and plan_usage:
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
    res.setdefault("actions", [])
    res.setdefault("clarifications", [])
    res.setdefault("partial_failures", [])
    res["action_slots"] = _build_action_slots(
        prev_slots, res.get("actions"), res.get("clarifications"),
        discard_events=discard_events, user_text=text,
    )
    return res
