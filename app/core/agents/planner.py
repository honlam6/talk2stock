#!/usr/bin/env python3
"""Omni 任务规划器：模型规划 + 规则校验 + 关键词兜底（B1）。"""
import concurrent.futures
import contextvars
import json
import re

from .. import llm as llmmod
from .profiles import DOMAIN_PROFILES

ALLOWED_DOMAINS = {"purchase", "sales", "inventory", "finance", "master", "report", "workflow"}
MULTI_CONJUNCTION_RE = re.compile(r"先|再|然后|并且|同时|之后|并|后向|后再|后生成|后下")

PLANNER_PROMPT = """你是 ERP 任务规划器。把用户请求拆成按业务域执行的步骤。
可用业务域：purchase(采购) sales(销售/零售) inventory(仓储) finance(财务) master(主数据) report(报表) workflow(审核/结案/作废)
规则：
1. 只拆真正需要的域；单一业务域的请求返回 1 步；涉及跨两个不同业务域的复合请求（如查销售欠款+生成财务收款单、查仓储库存+下采购订单、查经营报表+审核单据）必须按域拆成多步。
2. 每步 goal 只写该域要做的那一部分，改写成独立完整的指令，不要复制整句原话。
3. 写操作（起草单据/收付款/审核/作废）只能出现在其所属域的那一步。
4. 后一步需要前一步结果时，在 depends_on 写前序 step 编号，在 needs 写需要的事实（如"永辉超市应收金额"）。
5. 最多 4 步。
只输出 JSON：{{"steps":[{{"step":1,"domain":"finance","goal":"...","depends_on":[],"needs":[]}}]}}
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


def validate_plan(plan):
    """校验规划器输出的计划结构，返回 (ok: bool, errs: list[str])。"""
    errs = []
    if not isinstance(plan, dict):
        return False, ["计划必须是 JSON 对象"]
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
        dom = str(st.get("domain") or "").strip().lower()
        if dom == "retail":
            dom = "sales"
        if dom not in ALLOWED_DOMAINS:
            errs.append(f"第 {idx} 步业务域不在白名单内：{dom}")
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

    return (len(errs) == 0), errs


def normalize_plan(plan, source="llm"):
    """将通过 validate_plan 的计划规范化为 run_omni_ask 消费格式。"""
    steps_out = []
    domains = []
    for idx, st in enumerate(plan.get("steps") or [], 1):
        dom = str(st.get("domain") or "").strip().lower()
        if dom == "retail":
            dom = "sales"
        prof = DOMAIN_PROFILES.get(dom, {"title": dom})
        if dom not in domains:
            domains.append(dom)
        steps_out.append({
            "step": idx,
            "domain": dom,
            "agent": str(st.get("agent") or prof["title"]),
            "goal": str(st.get("goal") or "").strip(),
            "depends_on": [int(x) for x in (st.get("depends_on") or [])],
            "needs": [str(x) for x in (st.get("needs") or []) if str(x).strip()],
        })
    return {
        "multi_domain": len(steps_out) > 1,
        "domains": domains,
        "steps": steps_out,
        "source": source,
    }


def plan_with_llm(text, prof, collect=None, timeout=20):
    """调用模型生成任务计划；超时、异常或非法 JSON 返回 None。"""
    if not prof:
        return None
    messages = [{"role": "user", "content": PLANNER_PROMPT.format(text=str(text or "").strip())}]
    call_prof = dict(prof, temperature=0)

    def _invoke():
        return llmmod._chat(
            call_prof, messages, force_json=True, purpose="omni_plan",
            collect=collect, reasoning_effort="low", decision_max_tokens=400,
        )

    try:
        ctx = contextvars.copy_context()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(ctx.run, _invoke)
        try:
            raw = fut.result(timeout=timeout)
        finally:
            pool.shutdown(wait=False)
        if isinstance(raw, tuple):
            raw = raw[0]
        obj = _strip_json(raw)
        ok, _errs = validate_plan(obj)
        if not ok:
            return None
        return normalize_plan(obj, source="llm")
    except Exception:
        return None


def make_plan(text, prof, cfg, detect_fn=None, fallback_fn=None, usage_out=None, hint_out=None):
    """统一规划入口：
    1. planner=='keyword' 或 单域且无连接词 → 不调用模型；
    2. 否则调用 plan_with_llm，失败则回落到 fallback_fn（标记 source='keyword_fallback'）；
    3. 若模型给出 1 步计划 → 返回 None 走快路径，并把该步 domain 写入 hint_out['domain']。
    """
    from . import L4_DENY_RE, detect_domains, plan_task

    if L4_DENY_RE.search(str(text or "")):
        return None
    _detect = detect_fn or detect_domains
    _fallback = fallback_fn or plan_task

    doms = list(_detect(text) or [])
    dedup = []
    for d in doms:
        k = "sales" if d == "retail" else d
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

    pl = plan_with_llm(text, prof, collect=usage_out)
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
