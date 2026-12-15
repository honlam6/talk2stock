#!/usr/bin/env python3
"""Omni v6 合并式 Router/DAG Planner（WP-4 / M1）。

- 单次 LLM 调用同时完成路由与 DAG 拆分：`decision_max_tokens=1200`，
  `purpose="omni_plan"` 触发 WP-3 的 30s 总墙钟超时（不再起 120s 挂死线程）；
- 强校验 steps 1..4、连续编号、域白名单、只读域禁写、depends_on 只能引用前序步骤；
- 失败/超时/非法 JSON 回落到 router.plan_task 的固定拓扑排序（读域恒在写域前）。
"""
import json
import re

from .. import config as cfgmod
from .. import llm as llmmod
from .profiles import DOMAIN_PROFILES

ALLOWED_DOMAINS = {
    "purchase", "sales", "inventory", "finance", "master",
    "report", "workflow", "analytics", "system",
}
READ_ONLY_DOMAINS = {"report", "analytics", "system"}
MULTI_CONJUNCTION_RE = re.compile(r"先|再|然后|并且|同时|之后|并|后向|后再|后生成|后下")

PLANNER_PROMPT = """你是 ERP 合并式 Router + DAG Planner。一次调用同时完成业务域路由与任务拆分。
可用业务域：purchase(采购单据与供应商采购分析/起草) sales(销售零售单据与客户销售分析/起草) inventory(库存与仓储作业) finance(资金账户与收付款对账/起草) master(主数据档案维护与查询) report(综合经营汇总/官方报表/最近单据) workflow(单据审核/反审核/结案/作废) analytics(仅限用户明确要求自定义SQL或跨表自由统计) system(账号权限/系统审计日志/站内消息/操作文档)
各域只读工具目录（由工具注册表自动生成）：
{domain_catalog}
规则：
1. 按业务职责拆分：单域问题返回 1 步；涉及多个业务域或“先查后写”的复合请求拆成 2-4 步（读步在写步前）。“提示域”由系统规则预识别，优先保留；若请求确属多个业务域协同，请按职责分别指派，不要将明确跨职责的读写步骤揉成单步，也不要把常规业务查询派给 analytics。
2. 客户/供应商对账单属于 finance（财务域）；销售欠款/销售订单/零售查询属于 sales（销售域）；先查后写的跨业务职责请求按顺序拆为读步+写步，不要合并成单步。
3. 每步 goal 只写该域要做的那一部分，改写成独立完整的指令，不要复制整句原话（4-200 字）。
4. 每步必须给 mode: "read"（只读查询）或 "write"（起草/修改/审核/作废/主数据变更）；report/analytics/system 只能是 read。
5. 写操作只能出现在其所属域的那一步；后一步依赖前一步结果时，depends_on 写前序 step 编号，needs 写需要的事实。
6. 若写步骤带条件（如“库存低于 10 瓶才补货”），在 optional_condition 填条件原文，否则留空字符串。
7. 最多 4 步，depends_on 只能引用小于当前 step 的正整数，天然无环。
8. 若请求完全超出 ERP 进销存业务能力范围（如查天气、写诗、股票、外部发邮件/发微信等），不要强行塞进业务域，直接输出：{{"mode":"out_of_scope","reason":"超出ERP业务范围"}}；系统身份/操作帮助咨询（如“你是谁”“怎么用”）归 system。
9. 若提供了「最近对话上下文」，且当前请求存在指代或省略（如“那另一个呢”“把第一张审核了”“换成微信账户”“再导出成Excel”），必须结合上下文在每步 goal 中补全具体商品/单号/往来单位，绝不误判为 out_of_scope。
10. 先看上面的「各域只读工具目录」再决定是否拆分：如果单一业务域的只读工具已覆盖全部查询需求（例如 inventory 域同时拥有 low_stock、stock_value、procurement_suggest，可直接一步完成「低库存/负库存排查 + 当前库存总货值 + 结合近30天销量计算建议补货量」），优先合并为单步 read，不要拆成多个只读子步骤互相割裂；纯补货建议（不涉及库存货值）派给 purchase 或 inventory 单步 read。绝不要把“近30天销量补货”派给 sales 去逐商品查单据，也不要让子 Agent 手工算建议补货量。
11. 无真实数据依赖的只读步骤 depends_on 必须留空（系统会并行执行）；只有后一步确实需要前一步返回的事实时才填写 depends_on。
只输出 JSON：
{{"steps":[{{"step":1,"domain":"inventory","mode":"read","goal":"...","depends_on":[],"needs":[],"expected_kind":"","optional_condition":""}}]}}
提示域（若有）：{hint_domains}{history_block}
用户请求：{text}"""


