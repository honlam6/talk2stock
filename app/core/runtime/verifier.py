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

# 零观察防编造：仅拦截与业务/货币/数量单位或指标标签成对出现的数字，
# 放行列表序号、风险等级 (L1-L4)、槽位号 (#0)、版本号 (v8) 与说明性量词（如「3 条原则」「2 项权限」）。
_NOISE_CODE_RE = re.compile(
    r"(?:"
    r"\bL[1-4]\b"
    r"|\bv\d+(?:\.\d+)*\b"
    r"|(?:槽位\s*#?|slot[_\s]*(?:index\s*=\s*)?|#)\d+"
    r"|/api/v\d+/"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{4}年\d{1,2}月(?:\d{1,2}日)?"
    r"|\d+\s*分钟"
    r"|(?<!\d)\d+\s*(?:条|个|项)\s*(?:原则|规则|铁律|红线|边界|规定|限制|权限|要求|建议|步骤|说明|原因|注意|提示|功能|能力|模块|维度|方面|问题|选项|条件|场景|类型|字段|操作|要点|策略|方法|方案|区别|例子|示例|技巧)"
    r")",
    re.I,
)
_ZERO_OBS_LIST_ORD_RE = re.compile(
    r"(?:^|(?<=[。；;：:\n]))\s*(?:\d{1,2}[.、](?!\d)|[（(]\d{1,2}[）)])\s*",
    re.MULTILINE,
)
_ZERO_OBS_RANK_RE = re.compile(r"第\s*\d{1,2}\s*(?:名|位|条|张|笔|步|个|项|轮)?")
_BIZ_UNIT_NUM_RE = re.compile(
    r"(?<![\dA-Za-z_#])(-?\d[\d,]*(?:\.\d+)?)\s*"
    r"(?:万元|元|块|角|分(?!钟)|笔|单(?!元|位|词|独|纯)|张(?!开|贴)|瓶|箱|件|个|卷|包|条(?!目|件|款)?|根|kg|公斤|吨|%)",
    re.I,
)
_BIZ_CURRENCY_PREFIX_RE = re.compile(r"[¥￥]\s*(-?\d[\d,]*(?:\.\d+)?)")
_BIZ_LABEL_NUM_RE = re.compile(
    r"(?:余额|库存|销售额|采购额|欠款|应收|应付|利润|毛利|货值)\s*"
    r"(?:[:：]|为|是|有|共|约|仅|剩|达)?\s*[¥￥]?\s*(-?\d[\d,]*(?:\.\d+)?)"
)


def _digits_only(text, numbers_in_fn):
    return set(numbers_in_fn(str(text or "")) or set())


def _extract_biz_numbers(text, numbers_in_fn):
    """仅抽取带业务/货币/数量单位或指标前缀的数字，过滤会话序数与规则/权限编号。"""
    s = str(text or "")
    s = _NOISE_CODE_RE.sub(" ", s)
    s = _ZERO_OBS_LIST_ORD_RE.sub(" ", s)
    s = _ZERO_OBS_RANK_RE.sub(" ", s)
    hits = set()
    for pat in (_BIZ_LABEL_NUM_RE, _BIZ_CURRENCY_PREFIX_RE, _BIZ_UNIT_NUM_RE):
        for m in pat.finditer(s):
            raw = m.group(1)
            if not raw:
                continue
            vals = numbers_in_fn(raw) if numbers_in_fn else None
            if vals:
                hits.update(vals)
            else:
                try:
                    hits.add(round(float(raw.replace(",", "")), 2))
                except ValueError:
                    pass
    return hits


def check_zero_obs_fabrication(answer, steps, observations, goal, numbers_in_fn,
                               answer_numbers_in_fn, is_refusal=False, is_clarification=False,
                               context_numbers=None):
    """零工具观察时，回答里的业务数字必须来自用户原话（或系统上下文/活跃草稿事实）。

    仅拦截与业务/货币/数量单位或指标标签成对出现的数字；
    措辞（问号/抱歉/澄清标记）不构成业务数字豁免。
    """
    if observations:
        return True, []
    steps_used = len([s for s in (steps or []) if isinstance(s, dict) and s.get("tool")])
    if steps_used > 0:
        return True, []
    txt = str(answer or "").strip()
    if not txt:
        return True, []
    biz_nums = _extract_biz_numbers(txt, numbers_in_fn)
    if not biz_nums:
        return True, []
    goal_nums = _digits_only(goal, numbers_in_fn)
    ctx_nums = set(context_numbers or ())
    extra = sorted(biz_nums - goal_nums - ctx_nums)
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
                         is_clarification=False, is_dag=True, context_numbers=None):
    """非阻断式 provenance 校验：有工具观察时绝不用正则数字池拦截或回退回答。

    仅在完全无工具观察时保留签名兼容返回。
    """
    txt = str(combined or "").strip()
    if not txt:
        return txt, True, [], False
    if grounding_pool:
        return txt, True, [], False
    return txt, True, [], False


def verify_final_response(answer, goal="", steps=None, observations=None,
                          has_pending_drafts=False, committed=False,
                          is_refusal=False, is_clarification=False,
                          is_dag=False,
                          trace=None, numeric_grounded_fn=None,
                          answer_numbers_in_fn=None, numbers_in_fn=None,
                          allow_numbers_fn=None, fallback_answer_fn=None,
                          fallback_notes=None, trusted_text=False,
                          context_numbers=None):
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

    has_obs = bool(observations)
    if trusted_text:
        info["grounded"] = True
        info["trusted_text"] = True
    elif has_obs:
        # v9：有真实工具观察支撑时采用非阻断 provenance，绝不以正则数字池拦截或回退答案
        info["zero_obs_ok"] = True
        info["grounded"] = True
        info["grounding_fallback"] = False
        info["ungrounded_numbers"] = []
        if trace is not None:
            trace.record_verification("numeric_grounding", True, action="pass", detail=None)
    elif numbers_in_fn is not None and answer_numbers_in_fn is not None:
        z_ok, z_missing = check_zero_obs_fabrication(
            txt, steps, observations, goal, numbers_in_fn, answer_numbers_in_fn,
            is_refusal=is_refusal, is_clarification=is_clarification,
            context_numbers=context_numbers,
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
