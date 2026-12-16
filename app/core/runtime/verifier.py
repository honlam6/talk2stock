#!/usr/bin/env python3
"""统一验证网关（Verification Gate）：
1. 零观察编造数字拦截；
2. 未 commit 草稿却宣称“已完成入库/审核/删除”的完成态误导修正；
3. DAG 汇总未接地强制回退已接地摘要。
"""
import re

_WRITE_COMPLETION_CLAIM_RE = re.compile(
    r"(?:已完成|已成功|已经成功|已经帮您|已为您完成|已成功为您)(?:完成|办理)?(?:采购|销售|零售|财务|订单|单据|库存|商品)?(?:入库|出库|审核|反审核|删除|作废|结案|建单|提交|收款|付款|创建|修改|调拨)"
)
_PENDING_QUALIFIER_RE = re.compile(r"草稿|待确认|待人工确认|请核对|确认后|预览")


def _digits_only(text, numbers_in_fn):
    return set(numbers_in_fn(str(text or "")) or set())


def check_zero_obs_fabrication(answer, steps, observations, goal, numbers_in_fn,
                               answer_numbers_in_fn, is_refusal=False, is_clarification=False,
                               context_numbers=None):
    """零工具观察时，回答里的业务数字必须来自用户原话（或系统上下文事实）。

    根因修复：过去「问号结尾」「抱歉/无法」「澄清标记」都能豁免，于是
    「共 999 元，对吗？」「抱歉，共 999 元」带着编造数字原样返回。
    措辞不是事实来源，豁免一律取消（is_refusal/is_clarification 仅保留签名兼容）。
    """
    if observations:
        return True, []
    steps_used = len([s for s in (steps or []) if isinstance(s, dict) and s.get("tool")])
    if steps_used > 0:
        return True, []
    txt = str(answer or "").strip()
    if not txt:
        return True, []
    ans_nums = set(answer_numbers_in_fn(txt) or set())
    goal_nums = _digits_only(goal, numbers_in_fn)
    ctx_nums = set(context_numbers or ())
    extra = sorted(ans_nums - goal_nums - ctx_nums)
    if extra:
        return False, extra[:10]
    return True, []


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


def verify_dag_grounding(combined, grounding_pool, goal, fallback_notes, fallback_steps,
                         numeric_grounded_fn, answer_numbers_in_fn, allow_numbers_fn,
                         numbers_in_fn, fallback_answer_fn,
                         is_clarification=False, is_dag=True):
    """复核最终回答：数字必须可追溯到观察/用户原话/系统上下文，否则回退确定性模板。

    根因修复：过去 `is_clarification`、问号结尾、失败措辞都能让未接地回答原样返回。
    """
    txt = str(combined or "").strip()
    if not txt:
        return txt, True, [], False
    if numeric_grounded_fn(txt, grounding_pool, goal=goal):
        return txt, True, [], False

    missing = sorted(
        set(answer_numbers_in_fn(txt) or set())
        - set(allow_numbers_fn(grounding_pool) or set())
        - set(numbers_in_fn(str(goal or "")) or set())
    )[:10]
    fb = str(fallback_answer_fn(fallback_notes, fallback_steps) or "").strip()
    if fb and numeric_grounded_fn(fb, grounding_pool, goal=goal):
        return fb, False, missing, True
    if is_dag:
        safe_default = "已完成多域协同查询与处理，请核对上方系统返回的真实单据明细与草稿卡片。"
    else:
        safe_default = "已完成查询与处理，请核对上方系统返回的真实数据。"
    return safe_default, False, missing, True


def verify_final_response(answer, goal="", steps=None, observations=None,
                          has_pending_drafts=False, committed=False,
                          is_refusal=False, is_clarification=False,
                          is_dag=False,
                          trace=None, numeric_grounded_fn=None,
                          answer_numbers_in_fn=None, numbers_in_fn=None,
                          allow_numbers_fn=None, fallback_answer_fn=None,
                          fallback_notes=None, trusted_text=False):
    """统一终局验证入口，记录 Trace 并返回 `(safe_answer, info_dict)`。

    `trusted_text=True` 表示这段文本是**系统自己生成的确定性兜底/失败文案**
    （不是模型自由生成），其中的步数等数字不构成编造风险，跳过数字接地；
    写完成态宣称拦截仍然生效。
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
    elif numbers_in_fn is not None and answer_numbers_in_fn is not None:
        z_ok, z_missing = check_zero_obs_fabrication(
            txt, steps, observations, goal, numbers_in_fn, answer_numbers_in_fn,
            is_refusal=is_refusal, is_clarification=is_clarification,
        )
        info["zero_obs_ok"] = z_ok
        if trace is not None:
            trace.record_verification(
                "zero_obs_fabrication", z_ok,
                action="pass" if z_ok else "blocked",
                detail={"missing": z_missing} if z_missing else None,
            )
        if not z_ok:
            info["grounded"] = False
            info["ungrounded_numbers"] = z_missing
            txt = "未能通过工具获取该问题所需的系统数据，请补充具体查询条件后重试。"

    if numeric_grounded_fn is not None and not trusted_text:
        safe_txt, gr_ok, missing, fb_used = verify_dag_grounding(
            txt, observations, goal, fallback_notes or [], steps or [],
            numeric_grounded_fn, answer_numbers_in_fn, allow_numbers_fn,
            numbers_in_fn, fallback_answer_fn,
            is_clarification=is_clarification, is_dag=is_dag,
        )
        info["grounded"] = gr_ok
        info["grounding_fallback"] = fb_used
        if missing:
            info["ungrounded_numbers"] = missing
        if trace is not None:
            trace.record_verification(
                "numeric_grounding", gr_ok,
                action="pass" if gr_ok else "fallback",
                detail={"missing": missing} if missing else None,
            )
        txt = safe_txt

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