def _strip_json(raw):
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    if not s.startswith("{"):
        m = re.search(r"\{.*\}", s, re.S)
        if m:
            s = m.group(0)
    return json.loads(s)


def _norm_domain(dom):
    d = str(dom or "").strip().lower()
    return "sales" if d == "retail" else d


def infer_step_mode(domain, goal):
    """兼容旧计划缺失 mode：按域与目标语义推导 read/write（避免跨域词污染）。"""
    dom = _norm_domain(domain)
    if dom in READ_ONLY_DOMAINS:
        return "read"
    g = str(goal or "")
    if re.search(r"查询|查看|查一下|看看|列出|有哪些|多少|统计|报表|明细|待审核单据列表|列表", g):
        # 明确只读列表/查询语境优先 read
        if not re.search(r"起草|生成.{0,8}(?:草稿|单)|新建|创建|新增|修改|反审核|强制结案|结案|作废|停用|启用|调拨|盘点|组装|拆卸|下.{0,6}订单", g):
            return "read"
    write_patterns = {
        "purchase": r"起草|生成.{0,8}(?:采购订单|采购单|请购单)|新建.{0,6}采购|下.{0,6}采购订单|采购订单.{0,6}(?:100|\d)|采购入库|采购退货",
        "sales": r"起草|生成.{0,8}(?:销售单|销售订单|销售出库|零售单)|新建.{0,6}销售|开.{0,4}销售单|销售退货|零售退货|卖给",
        "inventory": r"调拨|组装|拆卸|盘点|起草.{0,8}(?:调拨|组装|盘点)|生成.{0,8}(?:调拨|组装|盘点)",
        "finance": r"起草|生成.{0,8}(?:收款单|付款单|转账单|财务单)|收款单|付款单|转账|预付款|核销|收入单|支出单",
        "master": r"新建|创建|修改|停用|启用|更新|建档",
        "workflow": r"起草|审核(?!.*列表)|反审核|结案|作废|删单|改单|修改.*(?:单|审核)",
    }
    rx = write_patterns.get(dom)
    if rx and re.search(rx, g):
        return "write"
    return "read"


def infer_optional_condition(text):
    """从自然语言中提取条件性写步骤开关（用于阴性分支不误起草）。"""
    t = str(text or "")
    m = re.search(r"(?:仅当|只有当|如果|若|当)([^，。；;\n]{2,40}?)(?:才|则|就)", t)
    if m:
        return "仅当" + m.group(1).strip() + "时执行"
    m = re.search(r"库存(?:低于|小于|不足)\s*\d+(?:\.\d+)?[^，。；;\n]{0,12}?(?:才|再)", t)
    if m:
        return "仅当" + m.group(0).rstrip("才再") + "时执行"
    return ""


