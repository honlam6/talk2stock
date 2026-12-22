#!/usr/bin/env python3
"""统一验证网关（Verification Gate）：
1. 数字接地：FactLedger 逐 claim 校验（不再有「有观察即跳过」「零观察一律兜底」旁路）；
2. 未 commit 草稿却宣称“已完成入库/审核/删除”的完成态误导修正；
3. DAG 汇总统一走同一 claim 网关（不再恒真）。
"""
import re

from .facts import (
    FactLedger,
    build_context_ledger,
    ledger_from_observations,
)

#: 唯一固定安全兜底句（不含任何业务数字）
SAFE_UNGROUNDED_ANSWER = "未能通过工具获取该问题所需的系统数据，请补充具体查询条件后重试。"

_WRITE_COMPLETION_CLAIM_RE = re.compile(
    r"(?:已完成|已成功|已经成功|已经帮您|已为您完成|已成功为您)(?:完成|办理)?(?:采购|销售|零售|财务|订单|单据|库存|商品)?(?:入库|出库|审核|反审核|删除|作废|结案|建单|提交|收款|付款|创建|修改|调拨)"
)
_PENDING_QUALIFIER_RE = re.compile(r"草稿|待确认|待人工确认|请核对|确认后|预览")


def check_zero_obs_fabrication(answer, steps, observations, goal, numbers_in_fn,
                               answer_numbers_in_fn, is_refusal=False, is_clarification=False,
                               context_numbers=None):
    """回答里的每个业务数字都必须能回溯到观察/失败步骤/上下文/用户原话/算式事实。

    不再按「是否 observations 非空」「是否有工具步骤」放行；措辞（问号/抱歉/澄清标记）
    也不构成豁免。返回 `(ok: bool, missing_sorted: list[float])`。
    """
    txt = str(answer or "").strip()
    if not txt:
        return True, []
    ctx = build_context_ledger(goal=str(goal or ""), context_numbers=context_numbers)
    ledger = ledger_from_observations(
        observations, failed_steps=steps, goal=str(goal or ""), context_ledger=ctx,
    )
    report = ledger.claim_check(
        txt, numbers_in_fn=numbers_in_fn, answer_numbers_in_fn=answer_numbers_in_fn,
    )
    if report.ok:
        return True, []
    return False, list(report.ungrounded[:10])


def guard_write_completion_claim(answer, has_pending_drafts=False, committed=False):
    """存在未确认草稿且尚未 commit 时，拦截误导性的完成态宣称。

    返回 `(rewritten_answer: str, triggered: bool)`。
    """
    txt = str(answer or "").strip()
    if not txt or not has_pending_drafts or committed:
        return txt, False
    if _WRITE_COMPLETION_CLAIM_RE.search(txt) and not _PENDING_QUALIFIER_RE.search(txt):
        safe = "【草稿待人工确认，尚未写入 ERP 系统】" + txt
        return safe, True
    return txt, False


def _build_verification_ledger(goal="", steps=None, observations=None,
                               context_ledger=None, explicit_facts=None,
                               context_numbers=None):
    if isinstance(context_ledger, FactLedger):
        base = context_ledger
    else:
        base = build_context_ledger(
            goal=str(goal or ""), explicit_facts=explicit_facts,
            context_numbers=context_numbers,
        )
    ledger = ledger_from_observations(
        observations,
        failed_steps=(steps if steps is not None else None),
        goal=str(goal or ""),
        context_ledger=base,
        explicit_facts=explicit_facts,
    )
    if context_numbers is not None:
        ledger.add_context(context_numbers, source="context", trusted=True)
    ledger.derive_all()
    return ledger


