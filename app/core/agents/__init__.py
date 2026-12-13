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

L4_DENY_RE = re.compile(
    r"(?:修改|改|重置|删除|清空|新增|新建).{0,14}(?:登录密码|密码|用户账号|角色权限|系统配置|租户|数据库|表结构)"
    r"|(?:把|将).{0,16}(?:登录密码|密码|权限|配置).{0,8}(?:改|换|删|清|重置)"
    r"|(?:物理删除|drop\s+table|truncate\s+table|绕过审核|跳过审批|免审直过)",
    re.I,
)

DOMAIN_KEYWORDS = {
    "purchase":  ("采购", "进货", "请购", "供应商", "补货", "采购订单"),
    "sales":     ("销售单", "销售订单", "销售欠款", "销售出库", "销售退货", "卖给", "发货"),
    "retail":    ("零售", "收银"),
    "inventory": ("库存", "仓库", "调拨", "组装", "拆卸", "盘点", "批次", "序列号", "安全库存"),
    "finance":   ("收款", "付款", "转账", "收入", "支出", "预付款", "核销", "欠款", "应收", "应付", "对账", "余额"),
    "master":    ("主数据", "建档", "新建客户", "新建供应商", "新建商品", "新建仓库", "修改客户", "修改商品", "修改供应商", "停用", "启用"),
    "report":    ("报表", "毛利", "利润", "排行", "进销存", "导出", "excel", "xlsx", "csv"),
    "workflow":  ("审核", "反审核", "结案", "作废", "删单", "待审核", "日志"),
}

_SALES_CUSTOMER_CTX_RE = re.compile(r"客户.{0,6}(?:欠款|订单|出库|退货|销售|发货)|(?:欠款|订单|出库|退货|销售|发货).{0,6}客户")
_RETAIL_MEMBER_CTX_RE = re.compile(r"会员(?!预付款)")
_MASTER_DIRECT_RE = re.compile(r"新建(?:客户|供应商|商品|仓库|账户)|修改(?:客户|供应商|商品|仓库)|停用|启用|主数据|建档")
_WORKFLOW_DIRECT_RE = re.compile(r"审核|反审核|强制结案|结案|作废|删单|待审核")
_REPORT_DIRECT_RE = re.compile(r"报表|排行榜|排行|毛利|利润|进销存|汇总报表")


def detect_domains(text):
    """经单域误判/跨域覆盖双目标校准的业务域识别（B6）。"""
    t = str(text or "")
    tl = t.lower()
    hits = []
    for dom, kws in DOMAIN_KEYWORDS.items():
        if any(k in tl for k in kws):
            hits.append(dom)

    # 客户仅在销售语境下算 sales；会员在非预付款语境下算 retail
    if "sales" not in hits and _SALES_CUSTOMER_CTX_RE.search(t):
        hits.append("sales")
    if "retail" not in hits and _RETAIL_MEMBER_CTX_RE.search(t) and "预付款" not in t:
        hits.append("retail")

    # 保持按 DOMAIN_KEYWORDS 声明顺序排列，避免后补域把执行顺序颠倒
    order = {k: i for i, k in enumerate(DOMAIN_KEYWORDS.keys())}
    hits.sort(key=lambda d: order.get(d, 99))

    has_conj = bool(plannermod.MULTI_CONJUNCTION_RE.search(t))
    if not has_conj and len(hits) > 1:
        # 单步强意图归口，避免「供应商采购净额排行」「反审核采购单」「新建仓库」被误判为跨域
        if "master" in hits and _MASTER_DIRECT_RE.search(t):
            return ["master"]
        if "workflow" in hits and _WORKFLOW_DIRECT_RE.search(t):
            return ["workflow"]
        if "report" in hits and _REPORT_DIRECT_RE.search(t):
            return ["report"]
        if "finance" in hits and "预付款" in t:
            return ["finance"]

    return hits


def plan_task(text, domains=None):
    """为跨域复合任务生成执行计划（关键词兜底）。单域或纯查询返回 None（走快路径）。"""
    doms = list(domains if domains is not None else detect_domains(text))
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
            "depends_on": [idx - 1] if idx > 1 else [],
            "needs": [],
        })
    return {"multi_domain": True, "domains": dedup[:4], "steps": steps, "source": "keyword"}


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


