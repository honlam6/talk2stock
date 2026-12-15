#!/usr/bin/env python3
"""Omni v7 Single-Core ERP Agent 运行时（Claude Code / Hermes 单核范式）。

设计哲学：
- **单核统一推理，零无谓路由/规划跳数**：保留确定性前置安全护栏（L4 硬拦截、
  活跃草稿 4 级修订快路径、OOS 能力边界门控），其余全部业务查询与跨域复合任务
  直接进入 **1 个强 Agent 循环**，共享同一上下文，原生并行调用只读工具，
  彻底消除多 Agent 拆分带来的上下文断裂、专员拒答套话与拼装失真；
- **渐进式工具与规则装配（Progressive Disclosure）**：
  - 只读侧：一次性挂载权限允许的全量 L0 只读工具（经 `compact_schema` 压缩并享受
    Prefix Cache），任意单域/跨域复合查证 1–2 轮并发完成；
  - 写入侧：仅在识别到写/起草/审核/主数据变更意图（或附带图片/附件/草稿）时，
    按需挂载对应业务域的权限允许 `draft_*` 工具与精简业务规则（剔除多 Agent
    专员拒答与 `escalate_routing` 条目），所有写入严格止于服务端 HMAC 确认草稿；
- **完整复用商业级护栏**：行级数据权限（`perms.check_tool_allowed`）、SQL 语义静态检查
  （`dbread.lint_sql_semantics` + Golden Blueprints）、确定性数字接地 + 末步纠错、
  三维预算（Token/墙钟/步数）、工具熔断与循环检测、全链路 Trace / FSM / ActionSlot。
"""
import copy
import re
import time

from .. import agent as agentmod
from .. import ask as askmod
from .. import dbread as dbmod
from .. import tools as toolsmod
from ..runtime import FSMState, verify_final_response
from . import router as routermode
from .profiles import DOMAIN_PROFILES

# 写/起草/审批/主数据变更意图信号（仅用于按需挂载 draft_* 工具，绝不做权限放行；
# 实际写权限仍由 perms.check_tool_allowed 与服务端 HMAC 闸门强制校验）
_WRITE_INTENT_RE = re.compile(
    r"起草|草稿|录单|录入|开一?张?单|开单|下单|补货单|采购单|采购订单|请购单|销售单|销售订单"
    r"|入库单|出库单|退货单|收款单|付款单|转账单|收入单|支出单|预付款|调拨单|盘点单|组装单|拆卸单"
    r"|新建|新增|建档|修改|更改|调整|改价|改单|停用|启用|审核|反审核|结案|作废|删单|删除|红冲"
    r"|调拨|盘点|组装|拆卸|转单|转入库|转出库|生成.{0,8}(?:单|草稿|订单|收款|付款|调拨|盘点)"
    r"|帮我(?:进货|采购|卖|发货|出库|入库|退货|收款|付款|转账|核销|报损|盘盈|建|改)"
    r"|从.{1,16}(?:买|采购|进货)|卖给|发给|收.{1,12}(?:货款|欠款|尾款|预付)|付.{1,12}(?:货款|欠款|尾款)",
    re.I,
)

# 剥离 v6 多 Agent 专员时代的「越界/转交/escalate_routing」提示句，避免误导单核模型
_MULTI_AGENT_RULE_RE = re.compile(
    r"escalate_routing|越界起草|转交.{0,8}专家|发现错域|仅负责.{0,12}查询与起草|不在.{0,8}职责范围"
)