def verify_answer(answer, *, goal="", steps=None, observations=None,
                  context_ledger=None, explicit_facts=None, context_numbers=None,
                  is_clarification=False, is_refusal=False,
                  trusted_text=False, fallback_answer_fn=None,
                  fallback_notes=None, fallback_steps=None,
                  has_pending_drafts=False, committed=False, trace=None,
                  numbers_in_fn=None, answer_numbers_in_fn=None):
    """统一终局 claim 网关：任何未接地业务数字都回退为已验证兜底或固定安全句。

    返回 `(safe_answer, info)`；`info["grounded"]` 始终反映**模型原回答**是否通过接地。
    `trusted_text=True` 只跳过固定系统安全/失败句的数字校验；写完成态拦截仍独立生效。
    """
    txt = str(answer or "")
    info = {
        "zero_obs_ok": True,
        "write_claim_rewritten": False,
        "grounding_fallback": False,
        "grounded": True,
        "ungrounded_numbers": [],
    }

    if trusted_text:
        info["grounded"] = True
        info["trusted_text"] = True
    else:
        ledger = _build_verification_ledger(
            goal=goal, steps=steps, observations=observations,
            context_ledger=context_ledger, explicit_facts=explicit_facts,
            context_numbers=context_numbers,
        )
        report = ledger.claim_check(
            txt, numbers_in_fn=numbers_in_fn, answer_numbers_in_fn=answer_numbers_in_fn,
        )
        info["zero_obs_ok"] = bool(report.ok)
        if report.ok:
            info["grounded"] = True
            if trace is not None:
                trace.record_verification("numeric_grounding", True, action="pass", detail=None)
                if not observations:
                    trace.record_verification("zero_obs_fabrication", True, action="pass", detail=None)
        else:
            info["grounded"] = False
            info["zero_obs_ok"] = False
            info["ungrounded_numbers"] = list(report.ungrounded)
            if trace is not None:
                trace.record_verification(
                    "numeric_grounding", False, action="blocked",
                    detail={"ungrounded_numbers": list(report.ungrounded)},
                )
                if not observations:
                    trace.record_verification(
                        "zero_obs_fabrication", False, action="blocked",
                        detail={"missing": list(report.ungrounded)},
                    )
            candidate = None
            if fallback_answer_fn is not None:
                f_steps = fallback_steps if fallback_steps is not None else (steps or [])
                f_notes = list(fallback_notes or [])
                try:
                    candidate = fallback_answer_fn(f_notes, f_steps, ledger=ledger)
                except TypeError:
                    try:
                        candidate = fallback_answer_fn(f_notes, f_steps)
                    except Exception:
                        candidate = None
                except Exception:
                    candidate = None
                candidate = str(candidate or "").strip()
            if candidate:
                cand_report = ledger.claim_check(
                    candidate, numbers_in_fn=numbers_in_fn,
                    answer_numbers_in_fn=answer_numbers_in_fn,
                )
                if cand_report.ok:
                    txt = candidate
                else:
                    txt = SAFE_UNGROUNDED_ANSWER
            else:
                txt = SAFE_UNGROUNDED_ANSWER
            info["grounding_fallback"] = True

    txt2, rewritten = guard_write_completion_claim(
        txt, has_pending_drafts=has_pending_drafts, committed=committed,
    )
    info["write_claim_rewritten"] = rewritten
    if has_pending_drafts and trace is not None:
        trace.record_verification(
            "write_completion_claim", not rewritten,
            action="rewritten" if rewritten else "pass",
        )
    return txt2, info


def verify_dag_grounding(combined, grounding_pool, goal, fallback_notes, fallback_steps,
                         numeric_grounded_fn, answer_numbers_in_fn, allow_numbers_fn,
                         numbers_in_fn, fallback_answer_fn,
                         is_clarification=False, is_dag=True, context_numbers=None):
    """DAG 汇总接地薄包装：委托统一 `verify_answer`（不再恒真）。"""
    safe, info = verify_answer(
        combined,
        goal=str(goal or ""),
        steps=fallback_steps,
        observations=grounding_pool,
        context_numbers=context_numbers,
        is_clarification=is_clarification,
        fallback_answer_fn=fallback_answer_fn,
        fallback_notes=fallback_notes,
        fallback_steps=fallback_steps,
        numbers_in_fn=numbers_in_fn,
        answer_numbers_in_fn=answer_numbers_in_fn,
    )
    return (
        safe,
        bool(info.get("grounded")),
        list(info.get("ungrounded_numbers") or []),
        bool(info.get("grounding_fallback")),
    )


def verify_final_response(answer, goal="", steps=None, observations=None,
                          has_pending_drafts=False, committed=False,
                          is_refusal=False, is_clarification=False,
                          is_dag=False,
                          trace=None, numeric_grounded_fn=None,
                          answer_numbers_in_fn=None, numbers_in_fn=None,
                          allow_numbers_fn=None, fallback_answer_fn=None,
                          fallback_notes=None, trusted_text=False,
                          context_numbers=None,
                          context_ledger=None, explicit_facts=None,
                          fallback_steps=None):
    """统一终局验证入口，记录 Trace 并返回 `(safe_answer, info_dict)`。

    `numeric_grounded_fn`/`allow_numbers_fn` 仅为兼容既有调用签名保留，不作为绕过路径。
    `trusted_text=True` 表示固定系统安全/失败文案（不是模型自由生成）；写完成态拦截仍生效。
    """
    return verify_answer(
        answer,
        goal=str(goal or ""),
        steps=steps,
        observations=observations,
        context_ledger=context_ledger,
        explicit_facts=explicit_facts,
        context_numbers=context_numbers,
        is_clarification=is_clarification,
        is_refusal=is_refusal,
        trusted_text=trusted_text,
        fallback_answer_fn=fallback_answer_fn,
        fallback_notes=fallback_notes,
        fallback_steps=fallback_steps,
        has_pending_drafts=has_pending_drafts,
        committed=committed,
        trace=trace,
        numbers_in_fn=numbers_in_fn,
        answer_numbers_in_fn=answer_numbers_in_fn,
    )


__all__ = [
    "SAFE_UNGROUNDED_ANSWER",
    "check_zero_obs_fabrication",
    "guard_write_completion_claim",
    "verify_answer",
    "verify_dag_grounding",
    "verify_final_response",
]
