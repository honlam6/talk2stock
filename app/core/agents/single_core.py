#!/usr/bin/env python3
"""Omni v8 Single-Core ERP Agent 运行时（收口静态工具 + 冻结记忆快照 + 零正则拦截）。

架构核心升级（v7 → v8）：
1. **工具收口（59 → 13 强类型静态领域工具，冷启动硬封顶 ≤ 2,000 tokens）**：
   - 彻底废弃 v7 的 `load_tools` 懒加载拆包与 `_WRITE_INTENT_RE` 正则写意图门控；
   - 每轮请求静态、按字母序全量挂载 13 个领域门面工具（行级受限用户自动剔除 `erp_sql`），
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
from .. import tools as toolsmod
from ..runtime import FSMState, verify_final_response
from ..tools import v8_facade as facademod
from . import router as routermode

SINGLE_CORE_MAX_STEPS = 10

# v8 单核高管简报式行为准则（精简、无冲突、零多 Agent 套话）
_SINGLE_CORE_BASE_RULES = [
    "你是统一的全能 ERP 业务助手，所有进销存、仓储、采销、财务、主数据、报表、记忆与历史检索能力均已通过 13 个领域工具常驻就绪。",
    "混合输入容错：若用户既包含闲聊/非 ERP 问题（如天气、百科）又包含真实 ERP 业务需求，用不超过半句话礼貌说明不查外部天气/非 ERP 事项，并立即执行其中的 ERP 业务；若纯属非 ERP 闲聊，简短礼貌告知专注范围即可。",
    "并行取证：面对复合查询（如同时查低库存、补货建议与总货值），优先在同一轮并行调用多个只读工具一次性取齐数据。",
    "高管简报式表达：第一句直接给核心结论与带单位的精确数字；禁止「好的」「根据查询」「我为您查询了」「如有需要请随时告诉我」等废话前后缀；禁止向用户报内部工具名或数据库字段名；≥3 条明细用紧凑 Markdown 表格（≤5 列，汇总行加粗）且不重复复述表格内容。",
    "严格事实接地：所有业务数字必须来自工具结果（允许确定的计数、差值与合计），严禁编造；同名多规格商品（variants/candidates）必须完整列出供用户选择。",
    "写操作安全边界：所有 draft_* 仅生成待人工确认草稿，绝不直接写库；缺失必填要素时由工具返回澄清提示，并用 1 行话精准追问缺失项。",
    "持久记忆维护：上下文已全量注入用户与企业持久记忆快照；仅当用户明确声明长期规则/偏好或纠正习惯时调用 memory(add/replace/remove)，单次流水不写入记忆。",
]


def assemble_single_core_tools(text="", perm_ctx=None, omni_cfg=None,
                               images=None, attachments=None, previous_draft=None):
    """v8 静态全量挂载 13 个强类型领域门面工具（零正则、零懒加载、按名排序）。"""
    specs = facademod.get_v8_facade_specs(perm_ctx=perm_ctx, omni_cfg=omni_cfg)
    # 返回签名与 v7 保持兼容：(specs, want_write, write_domains)
    return specs, True, ["all"]


def split_single_core_tools(specs, lazy=False):
    """v8 废弃懒加载拆分：全部 13 个收口工具一步静态常驻，deferred 恒为空。"""
    return list(specs), []


def assemble_single_core_rules(text="", want_write=True, write_domains=None):
    """v8 精简统一规则（字节稳定，利于 Prefix Cache 命中）。"""
    return "# 业务执行与表达准则\n" + "\n".join(f"- {r}" for r in _SINGLE_CORE_BASE_RULES)


def _single_core_sticky(specs, text):
    """SQL 参考材料按需注入：只有分析型问句才带速查（其余问句靠 erp_sql(schema) 现取）。

    工具可见性不受影响——erp_sql 始终挂载；这里只是把 ~740 tok 的参考材料从「每轮必带」
    改成「要用才取」。
    """
    names = {s.name for s in specs}
    if "erp_sql" not in names and "sql_query" not in names:
        return ""
    if not routermode._ANALYTICS_RE.search(str(text or "")):
        return ""
    return dbmod.CORE_SQL_CHEATSHEET


def _single_core_effort(text, omni_cfg):
    oc = omni_cfg if isinstance(omni_cfg, dict) else {}
    if routermode._ANALYTICS_RE.search(str(text or "")):
        return str(oc.get("analytics_reasoning_effort") or "medium").strip() or "medium"
    return str(oc.get("agent_reasoning_effort") or "minimal").strip() or "minimal"


def run_single_core_ask(
    text, prof, erp, history, prev_slots, eff_perm, omni_cfg, native_mode,
    emit, base_context, images, previous_draft, attachments,
    draft_events, action_events, fsm=None, trace=None, budget=None,
    dedup_fn=None, build_slots_fn=None,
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
    total_clars = []
    for c in (out.get("clarifications") or []):
        if isinstance(c, dict) and c not in total_clars:
            total_clars.append(c)
    for st in total_steps:
        c = st.get("clarification")
        if isinstance(c, dict) and c not in total_clars:
            total_clars.append(c)

    # 失败路径同样必须回带已经产生并推给前端的草稿/动作事件（否则前端有卡、响应却是空的）
    _dt = [dict(x) if isinstance(x, dict) else x for x in (draft_events or [])]
    _at = [dict(x) if isinstance(x, dict) else x for x in (action_events or [])]
    dedup_drafts, dedup_actions, dedup_warns = (
        dedup_fn(_dt, _at)
        if dedup_fn else (list(_dt), list(_at), [])
    )

    if not out.get("ok"):
        res = dict(out)
        if dedup_actions or not res.get("actions"):
            res["actions"] = list(dedup_actions)
        if dedup_drafts or not res.get("drafts"):
            res["drafts"] = list(dedup_drafts)
        res.setdefault("clarifications", total_clars)
        res.setdefault("partial_failures", [])
        if not res["partial_failures"]:
            res["partial_failures"].append({
                "step": 1, "domain": "single_core",
                "error_code": res.get("error_code") or "STEP_FAILED",
                "message": res.get("message") or "执行失败",
            })
        if dedup_warns:
            res.setdefault("warnings", dedup_warns)
        res["partial"] = bool(dedup_drafts or dedup_actions)
        res["action_slots"] = (
            build_slots_fn(prev_slots, res["actions"], res["clarifications"])
            if build_slots_fn else copy.deepcopy(prev_slots)
        )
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
        "actions": dedup_actions,
        "action_slots": build_slots_fn(prev_slots, dedup_actions, total_clars) if build_slots_fn else copy.deepcopy(prev_slots),
        "clarifications": total_clars,
        "partial_failures": [],
        "plan": None,
    }
    if dedup_warns:
        res["warnings"] = dedup_warns
    return res