# 单核模式下跨所有业务域生效的核心约束（精简、无冲突）
_SINGLE_CORE_BASE_RULES = [
    "你是统一的全能 ERP 业务助手，可以直接组合调用所有已挂载的进销存、仓储、销售、采购、财务、主数据与报表工具，一次给出完整、统一的结论。",
    "面对复合问题（例如同时问低库存、近30天销量与建议补货量、当前库存总货值），优先在同一轮并行调用多个只读工具（如 low_stock、procurement_suggest、stock_value）一次性取齐全部数据。",
    "所有业务数字必须严格基于工具观察结果（允许确定的计数、差值如缺口=安全线-库存、分项合计）；严禁编造数字，严禁输出「不在职责范围内」「需由其他专员提供」等内部角色套话。",
    "当 stock_query 返回 ambiguous/variants（同名多规格）时，必须原样写出每个规格的型号、库存与单位；当返回 candidates 时逐个列给用户选择，不得替用户挑一个。",
    "所有写操作（draft_*）仅生成待人工确认草稿，绝不直接写库；缺失必填交易要素（数量、金额、交易对手、目标单号等）时直接调用对应 draft_* 工具返回 ClarificationRequest，禁止静默编造参数。",
]

# 仅保留工具名在以下白名单之外的 L0 只读工具（escalate_routing 属于 v6 多 Agent 逃生工具，单核不挂载）
_EXCLUDED_SINGLE_CORE_TOOLS = {"escalate_routing"}

# 高频核心只读工具（常驻首轮 openai_tools，覆盖 ~90% 老板日常查数；其余低频只读工具走 load_tools 延迟加载）
CORE_READONLY_TOOLS = {
    "account_balance",
    "debts",
    "low_stock",
    "master_count",
    "master_search",
    "month_stats",
    "my_permissions",
    "ops_summary",
    "procurement_suggest",
    "query_bills",
    "recent_bills",
    "report_official",
    "sql_query",
    "stock_query",
    "stock_value",
    "today_stats",
}

SINGLE_CORE_MAX_STEPS = 10


def split_single_core_tools(specs, lazy=True):
    """将已装配的工具拆分为（常驻核心 + 写工具）与（可按需 load_tools 加载的低频只读工具）。"""
    if not lazy:
        return list(specs), []
    active, deferred = [], []
    for sp in specs:
        if (not sp.read_only) or (sp.name in CORE_READONLY_TOOLS):
            active.append(sp)
        else:
            deferred.append(sp)
    return active, deferred


def has_write_intent(text, images=None, attachments=None, previous_draft=None):
    """轻量零 LLM 信号：判断本次请求是否需要按需挂载写工具。"""
    if images or attachments or previous_draft:
        return True
    return bool(_WRITE_INTENT_RE.search(str(text or "")))


def _detect_write_domains(text):
    """识别写操作涉及的业务域（归一化后的域集合）。"""
    t = str(text or "")
    doms = routermode._norm_domains(routermode.detect_domains(t))
    # 补充常见写操作短语对应的域，防止遗漏写工具
    if re.search(r"收款|付款|转账|核销|预付|收入单|支出单", t) and "finance" not in doms:
        doms.append("finance")
    if re.search(r"调拨|盘点|组装|拆卸|其它入库|其它出库|其他入库|其他出库|报损|盘盈", t) and "inventory" not in doms:
        doms.append("inventory")
    if re.search(r"审核|反审核|结案|作废|删单|改单|修改单据", t) and "workflow" not in doms:
        doms.append("workflow")
    if re.search(r"新建|新增|建档|修改(?:客户|供应商|商品|仓库|账户)|改价|停用|启用", t) and "master" not in doms:
        doms.append("master")
    if re.search(r"采购|请购|进货|补货", t) and "purchase" not in doms:
        doms.append("purchase")
    if re.search(r"销售|零售|卖给|发货|出库", t) and "sales" not in doms:
        doms.append("sales")
    return doms