def validate_plan(plan):
    """校验规划器输出，返回 (ok: bool, errs: list[str])。"""
    errs = []
    if not isinstance(plan, dict):
        return False, ["计划必须是 JSON 对象"]
    top_mode = str(plan.get("mode") or "").strip().lower()
    if top_mode in ("out_of_scope", "clarify"):
        return True, []
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        return False, ["steps 不能为空且必须是列表"]
    if len(steps) > 4:
        return False, [f"steps 最多 4 步，当前 {len(steps)} 步"]

    for idx, st in enumerate(steps, 1):
        if not isinstance(st, dict):
            errs.append(f"第 {idx} 步必须是对象")
            continue
        step_no = st.get("step")
        if step_no != idx:
            errs.append(f"第 {idx} 步编号必须为 {idx}，当前为 {step_no}")
        dom = _norm_domain(st.get("domain"))
        if dom not in ALLOWED_DOMAINS:
            errs.append(f"第 {idx} 步业务域不在白名单内：{dom}")
        mode = st.get("mode")
        if mode is not None:
            mode_s = str(mode).strip().lower()
            if mode_s not in ("read", "write"):
                errs.append(f"第 {idx} 步 mode 必须为 read 或 write：{mode}")
            elif dom in READ_ONLY_DOMAINS and mode_s == "write":
                errs.append(f"第 {idx} 步只读域 {dom} 不允许 write 模式")
        goal = str(st.get("goal") or "").strip()
        if len(goal) < 4 or len(goal) > 200:
            errs.append(f"第 {idx} 步 goal 长度必须在 4-200 字之间（当前 {len(goal)}）")
        deps = st.get("depends_on", [])
        if deps is None:
            deps = []
        if not isinstance(deps, list):
            errs.append(f"第 {idx} 步 depends_on 必须是列表")
        else:
            for d in deps:
                if not isinstance(d, int) or isinstance(d, bool) or d < 1 or d >= idx:
                    errs.append(f"第 {idx} 步 depends_on 只能引用小于 {idx} 的正整数步骤编号：{d}")
        needs = st.get("needs", [])
        if needs is not None and not isinstance(needs, list):
            errs.append(f"第 {idx} 步 needs 必须是列表")
        oc = st.get("optional_condition", "")
        if oc is not None and not isinstance(oc, str):
            errs.append(f"第 {idx} 步 optional_condition 必须是字符串")
        ek = st.get("expected_kind", "")
        if ek is not None and not isinstance(ek, str):
            errs.append(f"第 {idx} 步 expected_kind 必须是字符串")

    return (len(errs) == 0), errs


def normalize_plan(plan, source="llm"):
    """将通过 validate_plan 的计划规范化为 run_omni_ask 消费格式。"""
    top_mode = str((plan or {}).get("mode") or "").strip().lower()
    if top_mode == "out_of_scope":
        return {
            "mode": "out_of_scope",
            "reason": str((plan or {}).get("reason") or "请求超出 ERP 业务能力范围").strip(),
            "multi_domain": False,
            "domains": [],
            "steps": [],
            "source": source,
        }
    if top_mode == "clarify":
        return {
            "mode": "clarify",
            "question": str((plan or {}).get("question") or (plan or {}).get("reason") or "请补充具体业务信息").strip(),
            "multi_domain": False,
            "domains": [],
            "steps": [],
            "source": source,
        }
    steps_out = []
    domains = []
    for idx, st in enumerate(plan.get("steps") or [], 1):
        dom = _norm_domain(st.get("domain"))
        prof = DOMAIN_PROFILES.get(dom, {"title": dom})
        if dom not in domains:
            domains.append(dom)
        goal = str(st.get("goal") or "").strip()
        mode = st.get("mode")
        mode = str(mode).strip().lower() if mode is not None else infer_step_mode(dom, goal)
        if mode not in ("read", "write"):
            mode = infer_step_mode(dom, goal)
        if dom in READ_ONLY_DOMAINS:
            mode = "read"
        steps_out.append({
            "step": idx,
            "domain": dom,
            "agent": str(st.get("agent") or prof.get("title") or dom),
            "mode": mode,
            "goal": goal,
            "depends_on": [int(x) for x in (st.get("depends_on") or [])],
            "needs": [str(x) for x in (st.get("needs") or []) if str(x).strip()],
            "expected_kind": str(st.get("expected_kind") or "").strip(),
            "optional_condition": str(st.get("optional_condition") or "").strip(),
        })
    return {
        "multi_domain": len(steps_out) > 1,
        "domains": domains,
        "steps": steps_out,
        "source": source,
    }


def _coerce_single_plan(obj, text):
    """兼容合并式 Router 可能直接返回 {"mode":"single","domain":...,"goal":...}。"""
    if not isinstance(obj, dict) or obj.get("steps"):
        return obj
    dom = _norm_domain(obj.get("domain"))
    mode = str(obj.get("mode") or "").strip().lower()
    if dom in ALLOWED_DOMAINS and mode in ("single", "analytics", "revision", "dag"):
        return {
            "steps": [{
                "step": 1,
                "domain": dom,
                "mode": str(obj.get("step_mode") or ("read" if dom in READ_ONLY_DOMAINS else "read")),
                "goal": str(obj.get("goal") or text or "处理当前业务请求").strip()[:200],
                "depends_on": [],
                "needs": [],
                "expected_kind": "",
                "optional_condition": "",
            }]
        }
    return obj