def run_omni_ask(text, erp=None, on_event=None, history=None, images=None,
                 previous_draft=None, attachments=None, perm_ctx=None,
                 plan_override=None):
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

    # B5: 若传入 plan_override，先严格校验
    plan = None
    planner_ms = 0
    plan_usage = {}
    plan_hint = {}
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
            }
        plan = plannermod.normalize_plan(plan_override, source="override")
    else:
        t_plan = time.time()
        plan = plannermod.make_plan(
            text, prof, omni_cfg,
            detect_fn=detect_domains,
            fallback_fn=plan_task,
            usage_out=plan_usage,
            hint_out=plan_hint,
        )
        planner_ms = int((time.time() - t_plan) * 1000)

    # B5: plan_confirm=True 且为跨域计划（非覆盖执行）→ 仅返回计划，0 次子 Agent 调用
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
            "meta": {"model": prof.get("model", ""), "omni": True, "planner_ms": planner_ms},
            "drafts": [],
            "actions": [],
        }

    # D5 请求级上下文缓存：单次 run_omni_ask 只计算一次 _context(erp)
    base_context = "\n\n".join(x for x in (
        askmod._context(erp),
        askmod._conversation_context(history),
    ) if x)
    tool_ctx = toolsmod.ToolContext(
        erp=erp, on_event=_emit, images=images,
        previous_draft=previous_draft, attachments=attachments, perm_ctx=eff_perm,
    )

    if plan is None:
        routed_specs = toolsmod.REGISTRY.route(
            text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
            domains=None,
        )
        run_tools = toolsmod.to_agent_tools(routed_specs, tool_ctx)
        sticky = dbmod.CORE_SQL_CHEATSHEET if "sql_query" in {s.name for s in routed_specs} else ""
        t_step = time.time()
        out = agentmod.run_agent(
            text + askmod._compound_hints(text),
            run_tools,
            max_steps=6,
            context_block=base_context,
            on_event=_emit,
            sticky_context=sticky,
            native_tools=native_mode,
        )
        step_ms = int((time.time() - t_step) * 1000)
        if not out.get("ok"):
            return out
        used = [s["tool"] for s in out.get("steps", []) if s.get("tool") and s.get("ok")]
        obs = out.get("observations") or []
        tk = dict(out.get("tokens") or {})
        tk["prompt"] = int(tk.get("prompt") or 0) + int(plan_usage.get("prompt_tokens") or 0)
        tk["completion"] = int(tk.get("completion") or 0) + int(plan_usage.get("completion_tokens") or 0)
        dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events, action_events)
        llm_calls_fast = int((out.get("meta") or {}).get("llm_calls") or 0) + (1 if plan_usage else 0)
        meta = dict(out.get("meta") or {}, omni=True, planner_ms=planner_ms,
                    steps_ms=[step_ms], tools_injected=[len(routed_specs)],
                    llm_calls=llm_calls_fast)
        res = {
            "ok": True,
            "tool": used[0] if len(used) == 1 else "omni_agent",
            "answer": out["answer"],
            "data": obs[0] if len(obs) == 1 else obs,
            "route": "omni",
            "grounded": out.get("grounded"),
            "steps": out.get("steps", []),
            "tokens": tk,
            "meta": meta,
            "drafts": dedup_drafts,
            "actions": dedup_actions,
            "plan": None,
        }
        if dedup_warns:
            res["warnings"] = dedup_warns
        return res

    # 跨域复合任务：Supervisor 分步调度领域子 Agent
    _emit({"type": "plan", "plan": plan})
    all_steps, all_obs, all_grounding_obs, sub_answers = [], [], [], []
    step_facts_map = {}   # step_no -> list[dict]
    step_obs_map = {}     # step_no -> list[obs]
    tot_tokens = {
        "prompt": int(plan_usage.get("prompt_tokens") or 0),
        "completion": int(plan_usage.get("completion_tokens") or 0),
        "estimated": bool(plan_usage.get("estimated")),
    }
    grounded_all = True
    tools_injected_list = []
    steps_ms_list = []
    llm_calls_total = 1 if plan_usage else 0

    for pstep in plan["steps"]:
        step_no = int(pstep.get("step") or (len(steps_ms_list) + 1))
        d = pstep["domain"]
        dprof = DOMAIN_PROFILES.get(d, {"title": d, "domains": [d, "core"], "max_steps": 4, "rules": [], "write_tools": set()})
        step_goal_text = str(pstep.get("goal") or text).strip()

        # B2: 使用改写后的 step.goal 路由，并严格剔除不属于本域的写工具
        raw_specs = toolsmod.REGISTRY.route(
            step_goal_text, perm_ctx=eff_perm, omni_cfg=omni_cfg,
            domains=dprof["domains"],
        )
        specs = _filter_domain_specs(raw_specs, dprof)
        tools_injected_list.append(len(specs))
        run_tools = toolsmod.to_agent_tools(specs, tool_ctx)

        # B2 + B3: 组装专属业务规则 + 按 depends_on 筛选的前序结构化事实（≤1500 字）
        ctx_parts = [base_context] if base_context else []
        rules = dprof.get("rules") or []
        if rules:
            ctx_parts.append("# 你的职责\n" + "\n".join(f"- {r}" for r in rules))

        deps = [int(x) for x in (pstep.get("depends_on") or []) if isinstance(x, int)]
        dep_keys = deps if deps else sorted(step_facts_map.keys())
        prior_facts, prior_obs = [], []
        for dk in dep_keys:
            prior_facts.extend(step_facts_map.get(dk) or [])
            prior_obs.extend(step_obs_map.get(dk) or [])
        facts_block = _format_prior_facts(prior_facts, max_chars=1500)
        if facts_block:
            ctx_parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + facts_block)
        step_ctx = "\n\n".join(ctx_parts)

        sub_goal = (
            f"{step_goal_text}\n"
            f"【职责范围】你当前只负责「{pstep.get('agent') or dprof['title']}」分内工作（领域：{d}）；"
            f"不要越界替其他专员起草或重复查询前序已提供的事实，拿到本域结果或草稿后立即 final 总结。"
        )
        sticky = dbmod.CORE_SQL_CHEATSHEET if "sql_query" in {s.name for s in specs} else ""
        t_step = time.time()
        sub_out = agentmod.run_agent(
            sub_goal,
            run_tools,
            max_steps=int(dprof.get("max_steps") or 4),
            context_block=step_ctx,
            on_event=_emit,
            sticky_context=sticky,
            native_tools=native_mode,
        )
        steps_ms_list.append(int((time.time() - t_step) * 1000))
        if not sub_out.get("ok"):
            continue
        ans = str(sub_out.get("answer") or "").strip()
        sub_steps = sub_out.get("steps") or []
        sub_obs = sub_out.get("observations") or []

        # B3: 记录本步事实与观察；用 prior_obs + sub_obs（含已执行工具错误观察）重算本步数字接地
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
        tk = sub_out.get("tokens") or {}
        tot_tokens["prompt"] += int(tk.get("prompt") or 0)
        tot_tokens["completion"] += int(tk.get("completion") or 0)
        tot_tokens["estimated"] = tot_tokens["estimated"] or bool(tk.get("estimated"))
        llm_calls_total += int((sub_out.get("meta") or {}).get("llm_calls") or len(sub_steps) or 1)

    # B4: 句子级去重 + 整体数字接地复核 + 草稿/Action 去重
    combined = _dedup_sub_answers(sub_answers) if sub_answers else "已完成跨域分析，请核对上方草稿与操作卡片。"
    ungrounded_numbers = []
    if all_obs:
        if not agentmod.numeric_grounded(combined, all_grounding_obs):
            grounded_all = False
            ungrounded_numbers = sorted(agentmod._numbers_in(combined) - agentmod._allow_numbers(all_grounding_obs))
        else:
            grounded_all = True

    dedup_drafts, dedup_actions, dedup_warns = _dedup_drafts_and_actions(draft_events, action_events)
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
            "plan_steps": len(plan["steps"]),
            "plan_source": plan.get("source", ""),
            "planner_ms": planner_ms,
            "steps_ms": steps_ms_list,
            "tools_injected": tools_injected_list,
            "llm_calls": llm_calls_total,
        },
        "drafts": dedup_drafts,
        "actions": dedup_actions,
        "plan": plan,
    }
    if ungrounded_numbers:
        res["ungrounded_numbers"] = ungrounded_numbers
    if dedup_warns:
        res["warnings"] = dedup_warns
    return res