def assemble_single_core_tools(text, perm_ctx=None, omni_cfg=None,
                               images=None, attachments=None, previous_draft=None):
    """单核渐进式工具装配：
    1. 挂载所有权限允许的 L0 只读工具（不含 escalate_routing）；
    2. 若检测到写意图（或带图/附件/草稿），按需挂载对应域的权限允许写工具
       （若未命中特定域，则挂载所有权限允许写工具，最多 16 个）。
    """
    from .. import perms as permsmod
    toolsmod.ensure_loaded()
    cfg = omni_cfg or {}
    specs = []
    seen = set()

    # 1) 全量权限允许的 L0 只读工具（按工具名排序，保证跨请求 schema 顺序 100% 稳定以命中 Prefix Cache）
    all_specs = sorted(toolsmod.REGISTRY.all_specs(), key=lambda s: s.name)
    for sp in all_specs:
        if not sp.read_only or sp.name in _EXCLUDED_SINGLE_CORE_TOOLS:
            continue
        ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
        if ok and sp.name not in seen:
            specs.append(sp)
            seen.add(sp.name)

    # 2) 按需挂载写工具
    write_domains = []
    want_write = has_write_intent(text, images=images, attachments=attachments, previous_draft=previous_draft)
    if want_write:
        write_domains = _detect_write_domains(text)
        dom_set = set(write_domains)
        for sp in all_specs:
            if sp.read_only or sp.name in seen:
                continue
            if dom_set and not (dom_set & set(sp.domains or [sp.domain])):
                # 兜底：草稿类通用入口 draft_order 在 purchase/sales/core 场景保持可用
                if not (sp.name == "draft_order" and (dom_set & {"purchase", "sales", "inventory"})):
                    continue
            ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
            if ok:
                specs.append(sp)
                seen.add(sp.name)
    return specs, want_write, write_domains


def assemble_single_core_rules(text, want_write=False, write_domains=None):
    """按需拼装精简业务规则：始终包含单核基础准则，仅在需要时附加相关域的精准业务约束。"""
    rules = list(_SINGLE_CORE_BASE_RULES)
    seen = set(rules)
    target_domains = list(write_domains or [])
    if not target_domains:
        target_domains = routermode._norm_domains(routermode.detect_domains(text))
    # 读场景只抽取少量高价值口径规则；写场景抽取对应域的写约束（过滤多 Agent 越界套话）
    for dom in target_domains[:3]:
        dprof = DOMAIN_PROFILES.get(dom) or {}
        for r in (dprof.get("rules") or []):
            r_str = str(r or "").strip()
            if not r_str or r_str in seen:
                continue
            if _MULTI_AGENT_RULE_RE.search(r_str):
                continue
            if not want_write and any(k in r_str for k in ("起草", "草稿", "draft_", "ClarificationRequest", "L2 操作", "L3 高危")):
                continue
            rules.append(r_str)
            seen.add(r_str)
    return "# 业务执行规则\n" + "\n".join(f"- {r}" for r in rules)


