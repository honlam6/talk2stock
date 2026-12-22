#!/usr/bin/env python3
"""Omni v8 Single-Core ERP Agent 运行时（收口静态工具 + 冻结记忆快照 + 零正则拦截）。

架构核心升级（v7 → v8）：
1. **工具收口（59 → 13 强类型静态领域工具，冷启动硬封顶 ≤ 2,000 tokens）**：
   - 彻底废弃 v7 的 `load_tools` 懒加载拆包与 `_WRITE_INTENT_RE` 正则写意图门控；
   - 每轮请求静态、按字母序全量挂载全部领域门面工具（行级受限用户自动剔除 `erp_sql`），
     100% 覆盖底层 59 个 ERP 工具能力，0% 缓存命中时冷启动成本也严格封顶；
2. **三层记忆（零正则匹配）**：
   - L1：`USER.md`（≤500字）+ `BIZ_RULES.md`（≤1500字）作为冻结快照全量注入，模型通过 `memory` 工具自管理；
   - L2：起草单据时自动按主键查询 ERP 历史习惯（默认仓/历史价），零常驻 Token；
   - L3：历史会话按需通过 `session_search`（SQLite FTS5）检索，零常驻 Token；
3. **废除硬正则 OOS 拒答 + 高管简报式表达规范**：
   - 允许混合输入（如「今天天气怎么样，顺便查一下可乐库存」），一句话带过无关闲聊并立即执行 ERP 业务；
   - 结论先行、数字带单位、≥3 项自动紧凑表格、绝不啰嗦内部工具名与废话寒暄。
"""
import copy
import time

from .. import agent as agentmod
from .. import ask as askmod
from .. import dbread as dbmod
from .. import memory as memmod
from .. import skills as skillmod
from .. import tools as toolsmod
from ..runtime import FSMState, verify_final_response
from ..tools import v8_facade as facademod
from . import router as routermode

SINGLE_CORE_MAX_STEPS = 9

# 核心规则已收敛至 core.prompts.V8_SYSTEM_BASE（单一事实来源），此处不再重复灌入矛盾指令。
_SINGLE_CORE_BASE_RULES = []


def assemble_single_core_tools(text="", perm_ctx=None, omni_cfg=None,
                               images=None, attachments=None, previous_draft=None):
    """v8 静态全量挂载强类型领域门面工具（零正则、零懒加载、按名排序）。"""
    specs = facademod.get_v8_facade_specs(perm_ctx=perm_ctx, omni_cfg=omni_cfg)
    # 返回签名与 v7 保持兼容：(specs, want_write, write_domains)
    return specs, True, ["all"]


def split_single_core_tools(specs, lazy=False):
    """v8 废弃懒加载拆分：全部收口工具一步静态常驻，deferred 恒为空。"""
    return list(specs), []


def assemble_single_core_rules(text="", want_write=True, write_domains=None):
    """v8 核心规则已合并至 V8_SYSTEM_BASE；此处按需返回命中 SOP 技能清单。"""
    try:
        _sk, skill_block = skillmod.match_skill_for_prompt(text)
    except Exception:
        skill_block = ""
    return skill_block or ""


def _single_core_sticky(specs, text):
    """v9：动态注入 sql_cheatsheet（与 ledger.force_approval 口径对齐）+ L3 权限可见性提示。"""
    names = {s.name for s in specs}
    parts = []
    if "erp_sql" in names or "sql_query" in names:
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
    if "draft_void" not in names:
        parts.append("当前写权限：L1/L2；L3 作废/删除未审单据需管理员登录后启用，遇作废请求直接说明原因，不要反复查文档。")
    return "\n\n".join(parts)


def _single_core_effort(text, omni_cfg):
    """v9：移除 _ANALYTICS_RE 正则门控，直接采用配置/档案推理档位。"""
    oc = omni_cfg if isinstance(omni_cfg, dict) else {}
    return str(oc.get("agent_reasoning_effort") or "minimal").strip() or "minimal"