def _compact_history_block(history):
    """把最近 4 条会话压缩成紧凑上下文块，帮助 Router/Planner 准确理解多轮追问与指代。"""
    if not isinstance(history, list) or not history:
        return ""
    lines = []
    for m in history[-4:]:
        if not isinstance(m, dict):
            continue
        role = "用户" if m.get("role") == "user" else "助手"
        content = re.sub(r"\s+", " ", str(m.get("content") or "").strip())
        if content:
            lines.append(f"- {role}：{content[:120]}")
    if not lines:
        return ""
    return "\n最近对话上下文（用于理解追问与指代）：\n" + "\n".join(lines)


_CAPABILITY_CATALOG = None


def _capability_catalog():
    """工具能力目录惰性缓存（注册表加载后不变）。"""
    global _CAPABILITY_CATALOG
    if _CAPABILITY_CATALOG is None:
        try:
            from .. import tools as toolsmod
            _CAPABILITY_CATALOG = toolsmod.capability_catalog()
        except Exception:
            _CAPABILITY_CATALOG = ""
    return _CAPABILITY_CATALOG


def plan_with_llm(text, prof, collect=None, timeout=30, omni_cfg=None, hint_domains=None, history=None):
    """合并式单次 LLM Router/DAG Planner 调用。

    - `decision_max_tokens=1200`；
    - `purpose="omni_plan"` + 档案 `wall_timeout=30` 由 WP-3 llm 层强制 socket 关闭，
      不再创建额外线程池（消除线程泄漏）。
    """
    if not prof:
        return None
    hints = [str(x).strip() for x in (hint_domains or []) if str(x).strip()]
    prompt = PLANNER_PROMPT.format(
        text=str(text or "").strip(),
        hint_domains="、".join(hints) if hints else "（无）",
        domain_catalog=_capability_catalog(),
        history_block=_compact_history_block(history),
    )
    messages = [{"role": "user", "content": prompt}]
    oc = omni_cfg if isinstance(omni_cfg, dict) else cfgmod.omni_config()
    eff = str(oc.get("planner_reasoning_effort") or "minimal").strip() or "minimal"
    try:
        mt = int(oc.get("planner_max_tokens") or 0) or 1200
    except (TypeError, ValueError):
        mt = 1200
    wall_t = max(5, min(30, int(timeout or 30)))
    call_prof = dict(prof, temperature=0, wall_timeout=wall_t)
    try:
        raw = llmmod._chat(
            call_prof, messages, force_json=True, purpose="omni_plan",
            collect=collect, reasoning_effort=eff, decision_max_tokens=mt,
        )
        if isinstance(raw, tuple):
            raw = raw[0]
        obj = _strip_json(raw)
        obj = _coerce_single_plan(obj, text)
        ok, _errs = validate_plan(obj)
        if not ok:
            return None
        return normalize_plan(obj, source="llm")
    except Exception:
        return None


def make_plan(text, prof, cfg, detect_fn=None, fallback_fn=None, usage_out=None, hint_out=None):
    """v5 兼容规划入口（run_omni_ask 已改走 router.route_request，保留供旧回归/工具调用）。"""
    from . import router as routermode

    if getattr(routermode, "L4_DENY_RE", None) and routermode.L4_DENY_RE.search(str(text or "")):
        return None
    _detect = detect_fn or routermode.detect_domains
    _fallback = fallback_fn or routermode.plan_task

    doms = list(_detect(text) or [])
    dedup = []
    for d in doms:
        k = _norm_domain(d)
        if k not in dedup:
            dedup.append(k)

    planner_mode = str((cfg or {}).get("planner") or "llm").strip().lower()
    has_conj = bool(MULTI_CONJUNCTION_RE.search(str(text or "")))

    if planner_mode == "keyword":
        pl = _fallback(text, doms)
        if pl is not None:
            pl = dict(pl, source="keyword")
        return pl

    if len(dedup) <= 1 and not has_conj:
        return None

    pl = plan_with_llm(text, prof, collect=usage_out, omni_cfg=cfg)
    if pl is None:
        fb = _fallback(text, doms)
        if fb is not None:
            fb = dict(fb, source="keyword_fallback")
        return fb

    if len(pl["steps"]) == 1:
        if isinstance(hint_out, dict):
            hint_out["domain"] = pl["steps"][0]["domain"]
        return None
    return pl