def _single_core_sticky(specs, text):
    names = {s.name for s in specs}
    parts = []
    if "sql_query" in names:
        parts.append(dbmod.CORE_SQL_CHEATSHEET)
        if routermode._ANALYTICS_RE.search(str(text or "")):
            try:
                idx = dbmod.schema_index()
                if idx:
                    parts.append(idx)
            except Exception:
                pass
    return "\n\n".join(p for p in parts if p)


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
    """执行单核 v7 ERP Agent 主循环并返回与 v6 完全兼容的响应契约。"""
    from .. import memory as memmod
    from .. import skills as skillmod

    t0 = time.time()
    specs, want_write, write_domains = assemble_single_core_tools(
        text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
        images=images, attachments=attachments, previous_draft=previous_draft,
    )
    lazy_enabled = bool((omni_cfg or {}).get("single_core_lazy_tools", True))
    active_specs, deferred_specs = split_single_core_tools(specs, lazy=lazy_enabled)
    rules_txt = assemble_single_core_rules(text, want_write=want_write, write_domains=write_domains)
    sticky = _single_core_sticky(active_specs, text)

    # 业务规则记忆 & 可复用经营 SOP 按需匹配注入（写入动态用户上下文，不破坏 Prefix Cache）
    matched_memories, memory_block = [], ""
    matched_skill, skill_block = None, ""
    try:
        matched_memories, memory_block = memmod.match_memory_for_prompt(text)
    except Exception:
        matched_memories, memory_block = [], ""
    try:
        matched_skill, skill_block = skillmod.match_skill_for_prompt(text)
    except Exception:
        matched_skill, skill_block = None, ""

    full_rules_txt = "\n\n".join(b for b in (rules_txt, memory_block, skill_block) if b)

    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
    )
    run_tools = toolsmod.to_agent_tools(active_specs, tool_ctx)
    deferred_run_tools = toolsmod.to_agent_tools(deferred_specs, tool_ctx) if deferred_specs else None

    # 给单核复合任务升级充足的 Token 预算（保留调用方配置的墙钟超时，不覆盖短超时）
    if budget is not None:
        try:
            sc_tok = int((omni_cfg or {}).get("max_request_tokens_single_core", 120000) or 120000)
            budget.upgrade_token_limit(sc_tok)
        except Exception:
            pass

    compact_ctx = bool((omni_cfg or {}).get("compact_context", True))
    ctx_parts = [base_context] if base_context else []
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
                "architecture": "single_core",
                "domain": "single_core",
                "title": "v7 单核智能中枢",
                "mode": "single_core",
                "wave": 0,
                "tools": [s.name for s in active_specs],
                "deferred_tools": [s.name for s in deferred_specs],
                "write_tools_mounted": bool(want_write),
                "matched_memories": [
                    {"id": m.get("id"), "category": m.get("category_label") or m.get("category"), "rule": str(m.get("rule") or "")[:90]}
                    for m in matched_memories
                ],
                "matched_skill": (
                    {"id": matched_skill.get("id"), "name": matched_skill.get("name"), "icon": matched_skill.get("icon", "⚡")}
                    if matched_skill else None
                ),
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
        deferred_tools=deferred_run_tools,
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
                "title": "全能单核 Agent",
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

    if not out.get("ok"):
        res = dict(out)
        res.setdefault("actions", [])
        res.setdefault("drafts", [])
        res.setdefault("clarifications", total_clars)
        res.setdefault("partial_failures", [])
        if not res["partial_failures"]:
            res["partial_failures"].append({
                "step": 1, "domain": "single_core",
                "error_code": res.get("error_code") or "STEP_FAILED",
                "message": res.get("message") or "执行失败",
            })
        res["action_slots"] = build_slots_fn(prev_slots, res["actions"], res["clarifications"]) if build_slots_fn else copy.deepcopy(prev_slots)
        if fsm is not None:
            fsm.force_terminal(
                FSMState.DEGRADED if (budget is not None and budget.exhausted()) else FSMState.FAILED,
                reason=res.get("error_code") or "single_core_failed",
            )
        if trace is not None and budget is not None and budget.exhausted():
            trace.record_degradation(budget.exhaustion_reason() or "BUDGET_EXHAUSTED", "单核执行阶段预算耗尽")
        return res

    dedup_drafts, dedup_actions, dedup_warns = (
        dedup_fn(draft_events or [], action_events or [])
        if dedup_fn else (list(draft_events or []), list(action_events or []), [])
    )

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
        "mode": "single_core",
        "router_ms": 0,
        "planner_ms": 0,
        "steps_ms": [ms],
        "tools_injected": [len(active_specs)],
        "tools_injected_names": [[s.name for s in active_specs]],
        "tools_injected_detail": [{"count": len(active_specs), "names": [s.name for s in active_specs]}],
        "deferred_tools_available": len(deferred_specs),
        "deferred_tools_names": [s.name for s in deferred_specs],
        "write_tools_mounted": bool(want_write),
        "write_domains": list(write_domains),
        "matched_memories": [m.get("id") for m in matched_memories],
        "matched_skill": matched_skill.get("id") if matched_skill else "",
        "matched_skill_name": matched_skill.get("name") if matched_skill else "",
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