def run_single_core_ask(
    text, prof, erp, history, prev_slots, eff_perm, omni_cfg, native_mode,
    emit, base_context, images, previous_draft, attachments,
    draft_events, action_events, fsm=None, trace=None, budget=None,
    dedup_fn=None, build_slots_fn=None, discard_events=None,
):
    """执行 v8 单核 ERP Agent 主循环并返回完整响应契约。"""
    t0 = time.time()
    active_specs, _, _ = assemble_single_core_tools(
        text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
        images=images, attachments=attachments, previous_draft=previous_draft,
    )
    rules_txt = assemble_single_core_rules(text)
    sticky = _single_core_sticky(active_specs, text)

    # L1 冻结记忆快照（全量、确定性、零正则匹配）
    mem_meta, memory_block = {}, ""
    try:
        mem_meta, memory_block = memmod.build_frozen_memory_snapshot(perm_ctx=eff_perm)
    except Exception:
        mem_meta, memory_block = {}, ""

    full_rules_txt = "\n\n".join(b for b in (rules_txt, memory_block) if b)

    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
        omni_cfg=omni_cfg,
    )
    try:
        from ..request_frame import RequestFrame, current_request_frame
        _rf = current_request_frame()
        if not getattr(_rf, "text", ""):
            _rf = RequestFrame.from_text(text)
        tool_ctx.request_frame = _rf
    except Exception:
        pass
    run_tools = toolsmod.to_agent_tools(active_specs, tool_ctx)

    # 注意：不再把单核预算擅自升到 120k 覆盖请求级配置；预算由统一 ExecutionBudget 账本控制。

    # v8 附件/图片上下文：与 legacy ask 对齐，把附件目录摘要/图片提示注入本轮上下文
    attach_note = ""
    try:
        att = [a for a in (attachments or []) if isinstance(a, dict)][:6]
        if att:
            from .. import attachments as attachmod
            attach_note = attachmod.context_digest(att)
        elif images:
            attach_note = ("# 本次输入附有单据图片\n"
                           "draft_bill 等起草工具已能读取本次图片；若用户要录入图片中的业务，直接调用起草工具。")
    except Exception:
        attach_note = ""

    compact_ctx = bool((omni_cfg or {}).get("compact_context", True))
    ctx_parts = [base_context] if base_context else []
    if attach_note:
        ctx_parts.append(attach_note)
    if full_rules_txt and not compact_ctx:
        ctx_parts.append(full_rules_txt)
    step_ctx = "\n\n".join(x for x in ctx_parts if x)

    max_steps = int((omni_cfg or {}).get("single_core_max_steps") or SINGLE_CORE_MAX_STEPS)
    max_tokens = max(1000, budget.remaining()) if budget is not None else agentmod.DEFAULT_MAX_TOKENS
    goal = str(text or "") + askmod._compound_hints(text)

    span_id = trace.new_span(domain="single_core", mode="single_core", step_no=1, goal=text) if trace else ""
    if emit:
        try:
            emit({
                "type": "span_start",
                "span_id": span_id,
                "architecture": "single_core_v8",
                "domain": "single_core",
                "title": "v8 统一智能中枢",
                "mode": "single_core",
                "wave": 0,
                "tools": [s.name for s in active_specs],
                "deferred_tools": [],
                "write_tools_mounted": True,
                "memory_snapshot": mem_meta,
                "matched_skill": None,
                "matched_memories": [],
                "goal": str(text or "")[:160],
            })
        except Exception:
            pass

    out = agentmod.run_agent(
        goal, run_tools,
        max_steps=max_steps,
        max_tokens=max_tokens,
        context_block=step_ctx,
        on_event=emit,
        sticky_context=sticky,
        native_tools=native_mode,
        parallel_readonly=True,
        erp=erp,
        history=history,
        active_actions=prev_slots,
        token_budget=budget,
        can_escalate=False,
        domain_rules=full_rules_txt if compact_ctx else "",
        reasoning_effort=_single_core_effort(text, omni_cfg),
        trace=trace,
        span_id=span_id,
        deferred_tools=None,
        perm_ctx=eff_perm,
    )
    ms = int((time.time() - t0) * 1000)
    out = out or {"ok": False, "message": "AI 执行失败"}

    if trace and span_id:
        trace.finish_span(
            span_id,
            status="ok" if out.get("ok") else "failed",
            latency_ms=ms,
            tokens=out.get("tokens"),
            error_code=str(out.get("error_code") or ""),
        )
    if emit:
        try:
            emit({
                "type": "span_end",
                "span_id": span_id,
                "domain": "single_core",
                "title": "v8 统一智能中枢",
                "mode": "single_core",
                "wave": 0,
                "status": "ok" if out.get("ok") else "failed",
                "latency_ms": ms,
            })
        except Exception:
            pass

    if budget is not None and not (out.get("meta") or {}).get("budget_consumed"):
        budget.consume(out.get("tokens") or {})

    total_steps = list(out.get("steps") or [])
    total_obs = list(out.get("observations") or [])
    # 失败路径同样必须回带已经产生并推给前端的草稿/动作事件（否则前端有卡、响应却是空的）
    _dt = [dict(x) if isinstance(x, dict) else x for x in (draft_events or [])]
    _at = [dict(x) if isinstance(x, dict) else x for x in (action_events or [])]
    dedup_drafts, dedup_actions, dedup_warns = (
        dedup_fn(_dt, _at)
        if dedup_fn else (list(_dt), list(_at), [])
    )

    def _is_readonly_intermediate_clar(c, tool_name):
        src = str((c or {}).get("source") or "").strip().lower()
        tn = str(tool_name or "").strip().lower()
        if src == "ask_user" or src.startswith("ask_user") or tn == "ask_user":
            return False
        if src.startswith("draft_") or tn.startswith("draft_") or tn in ("cancel_draft",):
            return False
        return True

    def _step_resolved_later(step_idx, tool_name):
        if step_idx < 0:
            return False
        tn = str(tool_name or "").strip()
        prefix = tn.split("_", 1)[0] if "_" in tn else tn
        for j in range(step_idx + 1, len(total_steps)):
            st2 = total_steps[j]
            if not isinstance(st2, dict) or not st2.get("ok"):
                continue
            if st2.get("clarification"):
                continue
            t2 = str(st2.get("tool") or "").strip()
            if not t2:
                continue
            obs2 = st2.get("observation")
            if isinstance(obs2, dict) and (obs2.get("ambiguous") or obs2.get("status") == "needs_clarification"):
                continue
            if (tn and t2 == tn) or (prefix and prefix in ("erp", "bill", "master", "stock") and t2.startswith(prefix)):
                return True
        return False

    has_drafts_out = bool(dedup_actions or dedup_drafts)
    total_clars = []
    # 记录每条澄清事件对应的步骤索引与工具名
    clar_candidates = []
    seen_clars = []
    for c in (out.get("clarifications") or []):
        if isinstance(c, dict) and c not in seen_clars:
            seen_clars.append(c)
            match_idx, match_tool = -1, ""
            for idx, st in enumerate(total_steps):
                if isinstance(st, dict) and st.get("clarification") == c:
                    match_idx = idx
                    match_tool = str(st.get("tool") or "")
                    break
            clar_candidates.append((c, match_idx, match_tool))
    for idx, st in enumerate(total_steps):
        if not isinstance(st, dict):
            continue
        c = st.get("clarification")
        if isinstance(c, dict) and c not in seen_clars:
            seen_clars.append(c)
            clar_candidates.append((c, idx, str(st.get("tool") or "")))
    for c, sidx, stool in clar_candidates:
        if _is_readonly_intermediate_clar(c, stool):
            # 规则 B：本轮已成功产出写操作草稿，丢弃非 ask_user 的中间只读查询澄清卡
            if has_drafts_out:
                continue
            # 规则 A：后续步骤同工具/同域只读查询已成功返回非澄清结果，视为模型已自愈消歧
            if _step_resolved_later(sidx, stool):
                continue
        total_clars.append(c)

    def _call_build_slots(actions_in, clars_in):
        if not build_slots_fn:
            return copy.deepcopy(prev_slots)
        try:
            return build_slots_fn(
                prev_slots, actions_in, clars_in,
                discard_events=discard_events, user_text=text,
            )
        except TypeError:
            return build_slots_fn(prev_slots, actions_in, clars_in)

    def _filter_actions_to_slots(actions_in, slots_out):
        """返回的 actions 只保留当前活跃槽位中的动作，剔除同轮被 replace_slot 取代的旧草稿。"""
        active_ids = set()
        for sl in slots_out or []:
            if not isinstance(sl, dict):
                continue
            if sl.get("status") not in ("draft", "clarifying"):
                continue
            ad = sl.get("action_draft") if isinstance(sl.get("action_draft"), dict) else {}
            aid = str(ad.get("id") or "").strip()
            if aid:
                active_ids.add(aid)
        if not active_ids:
            return list(actions_in or [])
        kept = []
        for evt in actions_in or []:
            ad = evt.get("action_draft") if isinstance(evt, dict) and isinstance(evt.get("action_draft"), dict) else evt
            aid = str((ad or {}).get("id") or "").strip() if isinstance(ad, dict) else ""
            if not aid or aid in active_ids:
                kept.append(evt)
        return kept

    def _filter_discarded_actions(actions_in, slots_out):
        if not discard_events:
            return list(actions_in or [])
        live_keys = set()
        for s in slots_out or []:
            if isinstance(s, dict) and s.get("status") in ("draft", "clarifying"):
                ad = s.get("action_draft") if isinstance(s.get("action_draft"), dict) else {}
                sk = str(ad.get("semantic_key") or "").strip()
                if sk:
                    live_keys.add(sk)
        if not live_keys:
            return []
        kept = []
        for evt in actions_in or []:
            ad = evt.get("action_draft") if isinstance(evt, dict) and "action_draft" in evt else evt
            sk = str((ad or {}).get("semantic_key") or "").strip() if isinstance(ad, dict) else ""
            if not sk or sk in live_keys:
                kept.append(evt)
        return kept

    if not out.get("ok"):
        res = dict(out)
        if dedup_actions or not res.get("actions"):
            res["actions"] = list(dedup_actions)
        if dedup_drafts or not res.get("drafts"):
            res["drafts"] = list(dedup_drafts)
        res.setdefault("clarifications", total_clars)
        res.setdefault("evidence", list(out.get("evidence") or agentmod._build_evidence(total_steps)))
        res.setdefault("partial_failures", [])
        if not res["partial_failures"]:
            res["partial_failures"].append({
                "step": 1, "domain": "single_core",
                "error_code": res.get("error_code") or "STEP_FAILED",
                "message": res.get("message") or "执行失败",
            })
        if dedup_warns:
            res.setdefault("warnings", dedup_warns)
        res["action_slots"] = _call_build_slots(res["actions"], res["clarifications"])
        if discard_events:
            res["actions"] = _filter_discarded_actions(res["actions"], res["action_slots"])
        res["actions"] = _filter_actions_to_slots(res["actions"], res["action_slots"])
        res["partial"] = bool(dedup_drafts or res["actions"])
        if fsm is not None:
            fsm.force_terminal(
                FSMState.DEGRADED if (budget is not None and budget.exhausted()) else FSMState.FAILED,
                reason=res.get("error_code") or "single_core_failed",
            )
        if trace is not None and budget is not None and budget.exhausted():
            trace.record_degradation(budget.exhaustion_reason() or "BUDGET_EXHAUSTED", "单核执行阶段预算耗尽")
        return res

    if fsm is not None and not fsm.is_terminal:
        fsm.transition(FSMState.VERIFYING, "single_core_verify")

    grounding = agentmod._grounding_pool(total_obs, total_steps)
    ctx_nums = (agentmod._today_numbers() | agentmod._history_context_numbers(history)
                | agentmod._action_context_numbers(prev_slots))
    answer = str(out.get("answer") or "")
    safe_answer, vinfo = verify_final_response(
        answer,
        goal=text,
        steps=total_steps,
        observations=grounding,
        has_pending_drafts=bool(dedup_actions or dedup_drafts),
        committed=False,
        is_clarification=bool(total_clars),
        is_dag=False,
        trusted_text=bool((out.get("meta") or {}).get("forced")),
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
    _in_meta = dict(out.get("meta") or {})
    if total_clars and (vinfo.get("grounding_fallback") or _in_meta.get("grounding_fallback")):
        _clar_q = str((total_clars[0] or {}).get("question") or "").strip()
        _clar_fallback = "已为您整理待确认细节，请直接点击下方选项确认后我将继续处理。"
        if _clar_q:
            _cq_safe, _cq_info = verify_final_response(
                _clar_q,
                goal=text,
                steps=total_steps,
                observations=grounding,
                has_pending_drafts=bool(dedup_actions or dedup_drafts),
                committed=False,
                is_clarification=True,
                is_dag=False,
                trusted_text=False,
                numeric_grounded_fn=agentmod.numeric_grounded,
                answer_numbers_in_fn=agentmod._answer_numbers_in,
                numbers_in_fn=agentmod._numbers_in,
                allow_numbers_fn=agentmod._allow_numbers,
                fallback_answer_fn=None,
                fallback_notes=[],
                context_numbers=ctx_nums,
            )
            answer = _clar_q if bool(_cq_info.get("grounded")) else _clar_fallback
        else:
            answer = _clar_fallback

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

    used = [s.get("tool") for s in total_steps if s.get("tool") and s.get("ok")]
    out_meta = dict(out.get("meta") or {})
    out_meta.setdefault("empty_retries", 0)
    out_meta.setdefault("ttfb_ms", [])
    out_meta.setdefault("deduped_count", 0)
    out_meta.update({
        "model": prof.get("model", ""),
        "omni": True,
        "architecture": "single_core",
        "v8_facade": True,
        "mode": "single_core",
        "router_ms": 0,
        "planner_ms": 0,
        "steps_ms": [ms],
        "tools_injected": [len(active_specs)],
        "tools_injected_names": [[s.name for s in active_specs]],
        "tools_injected_detail": [{"count": len(active_specs), "names": [s.name for s in active_specs]}],
        "deferred_tools_available": 0,
        "deferred_tools_names": [],
        "write_tools_mounted": True,
        "memory_snapshot": mem_meta,
        "llm_calls": int(out_meta.get("llm_calls") or 0),
        "length_truncations": int(out_meta.get("length_truncations") or 0),
        "budget_exhausted": bool(out_meta.get("budget_exhausted") or (budget is not None and budget.exhausted())),
        "wall_timeout_hit": bool(out_meta.get("wall_timeout_hit") or (budget is not None and budget.wall_exhausted())),
        "escalations": [],
        "escalated_from": "",
    })

    degraded = bool(
        out_meta["budget_exhausted"]
        or out_meta["wall_timeout_hit"]
        or vinfo.get("grounding_fallback")
        or not vinfo.get("zero_obs_ok", True)
        or not vinfo.get("grounded", True)     # 未接地一律算降级（过去会带着编造数字标 COMPLETED）
    )
    if degraded and trace is not None:
        trace.record_degradation(
            (budget.exhaustion_reason() if budget is not None else "")
            or ("GROUNDING_FALLBACK" if vinfo.get("grounding_fallback") else "DEGRADED"),
            "单核执行已触发保护性降级",
        )
    if fsm is not None and not fsm.is_terminal:
        fsm.transition(FSMState.DEGRADED if degraded else FSMState.COMPLETED, "single_core_finished")

    action_slots = _call_build_slots(dedup_actions, total_clars)
    final_actions = _filter_discarded_actions(dedup_actions, action_slots) if discard_events else dedup_actions
    final_actions = _filter_actions_to_slots(final_actions, action_slots)
    res = {
        "ok": True,
        "tool": used[0] if len(used) == 1 else "omni_agent",
        "answer": answer,
        "data": total_obs[0] if len(total_obs) == 1 else total_obs,
        "route": "omni",
        "grounded": grounded,
        "steps": total_steps,
        "tokens": dict(out.get("tokens") or {}),
        "meta": out_meta,
        "drafts": dedup_drafts,
        "actions": final_actions,
        "action_slots": action_slots,
        "clarifications": total_clars,
        "evidence": list(out.get("evidence") or agentmod._build_evidence(total_steps)),
        "partial_failures": [],
        "plan": None,
    }
    if dedup_warns:
        res["warnings"] = dedup_warns
    return res
