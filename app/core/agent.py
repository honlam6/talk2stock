#!/usr/bin/env python3
"""手写 agent 运行时：协议受限网关上的 function-calling 循环。

为什么不用 OpenAI function-calling：自建网关/推理端点协议支持参差（丢 system
角色、不认 tools 参数），这里在应用层用「严格 JSON 动作 + observation 回喂」实现
同等循环——每一步可审计（trace）、可预算（步数 + token 双约束）、可回放。

循环：
    goal → [ LLM 决策 {thought, tool, args} → 执行工具 → observation 回喂 ] × N
         → LLM {final} → 数字接地校验 → 回答

不变量：
- final 里出现的每个数字都必须来自某步 observation（grounded），否则退回
  各工具模板句拼接——回答永远可追溯到 ERP 真实数据，与 /ask 的既有承诺一致。
- 预算（max_steps / max_tokens）耗尽时给模型一次「只准作答」的收尾机会，
  不再执行任何工具；收尾也失败则用模板句兜底，绝不空手而归。
"""
import json
import re
import time

from . import config as cfgmod
from .prompts import V8_JSON_SYSTEM, V8_NATIVE_SYSTEM, V8_JSON_PROTOCOL
from . import llm as llmmod
from .runtime import (
    SAFE_UNGROUNDED_ANSWER,
    TOOL_CIRCUIT_BREAKER,
    CancelToken,
    ExecutionBudget,
    FactLedger,
    LoopDetector,
    UsageLedger,
    build_context_ledger,
    cancel_current,
    check_zero_obs_fabrication,
    current_cancel_token,
    current_usage_ledger,
    execute_readonly_parallel,
    execute_tool_with_guard,
    is_cancelled,
    ledger_from_observations,
    reset_cancel_token,
    reset_usage_ledger,
    set_cancel_token,
    set_usage_ledger,
    verify_answer,
)
from .runtime import facts as _facts

OBS_MAX_CHARS = 6000   # 单步观察喂回 prompt 的上限（token 预算；trace 里存全量）
DEFAULT_MAX_STEPS = 8   # 给足多工具并行/串行查证与自纠余量，避免复杂查询中途耗尽步数
# token 预算只是防失控保险丝，步数预算才是主约束——必须放宽到容得下
# 网关侧固定注入（实测 custom 模式每请求 ~8.5K 人格前缀，6000 会让第一步就熔断）
DEFAULT_MAX_TOKENS = 40000
# 决策输出基线封顶：llm._base_payload 会按推理档位自动拉高到 2400/2800/6144，保持 2000 兼顾单测契约。
DEFAULT_AGENT_MAX_TOKENS = 2000

LOOP_PROMPT = """你是 Talk2Stock 的统一业务 Agent，负责理解用户意图、规划行动、调用工具、检查观察并完成任务。

# 工作方式
1. 先判断用户想做什么：查数据、起草新单、修正当前草稿、理解系统操作，或请求修改已有数据。
2. 需要事实时调用工具，不要猜测；工具返回错误、候选、缺项或不完整结果时，把它作为下一步输入并修正计划。
3. 每轮只做一个动作，观察足够后立即收尾；不要为了显得智能而继续调用。
4. 当前会话可能包含一张尚未写入的草稿。用户说「改成」「还是那家」「再补一行」时，默认在草稿上修正；
   用户明确要求修改、删除、作废 ERP 已有数据时，说明本入口只支持新建草稿。

# 工具目录（每轮只能调用一个）
{tool_catalog}

# 已完成的步骤（观察是工具返回的真实数据）
{history}

# 输出格式（严格 JSON，每轮恰好一个动作）
继续调用工具：{{"thought":"简短中文说明为什么调这个工具","tool":"工具名","args":{{...}}}}
任务完成：{{"thought":"...","final":"给用户的中文最终回答"}}

# 规则
0. 工具目录里的专用工具能用就用（更快更准，结果已按业务口径算好）；
   只有专用工具覆盖不了的问题（清单/明细/排名/时间区间的自由组合）才用
   sql_query 直接查业务表（表结构见上下文）。不要在无关工具上反复试探。
1. 最多 {max_steps} 轮工具调用，先想清楚一共需要哪几个数据，再按顺序调用。
1a. 用户问题常包含多个子问题：每个子问题都必须有对应的工具观察支撑，全部查完
    才允许 final；只查了一部分就作答、或声称"没有记录"而实际没查，都是不允许的。
2. final 里的每个业务数字和名称都必须基于上面某步的观察 JSON，禁止凭空编造。
   但允许基于观察做确定性汇总/差值/计数（如条目数、缺口=安全线-当前库存、分项合计）；
   procurement_suggest 返回的建议采购量是算法算出的观察值，可以直接引用并解释依据。
3. final 先直接回答问题，再给关键数字（带单位）；涉及多商品或多维度数据时可用分点清晰呈现。
4. 观察里没有的信息可以再调工具；确实查不到就明说「系统里没有记录」。
   观察已经足够回答（候选名单、无结果、单条数据）就立即 final——不要换工具
   反复试探，一步查到就一步答。
4a. 观察里带 candidates（同名多档案）时，必须把候选列给用户请其说明规格，
    不得用 SQL 把各档案数量合并成一个总数代替用户选择。recent_bills 只返回
    最近几张、不代表全量：问单据总数用 sql_query 的 COUNT(*)。
4b. stock_query 的观察带 initial / in_sum / out_sum（期初、累计入库、累计出库）。
    问「进了多少货 / 出入库多少 / 怎么没进货」时必须引用这三项；initial>0 说明
    是期初建账，不能因为采购单数为 0 就说「没有进货记录」。
4c. query_bills 里 sale_amount / buy_amount / return_amount / net_amount 是分开的：
    问「一共买了/卖了多少钱」要区分正常单与退货单，或直接给净额；不得把退货单当正常采购/销售累加。
4d. today_stats / month_stats 的 return_n / return_amt（以及 sell_return_n / buy_return_n）是退货单数与金额。
    要说「没有退货」必须先看这个字段；只查了销售单就断言「没有退货记录」是不允许的。
5. 工具名和 args 的键必须与工具目录完全一致。
6. sql_query 只写单条 SELECT：软删除表加 delete_flag='0'，已审核单据加 status IN ('1','2','3')，大表带 LIMIT。
   业务表结构已经写在你的上下文里——直接写业务表的 SQL，不要查询
   information_schema（会被拒绝），也不要用 db_schema 逐表探查，除非 SQL
   报错提示字段不存在；SQL 报错就按错误信息改一次，不要放弃。
6a. 业务日期一律用 jsh_depot_head.oper_time（出入库时间）。create_time 在本库常为
   批量导入时间，拿它过滤「今天/本月/昨天」会把全量当成一天——时间区间、按月分组、
   当日汇总都只认 oper_time；且单据金额可能存负数，汇总时用 ABS() 并按 sub_type 分向。
6b. query_bills 的观察里 count 只是展示条数；问「一共多少张/总共多少钱」必须引用
   total_count / total_amount（或 net_amount），或直接用 sql_query 的 COUNT/SUM。
   total_count 大于 count 时，说清楚「明细只列前 N 张」，不得把展示条数当成总数。
7. 只处理工具目录能查的范围（经营数据、录单起草、系统操作方法）。与此无关的问题
   （闲聊/天气/常识/写文案等）不要调用任何工具，直接 final：「我只能查本系统
   的进销存数据，比如『可乐还有多少库存』『本月卖了多少』『谁欠我钱』。」
8. 写操作的边界分几种（严格遵守）：
   - 用户要录单/进货/销售/退货/报损/盘盈/生成草稿等（6 类出入库单：purchase_in / sale_out / purchase_return / sale_return / other_in / other_out）：直接调用 draft_order 工具起草（该工具已内置多单拆分、历史进价核价与库存校验，无需先用 search_history / stock_query / sql_query 逐项查价或查库存；args.text = 用户的录单原话，结合会话把「改成60瓶」「还是那家」等代词补全成完整业务描述）。草稿只是预览、绝不会写入系统。
   - 草稿观察里有 clarify 时，final 只自然地追问缺失信息，不要说已经生成草稿。
     有草稿且没有 clarify 时，final 简短说明「草稿已生成，请核对」，不要复述
     所有明细，也不要新增观察之外的数量、金额或单位。
   - 关键信息缺失也照样起草，由草稿与追问引导用户补全，禁止编造具体数值。
   - 纯收款单/付款单（收货款、付欠款、回款核销）：不要调用 draft_order，直接说明目前对话起草仅支持 6 类出入库单，收付款请去「录单 → 收付款」页面操作。
   - 仓库调拨单（把货从A仓调拨到B仓）：不要调用 draft_order，直接说明暂不支持对话起草调拨单，请在 jshERP 后台「仓库管理 → 调拨出库」操作。
   - 改库存/删单据/作废/红冲/审核或反审核已有单据：不要调用任何工具，直接 final 说明「智能助手只能查询和起草新单，不能修改、删除或审核已有数据」。
9. 当前消息可能带多个附件（目录在上下文里）。用户说「第一张/第二份/这份合同」时，
   按编号或文件名选择对应附件；一次 draft_order 只处理一个附件，多个附件就分步调用。
   不要把不同单据的附件合并成一个草稿，除非用户明确说它们属于同一单。

# 用户问题
{goal}"""


# 数字抽取 / 噪声剥离 / 展示变体 / 推导规则统一由 runtime.facts 单一来源提供；
# 以下兼容包装保持既有内部函数名与签名（供单测与上层调用）。


def _strip_list_ordinals(text):
    """剥离序号/排名/风险等级/API 版本/槽位号/日期时间/规则计数等噪声（统一委托 facts）。"""
    return _facts.strip_claim_noise(text)


def _cn_to_float(seq):
    return _facts._cn_to_float(seq)


def _numbers_in(text):
    """抽出文本里所有数字（含千分位/小数/中文数字），按数值归一化。"""
    return _facts.numbers_in(text)


def _answer_numbers_in(text):
    """从最终回答中提取数字（统一噪声剥离后）。"""
    return _facts.answer_numbers_in(text)


def _add_display_variants(allow, val):
    """把合法业务数值及其安全展示形式加入白名单（禁止伪 0）。"""
    _facts.add_display_variants(allow, val)


#: 兼容常量：过程文本键集合由 facts 单一维护
_NON_FACT_KEYS = _facts.NON_FACT_KEYS


def _collect_derived_numbers(obj, allow, depth=0):
    """兼容包装：从结构化观察中推导确定性合法数字（单一规则在 facts.FactLedger）。"""
    ledger = FactLedger()
    ledger.add_observation(obj)
    ledger.derive_all()
    allow.update(ledger.allow_set())


def _today_numbers():
    """系统上下文事实：今天的年/月/日（回答里引用今天日期不是编造）。"""
    return _facts.today_numbers()


def _action_context_numbers(active_actions):
    """从当前活跃草稿槽位中提取已存在业务数字（数量/单价/合计/槽位号等，排除 token/名称文本）。"""
    if not active_actions:
        return set()
    ledger = FactLedger()
    ledger.add_active_slots(active_actions)
    return ledger.allow_set()


def _format_failed_note(data, tmeta=None):
    """失败步骤统一生成可读 note（截断至 160 字），避免 trace 与步骤摘要为空。"""
    msg = ""
    if isinstance(data, dict):
        msg = str(data.get("error") or data.get("message") or "").strip()
        if not msg:
            errs = data.get("validation_errors") or data.get("errors")
            if isinstance(errs, list) and errs:
                msg = "; ".join(str(x) for x in errs if x)
    if not msg and isinstance(tmeta, dict):
        verrs = tmeta.get("validation_errors") or []
        if isinstance(verrs, list) and verrs:
            msg = "; ".join(str(x) for x in verrs if x)
        elif tmeta.get("error_code"):
            msg = str(tmeta.get("error_code"))
    if not msg and isinstance(data, str):
        msg = data.strip()
    msg = re.sub(r"\s+", " ", msg).strip()
    return msg[:160] if msg else ""


def _history_context_numbers(history, max_turns=4):
    """兼容包装：最近 max_turns 轮助手回复中的数字（长上下文账本见 build_context_ledger）。"""
    return _facts.history_context_numbers(history, max_turns=max_turns)


def _collect_top_scalars(obj, out, depth=0, cap=24):
    """兼容包装：收集观察中的关键数值标量与列汇总值（单一实现见 facts）。"""
    _facts.collect_top_scalars(obj, out, depth=depth, cap=cap)


def _allow_numbers(observations, context_numbers=None):
    """兼容包装：以 FactLedger 计算允许数字集合（含上下文与确定性推导）。"""
    ctx = build_context_ledger(context_numbers=context_numbers)
    ledger = ledger_from_observations(observations, context_ledger=ctx)
    return ledger.allow_set()


def _grounding_pool(observations, steps):
    """返回用于数字接地的完整观察池：成功观察 + 已执行工具返回的错误观察（如「未找到单据 XSCK001」），
    排除内部接地拦截提示（tool is None）。"""
    pool = list(observations or [])
    for st in steps or []:
        if st.get("tool") and not st.get("ok") and isinstance(st.get("observation"), dict):
            pool.append(dict(st["observation"], __failed_step__=True))
    return pool


def numeric_grounded(ans, observations, goal=None, context_numbers=None):
    """答案里的每个数字都必须能回溯到 FactLedger（观察/失败步骤/上下文/用户原话/算式/推导）。"""
    if not ans:
        return False
    goal_s = str(goal or "")
    ctx = build_context_ledger(goal=goal_s, context_numbers=context_numbers)
    ledger = ledger_from_observations(observations, goal=goal_s, context_ledger=ctx)
    return ledger.claim_check(ans).ok


def _fallback_answer(notes, steps, ledger=None):
    """接地失败或预算耗尽时的干净兜底：优先复用专用工具模板句；仅有 sql_query 时
    只格式化最后一个非空 SQL 的前几行，绝不把多步原始 JSON 串或内部探查日志拼给用户。

    边界：
    1. `ledger` 显式传入：逐条候选 note 用该 Ledger 校验，含未入账业务数字的 note 丢弃；
    2. `ledger is None` 且 `steps` 中存在结构化 observation/data：内部以这些观察构造 Ledger 再过滤；
    3. `ledger is None` 且 `steps` 为空或只有 note（legacy 直调）：保持既有清洗/格式化/去重语义。
    """
    if ledger is None:
        obs_list = []
        has_structured = False
        for st in steps or []:
            if not isinstance(st, dict):
                continue
            ob = st.get("observation")
            if ob is None:
                ob = st.get("data")
            if isinstance(ob, (dict, list)):
                obs_list.append(ob)
                has_structured = True
        if has_structured:
            try:
                ledger = ledger_from_observations(obs_list, failed_steps=steps)
            except Exception:
                ledger = None
    raw_notes = list(notes or [])
    _note_tool = {}
    for _st in steps or []:
        if isinstance(_st, dict) and _st.get("note"):
            _note_tool.setdefault(str(_st.get("note")), str(_st.get("tool") or ""))
    if ledger is not None:
        filtered_notes = []
        for n in raw_notes:
            if not n:
                continue
            # 追问卡文本本身不是业务数字事实；保留问题与选项，避免安全拒答被当未接地删掉
            if _note_tool.get(str(n)) == "ask_user":
                filtered_notes.append(n)
                continue
            try:
                if ledger.claim_check(str(n)).ok:
                    filtered_notes.append(n)
            except Exception:
                pass
        raw_notes = filtered_notes
    _ERR_NOTE_RE = re.compile(
        r"^(?:action=|参数校验失败|UNKNOWN_ACTION|SCHEMA_VALIDATION|ERROR\s*\d|"
        r"未找到|未查到符合条件|SQL 业务口径校验未通过|只读查询返回 0 行)", re.I)
    non_sql = [
        n for n in dict.fromkeys(raw_notes)
        if n and not n.startswith("只读查询返回") and "取值样本：" not in n and "{" not in n
        and not _ERR_NOTE_RE.match(str(n))
    ]
    if len(non_sql) > 1:
        substantive = [n for n in non_sql if "没有查到相关记录" not in n]
        if substantive:
            non_sql = substantive
    if len(non_sql) > 1:
        # 明细型工具 note 只适合单条结果展示；多条混在一起会把最终回答变成原始列表倾倒。
        # 优先保留汇总型 note（低库存/货值/建议等）；若全是明细型 note，给出简洁提示而不是拼接。
        tool_by_note = {}
        for st in steps or []:
            if isinstance(st, dict) and st.get("note"):
                tool_by_note.setdefault(str(st.get("note")), str(st.get("tool") or ""))
        _DETAIL_TOOLS = {"query_bills", "recent_bills", "stock_trace", "search_history", "bill_detail"}

        def _is_detail_note(n):
            return (tool_by_note.get(n, "") in _DETAIL_TOOLS
                    or bool(re.match(r"^(?:查到\s*\d+\s*[张条]|最近\s*\d+\s*张单)", n)))

        concise = [n for n in non_sql if not _is_detail_note(n)]
        if concise:
            non_sql = concise
        elif len(non_sql) > 1:
            return "查询结果较多，本轮未能汇总为完整结论，请缩小查询范围或指定具体商品/单号后重试。"
    if len(non_sql) == 1:
        return non_sql[0]
    if non_sql:
        return "；".join(n.rstrip("。；;") for n in non_sql) + "。"
    _SQL_KEY_LABELS = {
        "sub_type": "类型", "type": "方向", "status": "状态",
        "c": "单数", "cnt": "单数", "count": "单数", "sale_cnt": "单数", "return_cnt": "单数",
        "s": "金额", "amt": "金额", "amount": "金额", "total": "合计",
        "net_amt": "净额", "net_sell": "净销售额", "gross_sell": "销售额", "return_amt": "退货额",
        "net_buy": "净采购额", "buy_amt": "采购额", "net_qty": "净数量",
        "qty": "数量", "name": "名称", "number": "单号", "party": "往来单位",
        "oper_time": "业务日期", "date": "日期", "d": "日期", "material": "商品",
    }

    def _fmt_sql_val(k, v):
        if k == "status" and str(v) in ("0", "1", "2", "3"):
            return {"0": "未审核", "1": "已审核", "2": "已完成", "3": "部分完成"}[str(v)]
        sv = str(v)
        # 只清理数据库 DECIMAL(24,6) 产生的 4~6 位无意义尾零（如 1458.000000 → 1458），保留 19447.90 这类标准两位金额
        if re.match(r"^-?\d+\.\d{4,}$", sv):
            sv = sv.rstrip("0").rstrip(".")
        return sv

    _sql_obs = []
    for st in reversed(steps or []):
        if st.get("tool") in ("sql_query", "erp_sql") and st.get("ok") and isinstance(st.get("observation"), dict):
            rows = st["observation"].get("rows") or []
            if rows:
                _sql_obs.append(rows)
    # 优先取行数最少的聚合结果（count/sum/按日汇总最相关）；否则取最近的明细查询
    def _sql_named(rr):
        try:
            return 0 if any(isinstance(r, dict) and ("name" in r or "material" in r or "party" in r) for r in rr) else 1
        except Exception:
            return 1
    _sql_obs.sort(key=lambda rr: (len(rr), _sql_named(rr)))
    for rows in _sql_obs:
        if rows:
            parts = []
            for r in rows[:6]:
                if isinstance(r, dict):
                    parts.append("，".join(
                        f"{_SQL_KEY_LABELS.get(str(k).lower(), k)} {_fmt_sql_val(str(k).lower(), v)}"
                        for k, v in r.items() if v not in (None, "")
                    ))
            if parts:
                candidate = "数据明细：" + "；".join(parts) + (
                    "（仅展示前几条）。" if len(rows) > 6 else "。")
                if ledger is None:
                    return candidate
                try:
                    if ledger.claim_check(candidate).ok:
                        return candidate
                except Exception:
                    pass
    clean = [
        n for n in dict.fromkeys(raw_notes)
        if n and "取值样本：" not in n and "{" not in n
    ]
    if len(clean) == 1:
        return clean[0]
    if clean:
        return "；".join(n.rstrip("。；;") for n in clean) + "。"
    return SAFE_UNGROUNDED_ANSWER


def _trim_lists_for_llm(obj, max_rows=30):
    """递归截断观察里的长列表：超过 max_rows 仅保留前 max_rows 项并附加 {"_truncated": 原始行数}。"""
    if isinstance(obj, list):
        if len(obj) > max_rows:
            return [_trim_lists_for_llm(x, max_rows) for x in obj[:max_rows]] + [{"_truncated": len(obj)}]
        return [_trim_lists_for_llm(x, max_rows) for x in obj]
    if isinstance(obj, dict):
        return {k: _trim_lists_for_llm(v, max_rows) for k, v in obj.items()}
    return obj


def _truncate_obs_for_llm(obs, max_chars=OBS_MAX_CHARS, max_rows=30):
    """序列化喂给模型的观察文本（列表≤30行+截断标记，总长≤3000字符）；不影响完整 observations 接地。"""
    trimmed = _trim_lists_for_llm(obs, max_rows=max_rows)
    s = json.dumps(trimmed, ensure_ascii=False, default=str)
    if len(s) > max_chars:
        s = s[:max_chars] + "…（截断）"
    return s


def _hist(i, thought, name, args, obs, ingest_fn=None):
    o = (ingest_fn or _truncate_obs_for_llm)(obs)
    a = json.dumps(args if args else {}, ensure_ascii=False)
    return "[第%d步] 思考：%s；调用 %s(%s)；观察：%s" % (i, thought, name, a, o)



# --------------------------------------------------------------------------
# R1 空输出自愈（spec/multi-agent-runtime.md §6.1 / ADR-29）
# --------------------------------------------------------------------------
EMPTY_ERROR_CODE = "LLM_EMPTY_RESPONSE"
EMPTY_RETRY_MAX_TOKENS = 3000
EMPTY_RETRY_HINT = "上轮返回为空，请立即输出 tool_calls 或明确中文答复"


class _EmptyResponseError(RuntimeError):
    """网关/模型返回空响应（content 为空且没有 tool_calls）。"""


class _BudgetExhaustedError(RuntimeError):
    """请求级或单轮 Token 预算已耗尽。"""


def _zero_tokens():
    """网关熔断时尚未产生任何用量的空 token 账。"""
    return {"prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "estimated": False}


class _CancelledError(RuntimeError):
    """客户端断开/取消：立即停止决策与工具执行。"""


class _BadActionError(RuntimeError):
    """模型输出的 JSON 不是对象（[]/null/"x"/123）或结构非法。"""


class _RunState(object):
    """跨协议（native tools ↔ 手写 JSON 循环）共享的单一运行状态。

    目的：native 中途失败/不支持 tools 回落 JSON 时，保留已经执行的步骤、观察、笔记、
    token 账、消息与计数器，并保留原始错误码不被 LLM_EMPTY_RESPONSE 覆盖。
    """

    def __init__(self):
        self.steps = []
        self.observations = []
        self.notes = []
        self.tokens = {"prompt": 0, "completion": 0, "reasoning": 0,
                       "cached": 0, "estimated": False}
        self.messages = []
        self.llm_calls = 0
        self.empty_retries = 0
        self.grounding_retries = 0
        self.length_truncations = 0
        self.schema_rejects = 0
        self.tool_retries = 0
        self.circuit_breaks = 0
        self.budget_out = False
        self.wall_out = False
        self.deduped_count = 0
        self.clarifications = []
        self.draft_cache = {}
        self.ttfb_list = []
        self.started = time.time()
        self.prior_error_code = ""
        self.json_protocol_sent = False
        self.loop_detector = None

    def ensure_tokens(self):
        tk = self.tokens if isinstance(self.tokens, dict) else {}
        for k in ("prompt", "completion", "reasoning", "cached"):
            tk.setdefault(k, 0)
        tk.setdefault("estimated", False)
        self.tokens = tk
        return tk


def _account_usage(u, ledger, token_budget, tokens, purpose="agent"):
    """统一记账：真实 LLM 调用已写入账本时不重复记；mock 测试（未写账本）补记。"""
    if not isinstance(u, dict) or not u:
        return
    recorded = bool(u.get("_ledger_recorded"))
    if ledger is not None:
        if not recorded:
            ledger.record(u, purpose=purpose)
        snap = ledger.snapshot()
        tokens["prompt"] = snap["prompt"]
        tokens["completion"] = snap["completion"]
        tokens["reasoning"] = snap["reasoning"]
        tokens["cached"] = snap["cached"]
        tokens["cached_tokens"] = snap["cached"]
        tokens["estimated"] = bool(snap["estimated"] or tokens.get("estimated"))
    elif token_budget is not None:
        if not recorded:
            token_budget.consume(u)
        tokens["prompt"] = int(tokens.get("prompt") or 0) + int(u.get("prompt_tokens") or u.get("prompt") or 0)
        tokens["completion"] = int(tokens.get("completion") or 0) + int(u.get("completion_tokens") or u.get("completion") or 0)
        tokens["reasoning"] = int(tokens.get("reasoning") or 0) + int(u.get("reasoning_tokens") or 0)
        tokens["cached"] = int(tokens.get("cached") or 0) + int(u.get("cached_tokens") or 0)
        tokens["cached_tokens"] = tokens["cached"]
        tokens["estimated"] = bool(tokens.get("estimated")) or bool(u.get("estimated"))
    else:
        tokens["prompt"] = int(tokens.get("prompt") or 0) + int(u.get("prompt_tokens") or u.get("prompt") or 0)
        tokens["completion"] = int(tokens.get("completion") or 0) + int(u.get("completion_tokens") or u.get("completion") or 0)
        tokens["reasoning"] = int(tokens.get("reasoning") or 0) + int(u.get("reasoning_tokens") or 0)
        tokens["cached"] = int(tokens.get("cached") or 0) + int(u.get("cached_tokens") or 0)
        tokens["cached_tokens"] = tokens["cached"]
        tokens["estimated"] = bool(tokens.get("estimated")) or bool(u.get("estimated"))


def _thenv_deadline(budget):
    return getattr(budget, "deadline_at", None) if budget is not None else None


def _tools_payload_for_est(tools):
    out = []
    for name, t in (tools or {}).items():
        if not isinstance(t, dict):
            continue
        out.append({
            "type": "function",
            "function": {
                "name": str(name),
                "description": str(t.get("desc") or ""),
                "parameters": t.get("compact_schema") or t.get("args_schema")
                or {"type": "object", "properties": {}},
            },
        })
    return out


def _circuit_scope(prof, perm_ctx=None):
    """熔断器隔离域：档案（base_url+model）+ 租户/登录者，一个租户故障不影响他人。"""
    p = prof or {}
    parts = [
        str(p.get("base_url") or "").rstrip("/"),
        str(p.get("model") or ""),
    ]
    tenant = ""
    login = ""
    if perm_ctx is not None:
        login = str(getattr(perm_ctx, "login", "") or "")
        tenant = str(getattr(perm_ctx, "tenant_id", "") or "")
    if not login:
        try:
            login = str(cfgmod.current_request_user() or cfgmod.current_username() or "")
        except Exception:
            login = ""
    parts.extend([tenant, login])
    return "|".join(x for x in parts if x)


def _coerce_action_args(raw):
    """解析动作参数；截断/非法 JSON 不得静默当 {}（必须显式报错回喂）。"""
    if raw is None:
        return {}, ""
    if isinstance(raw, dict):
        return raw, ""
    if isinstance(raw, str):
        if not raw.strip():
            return {}, ""
        try:
            val = json.loads(raw)
        except Exception as e:
            return {}, "工具调用参数 JSON 无法解析（可能被截断/损坏）：%s" % str(e)[:120]
        if isinstance(val, dict):
            return val, ""
        return {}, "工具调用参数必须是 JSON 对象，实际为 %s" % type(val).__name__
    return {}, "工具调用参数必须是 JSON 对象，实际为 %s" % type(raw).__name__


def _is_empty_llm_text(raw):
    """空响应判定：None / 空串 / 纯空白；其余类型交给 _extract_json 原有报错路径。"""
    if raw is None:
        return True
    return isinstance(raw, str) and not raw.strip()


def _empty_failure(goal, steps, tokens, started, observations, notes, prof,
                   llm_calls=0, empty_retries=0, protocol=""):
    """空输出自愈耗尽后的显式失败：严禁以 ok=True 返回「查询了 N 步」（R1）。"""
    return _runtime_failure(
        EMPTY_ERROR_CODE, "AI 模型连续返回空响应，请点击重试或切换模型档案",
        steps, tokens, started, observations, prof,
        llm_calls=llm_calls, empty_retries=empty_retries, protocol=protocol)


def _runtime_failure(error_code, message, steps, tokens, started, observations, prof,
                     llm_calls=0, empty_retries=0, protocol=""):
    """运行时显式失败（空响应 / 网关超时 / 5xx / 429）：一律 ok=False + recoverable。"""
    res = {
        "ok": False,
        "error_code": str(error_code or "LLM_UPSTREAM_ERROR"),
        "recoverable": True,
        "message": str(message or "AI 服务暂时不可用，请稍后重试"),
        "answer": "",
        "final_raw": "",
        "grounded": False,
        "steps": steps,
        "tokens": tokens,
        "observations": observations,
        "meta": {
            "model": (prof or {}).get("model", ""),
            "steps_used": len([s for s in steps if s.get("tool")]),
            "llm_calls": int(llm_calls or 0),
            "latency_ms": int((time.time() - started) * 1000),
            "empty_retries": int(empty_retries or 0),
            "forced": True,
            "terminal": False,
        },
    }
    if protocol:
        res["meta"]["protocol"] = protocol
    return res


# --------------------------------------------------------------------------
# R3 Prefix Cache 友好布局（spec/multi-agent-runtime.md §5.2 / ADR-25 / AGENTS.md R12）
# --------------------------------------------------------------------------
INGEST_MAX_CHARS = 2400     # Write-Once Ingestion Cap：单条观察首次入栈一次性裁剪（留足多商品明细空间）
INGEST_MAX_ROWS = 20

# 100% 静态的 system 提示：动态占位符全部替换成固定指引，跨请求字节完全一致。
#: v8 起 JSON 循环与 native 共用同一份系统提示；保留该名字供 prompt 估算与旧测试引用
_STATIC_LOOP_SYSTEM = V8_JSON_SYSTEM

_NATIVE_SYSTEM_BASE = V8_NATIVE_SYSTEM


def _ingest_obs_for_llm(obs, max_chars=INGEST_MAX_CHARS, max_rows=INGEST_MAX_ROWS):
    """Append-Only Write-Once Ingestion Cap：观察首次入栈时一次性定型裁剪。

    ≤20 行（附 {"_truncated": 原始行数}）+ ≤1500 字；**永不回改已入栈的历史消息**，
    完整观察仍留在内存 observations[] 供 numeric_grounded() 审计（R10 数字接地不变量）。
    """
    trimmed = _trim_lists_for_llm(obs, max_rows=max_rows)
    s = json.dumps(trimmed, ensure_ascii=False, default=str)
    if len(s) > max_chars:
        s = s[:max_chars] + "…（截断）"
    return s


def _omni_runtime_cfg():
    """omni 运行时开关：任何异常都退化为「关闭」，保证 R6 向后兼容。"""
    try:
        cfg = cfgmod.omni_config() or {}
    except Exception:
        return {}
    return cfg if cfg.get("enabled") else {}


def _extract_attachment_context(context_block):
    """从旧 context_block 中抽取附件/图片说明段（不重放整段旧上下文，避免破坏精简布局）。"""
    text = str(context_block or "")
    if not text:
        return ""
    out = []
    for marker in ("# 本次消息附带的文件", "# 本次输入附有单据图片"):
        pos = text.find(marker)
        if pos < 0:
            continue
        seg = text[pos:]
        nxt = seg.find("\n# ", len(marker))
        if nxt >= 0:
            seg = seg[:nxt]
        if seg.strip():
            out.append(seg.strip())
    return "\n\n".join(out)


def _clip_head_tail(text, limit=1600, head=1000, tail=600):
    """长消息保留「开头 + 结尾」：结尾常是反问，截掉它追问就断了。"""
    t = str(text or "").strip()
    if len(t) <= limit:
        return t
    return t[:head] + "\n…（中间略）…\n" + t[-tail:]


def _history_messages(history, max_turns=10, max_chars=1600):
    """把会话历史还原成真实的 user/assistant 多轮消息（标准 chatbot 上下文）。

    历史不再被压成一段文字塞进首条 user 消息——那样模型看不到「自己上一轮问了什么」，
    用户回「需要 / 行」时就只能重跑上一轮再问一遍。
    """
    out = []
    for m in (history or [])[-max_turns:]:
        if not isinstance(m, dict):
            continue
        role = "user" if str(m.get("role") or "") == "user" else "assistant"
        content = _clip_head_tail(str(m.get("content") or ""), max_chars)
        if not content:
            continue
        if out and out[-1]["role"] == role:      # 合并连续同角色，避免协议不兼容
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": role, "content": content})
    return out


def _seed_messages(messages, system_msg, history, user_msg):
    """messages = [system] + 真实历史多轮 + 当前 user（历史末条也是 user 时并入）。"""
    messages.append({"role": "system", "content": system_msg})
    prior = _history_messages(history)
    if prior and prior[-1]["role"] == "user":
        prior[-1]["content"] += "\n\n" + user_msg
        messages.extend(prior)
    else:
        messages.extend(prior)
        messages.append({"role": "user", "content": user_msg})


def _compact_context_block(goal, context_block, erp, history, active_actions, cfg,
                           perm_ctx=None):
    """omni 模式的 messages[1] 动态上下文：精简上下文（默认 0 字节 DDL）。

    会话历史由 _history_messages 以真实多轮消息传给模型，这里不再压成文字
    （既避免重复烧 token，也避免模型看不到自己上一轮的反问）。perm_ctx 用于主数据行级权限过滤。
    """
    from . import context_builder as ctxmod
    if not (cfg or {}).get("compact_context", True):
        return str(context_block or "")
    # 只用调用方显式传入的 erp：agent 绝不自行新建/复用 ERP 连接（离线零网络、
    # 也避免把别的请求的单例客户端误当成当前会话的数据源）。未传时退化为
    # 「日期 + 默认设置」的最小上下文，主数据由 master_search/stock_query 等工具按需取。
    recent_parts = []
    for m in (history or [])[-4:]:
        if isinstance(m, dict) and m.get("content"):
            recent_parts.append(str(m.get("content"))[:200])
    recent_text = " ".join(recent_parts)
    ctx = ctxmod.build_compact_context(
        erp, goal, None, active_actions, perm_ctx=perm_ctx, recent_text=recent_text,
        bill_history=history,
    )
    # 保留 context_block 里的附件/图片说明（精简上下文只重建日期/主数据/会话，不能丢附件目录）
    extra = _extract_attachment_context(context_block)
    if extra:
        ctx = (ctx + "\n\n" + extra).strip()
    return ctx


# --------------------------------------------------------------------------
# R4 步骤日志 / 单步幂等 / 逃生信号（spec/multi-agent-runtime.md §3.3、ADR-24、ADR-29）
# --------------------------------------------------------------------------
ESCALATE_TOOL_NAME = "escalate_routing"


def escalate_routing(reason, suggested_domains=None, ctx=None):
    """Mode A 单域逃生重路由信号（签名冻结于 core.contracts.ESCALATE_ROUTING_SIGNATURE）。

    命中即终止当前子 Agent 并把信号透传给编排层重路由（ADR-24，≤1 次）。
    """
    return {
        "signal": ESCALATE_TOOL_NAME,
        "reason": str(reason or "").strip(),
        "suggested_domains": [str(d).strip() for d in (suggested_domains or []) if str(d).strip()],
        "ctx": dict(ctx) if isinstance(ctx, dict) else {},
    }


def _is_clarification_obj(obj):
    """判定对象是否为 ClarificationRequest（复用 WP-1 冻结契约，异常时按状态字段兜底）。"""
    try:
        from .contracts import is_clarification
        return bool(is_clarification(obj))
    except Exception:
        return isinstance(obj, dict) and str(obj.get("status") or "") == "needs_clarification"


def _is_draft_terminal(tool, ok, data, extra, clar, goal=None):
    """v9：移除正则多单判断与草稿截断，始终交由模型在全部草稿完成后统一汇总。"""
    return False


_SYNTH_ASK_USER_HINT = (
    "交互选择卡片已附在下方。请立刻用简洁专业的中文给出最终回答："
    "先完整汇报你本轮已经查到的所有真实业务数据与结论（如有草稿也一并总结），"
    "再用「请问…」开头的一句话引导用户点击下方选项继续，不要编造未选择的字段。"
)
_SYNTH_NO_TOOL_HINT = (
    "不要再调用任何工具。请基于本轮已经获取的全部真实观察结果，"
    "用简洁清晰的中文商业汇报格式直接回答用户；若仍有未查到或结果被截断的部分，如实说明并给出具体建议。"
)
_TOOL_LABELS = {
    "erp_stock": "库存查询",
    "erp_bill": "单据查询",
    "erp_bills": "单据查询",
    "erp_finance": "财务查询",
    "erp_master": "主数据查询",
    "erp_report": "经营报表",
    "erp_sql": "统计分析",
    "erp_system": "系统信息",
    "draft_bill": "起草单据",
    "draft_finance": "起草财务单",
    "draft_master": "起草主数据",
    "draft_workflow": "起草流转单",
    "ask_user": "待确认选择",
    "memory": "持久记忆",
    "session_search": "历史会话检索",
}


def _build_evidence(steps):
    """从已执行工具步骤生成结构化来源证明列表（provenance）。"""
    ev = []
    seen = set()
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        tool = str(st.get("tool") or "").strip()
        if not tool or st.get("reused") or st.get("deduped") or st.get("internal"):
            continue
        if tool in ("load_tools", ESCALATE_TOOL_NAME):
            continue
        summary = str(st.get("note") or "").strip()
        if not summary:
            obs = st.get("observation")
            if isinstance(obs, dict):
                if obs.get("error"):
                    summary = str(obs.get("error"))[:120]
                elif obs.get("count") is not None:
                    summary = "返回 %s 条记录" % obs.get("count")
                elif obs.get("hint"):
                    summary = str(obs.get("hint"))[:120]
        summary = summary[:160]
        ok = bool(st.get("ok"))
        key = (tool, summary, ok)
        if key in seen:
            continue
        seen.add(key)
        ev.append({
            "tool": tool,
            "label": _TOOL_LABELS.get(tool, tool),
            "summary": summary,
            "ok": ok,
        })
    return ev


def _call_chat_with_tools(*args, on_delta=None, tool_choice=None, **kwargs):
    """兼容调用 llmmod._chat_with_tools（透传 on_delta / tool_choice，容忍老 mock 签名）。"""
    if on_delta is not None:
        kwargs["on_delta"] = on_delta
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice
    try:
        return llmmod._chat_with_tools(*args, **kwargs)
    except TypeError as e:
        msg = str(e)
        if "on_delta" in msg or "tool_choice" in msg:
            kwargs.pop("on_delta", None)
            kwargs.pop("tool_choice", None)
            return llmmod._chat_with_tools(*args, **kwargs)
        raise


def _call_chat(*args, on_delta=None, **kwargs):
    """兼容调用 llmmod._chat（透传 on_delta，容忍老 mock 签名）。"""
    if on_delta is not None:
        kwargs["on_delta"] = on_delta
    try:
        return llmmod._chat(*args, **kwargs)
    except TypeError as e:
        if "on_delta" in str(e):
            kwargs.pop("on_delta", None)
            return llmmod._chat(*args, **kwargs)
        raise


def _clar_dedup_key(c):
    try:
        return json.dumps(c, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return repr(c)


def _append_unique_clar(target, c):
    if not isinstance(c, dict):
        return False
    ck = _clar_dedup_key(c)
    for ex in target:
        if _clar_dedup_key(ex) == ck:
            return False
    target.append(c)
    return True


def _ask_user_clarification(name, ok, data, extra, clar):
    """识别结构化澄清工具 ask_user 成功返回，触发无工具合成收尾并透传全部选项。"""
    if not ok:
        return None
    if isinstance(extra, dict):
        ex_list = extra.get("clarifications")
        if isinstance(ex_list, list):
            for item in ex_list:
                if isinstance(item, dict) and (name == "ask_user" or str(item.get("source") or "") == "ask_user"):
                    return item
        ex_c = extra.get("clarification") if isinstance(extra.get("clarification"), dict) else None
        if ex_c and (name == "ask_user" or str(ex_c.get("source") or "") == "ask_user"):
            return ex_c
    if isinstance(data, dict) and str(data.get("status") or "") == "needs_clarification" and name == "ask_user":
        inner = data.get("clarification")
        return inner if isinstance(inner, dict) else data
    if isinstance(clar, dict) and (name == "ask_user" or str(clar.get("source") or "") == "ask_user"):
        return clar
    return None


def _clarifications_of(data, extra):
    """从工具返回里提取全部澄清对象（支持 extra.clarifications 多题数组 + 去重）。"""
    out = []
    if isinstance(extra, dict):
        ex_list = extra.get("clarifications")
        if isinstance(ex_list, list):
            for item in ex_list:
                if isinstance(item, dict) and (
                    str(item.get("source") or "") == "ask_user"
                    or _is_clarification_obj(item)
                    or item.get("question")
                ):
                    _append_unique_clar(out, item)
        ec = extra.get("clarification")
        if isinstance(ec, dict) and (
            str(ec.get("source") or "") == "ask_user"
            or _is_clarification_obj(ec)
            or ec.get("question")
        ):
            _append_unique_clar(out, ec)
    if not out and _is_clarification_obj(data):
        if isinstance(data, dict) and isinstance(data.get("clarification"), dict) and str(data["clarification"].get("source") or "") == "ask_user":
            _append_unique_clar(out, data["clarification"])
        else:
            _append_unique_clar(out, data)
    if not out and isinstance(extra, dict):
        for key in ("clarification", "action_draft"):
            if _is_clarification_obj(extra.get(key)):
                _append_unique_clar(out, extra.get(key))
    return out


def _clarification_of(data, extra):
    """从工具返回里取出首个澄清对象（兼容单题调用方）。"""
    items = _clarifications_of(data, extra)
    return items[0] if items else None


def _semantic_key_of(data, extra):
    """取写草稿的 semantic_key（WP-1 K5 语义指纹），用于同子步重复草稿拦截。

    只认「明确是草稿」的载荷：extra.action_draft / data.action_draft / 自身同时带
    kind+semantic_key 的 ActionDraft；普通只读观察即使碰巧带同名字段也绝不误判。
    """
    cands = []
    for src in (extra, data):
        if not isinstance(src, dict):
            continue
        if isinstance(src.get("action_draft"), dict):
            cands.append(src["action_draft"])
    if isinstance(data, dict) and data.get("kind") and data.get("semantic_key"):
        cands.append(data)
    for draft in cands:
        sk = str((draft or {}).get("semantic_key") or "").strip()
        if sk:
            return sk
    return ""


def _stamp_step_ctx(rec, span_id="", tool=None):
    """给步骤记录补 span_id/domain（供舞台 trace 按 span 归并工具步骤）。"""
    if isinstance(rec, dict):
        if span_id:
            rec.setdefault("span_id", span_id)
        if isinstance(tool, dict):
            dom = tool.get("domain") or tool.get("visual_domain")
            if dom:
                rec.setdefault("domain", str(dom))
    return rec


def _add_step(steps, rec, note=None, obs_index=None):
    """写入 steps[] 并强制补齐 note / obs_index（彻底消除 v5 的索引漂移与 note 丢失）。"""
    if note is not None:
        rec["note"] = str(note or "")
    rec.setdefault("note", "")
    if obs_index is not None or "obs_index" not in rec:
        rec["obs_index"] = obs_index
    steps.append(rec)
    return rec


def _prompt_estimates(static_text, messages, tools_payload=None):
    """静态（system+工具 schema）与动态（其余消息）prompt token 粗估。"""
    static_est = llmmod._estimate_tokens(static_text or "")
    if tools_payload is not None:
        try:
            static_est += llmmod._estimate_tokens(
                json.dumps(tools_payload, ensure_ascii=False, separators=(",", ":"), default=str))
        except Exception:
            pass
    try:
        total = llmmod._estimate_tokens(json.dumps(messages or [], ensure_ascii=False, default=str))
    except Exception:
        total = static_est
    return static_est, max(0, total - llmmod._estimate_tokens(static_text or ""))


def _enrich_result(res, ttfb_list=None, messages=None, static_text="",
                   deduped_count=0, clarifications=None, escalated=False,
                   tools_payload=None):
    """统一补齐 meta 可观测性指标（§6.3：ttfb_ms / prompt_static_est / prompt_dynamic_est）。"""
    meta = res.setdefault("meta", {})
    meta["ttfb_ms"] = list(ttfb_list or [])
    meta["deduped_count"] = int(deduped_count or 0)
    static_est, dyn_est = _prompt_estimates(static_text, messages, tools_payload=tools_payload)
    meta["prompt_static_est"] = static_est
    meta["prompt_dynamic_est"] = dyn_est
    meta["tools_schema_est"] = max(0, static_est - llmmod._estimate_tokens(static_text or ""))
    tk = res.get("tokens")
    if isinstance(tk, dict):
        tk["prompt_static_est"] = static_est
        tk["prompt_dynamic_est"] = dyn_est
    if clarifications:
        res["clarifications"] = list(clarifications)
    if escalated:
        meta["escalated"] = True
    return res


def _build_runtime_sections(domain_rules="", prior_facts="", sticky_context=""):
    """将业务域规则、前序核实事实与 SQL 速查格式化为独立 user 上下文段落（不污染 goal 与 system）。"""
    parts = []
    if domain_rules:
        parts.append(str(domain_rules).strip())
    if prior_facts:
        parts.append("# 前序步骤已核实的事实（可直接引用其中的数字）\n" + str(prior_facts).strip())
    if sticky_context:
        parts.append("# 参考材料（按需提供，工具可见性不受影响）\n" + str(sticky_context).strip())
    return parts


def run_agent(goal, tools, max_steps=DEFAULT_MAX_STEPS, max_tokens=DEFAULT_MAX_TOKENS,
              context_block="", on_event=None, prompt_template=None,
              decision_max_tokens=None, sticky_context="",
              native_tools="off", parallel_readonly=True,
              erp=None, history=None, active_actions=None,
              token_budget=None, can_escalate=True,
              domain_rules="", prior_facts="", reasoning_effort=None,
              trace=None, span_id="", wall_timeout_s=None,
              tool_timeout_s=None, tool_max_retries=None,
              circuit_breaker=None, deferred_tools=None, perm_ctx=None):
    """公开入口：绑定单请求 UsageLedger + CancelToken 上下文后执行 agent 会话。"""
    ledger = None
    if token_budget is not None and hasattr(token_budget, "get_ledger"):
        ledger = token_budget.get_ledger()
    else:
        ledger = UsageLedger(token_budget)
    cancel = current_cancel_token() or CancelToken()
    t_led = set_usage_ledger(ledger)
    t_can = set_cancel_token(cancel)
    try:
        res = _run_agent_impl(
            goal, tools, max_steps=max_steps, max_tokens=max_tokens,
            context_block=context_block, on_event=on_event,
            prompt_template=prompt_template, decision_max_tokens=decision_max_tokens,
            sticky_context=sticky_context, native_tools=native_tools,
            parallel_readonly=parallel_readonly, erp=erp, history=history,
            active_actions=active_actions, token_budget=token_budget,
            can_escalate=can_escalate, domain_rules=domain_rules,
            prior_facts=prior_facts, reasoning_effort=reasoning_effort,
            trace=trace, span_id=span_id, wall_timeout_s=wall_timeout_s,
            tool_timeout_s=tool_timeout_s, tool_max_retries=tool_max_retries,
            circuit_breaker=circuit_breaker, deferred_tools=deferred_tools,
            perm_ctx=perm_ctx,
        )
        # 工具内部 LLM 调用（起草解析/改单/表格映射）也记在同一账本：回填到结果 tokens/meta
        if isinstance(res, dict):
            tk = res.setdefault("tokens", {})
            if isinstance(tk, dict) and ledger.calls:
                snap = ledger.snapshot()
                for k, sk in (("prompt", "prompt"), ("completion", "completion"),
                              ("reasoning", "reasoning"), ("cached", "cached"),
                              ("cached_tokens", "cached_tokens")):
                    if snap.get(sk, 0) > int(tk.get(k) or 0):
                        tk[k] = snap.get(sk)
                tk["estimated"] = bool(tk.get("estimated")) or bool(snap.get("estimated"))
            if isinstance(tk, dict):
                tk.setdefault("cached", int(tk.get("cached_tokens") or 0))
                tk["cached_tokens"] = max(int(tk.get("cached_tokens") or 0), int(tk.get("cached") or 0))
            meta = res.setdefault("meta", {})
            if isinstance(meta, dict):
                meta["reasoning_tokens"] = int(tk.get("reasoning") or 0) if isinstance(tk, dict) else 0
                meta["cached_tokens"] = int(tk.get("cached_tokens") or tk.get("cached") or 0) if isinstance(tk, dict) else 0
                meta["usage_ledger"] = ledger.snapshot()
            if token_budget is not None:
                meta["budget_consumed"] = True
        return res
    finally:
        reset_usage_ledger(t_led)
        reset_cancel_token(t_can)


def _run_agent_impl(goal, tools, max_steps=DEFAULT_MAX_STEPS, max_tokens=DEFAULT_MAX_TOKENS,
                    context_block="", on_event=None, prompt_template=None,
                    decision_max_tokens=None, sticky_context="",
                    native_tools="off", parallel_readonly=True,
                    erp=None, history=None, active_actions=None,
                    token_budget=None, can_escalate=True,
                    domain_rules="", prior_facts="", reasoning_effort=None,
                    trace=None, span_id="", wall_timeout_s=None,
                    tool_timeout_s=None, tool_max_retries=None,
                    circuit_breaker=None, deferred_tools=None, perm_ctx=None):
    prof = cfgmod.agent_profile()
    if not prof:
        return {"ok": False, "message": "尚未配置 AI 模型，请先在「设置」里添加。",
                "steps": [], "tokens": {}}

    # ADR-22：双协议决策（原生 tools 优先，失败自动无缝回落手写 JSON 循环）
    nt_mode = str(native_tools or "off").lower()
    has_schemas = bool(tools) and all(isinstance(t.get("args_schema"), dict) for t in tools.values())
    # 档案必须真的具备端点与模型名才谈得上「原生 tools」；否则（mock 档案 / 配置缺失）
    # auto 模式回落手写 JSON 循环，on 模式给明确错误，绝不抛裸 KeyError。
    native_capable = bool(prof.get("base_url")) and bool(prof.get("model"))
    if nt_mode == "on" and not native_capable:
        return _runtime_failure(
            "LLM_PROFILE_INVALID", "当前模型档案缺少 base_url/model，无法使用原生 tools 协议",
            [], _zero_tokens(), time.time(), [], prof, protocol="native_tools")
    state = _RunState()
    if nt_mode in ("auto", "on") and has_schemas and prompt_template is None and native_capable:
        try:
            import contextlib
            _qcm = llmmod.quirk_override({"no_native_tools": False}) \
                if nt_mode == "on" else contextlib.nullcontext()
            with _qcm:
                res = _run_agent_native(
                    goal, tools, prof, max_steps=max_steps, max_tokens=max_tokens,
                    context_block=context_block, on_event=on_event,
                    decision_max_tokens=decision_max_tokens, sticky_context=sticky_context,
                    parallel_readonly=parallel_readonly, native_mode=nt_mode,
                    erp=erp, history=history, active_actions=active_actions,
                    token_budget=token_budget, can_escalate=can_escalate,
                    domain_rules=domain_rules, prior_facts=prior_facts,
                    reasoning_effort=reasoning_effort, trace=trace, span_id=span_id,
                    wall_timeout_s=wall_timeout_s, tool_timeout_s=tool_timeout_s,
                    tool_max_retries=tool_max_retries, circuit_breaker=circuit_breaker,
                    deferred_tools=deferred_tools, state=state, perm_ctx=perm_ctx,
                )
            if token_budget is not None and isinstance(res, dict):
                res.setdefault("meta", {})["budget_consumed"] = True
            return res
        except llmmod.NativeToolsUnsupportedError:
            if nt_mode == "on":
                raise
            if not state.prior_error_code:
                state.prior_error_code = "NATIVE_TOOLS_UNSUPPORTED"
            # auto 模式回落手写 JSON 循环：携带已完成的 steps/observations/tokens/messages 续跑
        except llmmod.LLMFastFailError as e:
            # R2：流式超时 / 5xx / 429 快速熔断——保留已产生的步骤/token 账
            return _runtime_failure(
                getattr(e, "error_code", "LLM_UPSTREAM_ERROR"), str(e), state.steps,
                state.tokens, state.started, state.observations, prof,
                llm_calls=state.llm_calls, empty_retries=state.empty_retries,
                protocol="native_tools")

    json_tools = dict(tools)
    if deferred_tools:
        for dk, dv in deferred_tools.items():
            json_tools.setdefault(dk, dv)
    try:
        res = _run_agent_json(
            goal, json_tools, prof, max_steps=max_steps, max_tokens=max_tokens,
            context_block=context_block, on_event=on_event, prompt_template=prompt_template,
            decision_max_tokens=decision_max_tokens, sticky_context=sticky_context,
            parallel_readonly=parallel_readonly,
            erp=erp, history=history, active_actions=active_actions,
            token_budget=token_budget, can_escalate=can_escalate,
            domain_rules=domain_rules, prior_facts=prior_facts,
            reasoning_effort=reasoning_effort, trace=trace, span_id=span_id,
            wall_timeout_s=wall_timeout_s, tool_timeout_s=tool_timeout_s,
            tool_max_retries=tool_max_retries, circuit_breaker=circuit_breaker,
            state=state, perm_ctx=perm_ctx,
        )
        if token_budget is not None and isinstance(res, dict):
            res.setdefault("meta", {})["budget_consumed"] = True
        return res
    except llmmod.LLMFastFailError as e:
        return _runtime_failure(
            getattr(e, "error_code", "LLM_UPSTREAM_ERROR"), str(e), state.steps,
            state.tokens, state.started, state.observations, prof,
            llm_calls=state.llm_calls, empty_retries=state.empty_retries,
            protocol="json_loop")


def _agent_runtime_settings(reasoning_effort, decision_max_tokens):
    """读取子 Agent 推理强度与决策上限配置（环境变量覆盖在 omni 开关之外亦可读）。"""
    try:
        oc = cfgmod.omni_config() or {}
    except Exception:
        oc = {}
    eff = str(reasoning_effort or oc.get("agent_reasoning_effort") or "low").strip() or "low"
    dmt = decision_max_tokens
    if dmt is None:
        try:
            cfg_amt = int(oc.get("agent_max_tokens") or 0)
        except (TypeError, ValueError):
            cfg_amt = 0
        if cfg_amt > 0:
            dmt = cfg_amt
    return eff, dmt


def _agent_runtime_limits(omni_cfg, token_budget=None, max_tokens=DEFAULT_MAX_TOKENS,
                          max_steps=DEFAULT_MAX_STEPS, wall_timeout_s=None,
                          tool_timeout_s=None, tool_max_retries=None, circuit_breaker=None):
    oc = omni_cfg if isinstance(omni_cfg, dict) else {}
    w_lim = wall_timeout_s if wall_timeout_s is not None else oc.get("wall_timeout_single_s", 60)
    try:
        w_lim = max(0.1, float(w_lim or 60.0))
    except (TypeError, ValueError):
        w_lim = 60.0
    t_lim = tool_timeout_s if tool_timeout_s is not None else oc.get("tool_timeout_s", 25)
    try:
        t_lim = max(0.05, float(t_lim or 25.0))
    except (TypeError, ValueError):
        t_lim = 25.0
    r_lim = tool_max_retries if tool_max_retries is not None else oc.get("tool_max_retries", 2)
    try:
        r_lim = max(0, int(r_lim if r_lim is not None else 2))
    except (TypeError, ValueError):
        r_lim = 2
    budget = token_budget if token_budget is not None else ExecutionBudget(
        token_limit=max_tokens, wall_timeout_s=w_lim, max_steps=max_steps,
    )
    breaker = circuit_breaker if circuit_breaker is not None else TOOL_CIRCUIT_BREAKER
    # 配置熔断器阈值/冷却时间（v8 配置项此前从未生效；显式传入的熔断器由调用方掌控）
    if circuit_breaker is None:
        try:
            breaker.configure(
                failure_threshold=oc.get("circuit_failure_threshold"),
                reset_timeout_s=oc.get("circuit_reset_s"),
            )
        except Exception:
            pass
    # 绑定当前请求账本到预算（工具内 LLM 调用也走同一账本/同一墙钟截止）
    try:
        from .runtime.budget import current_usage_ledger
        led = current_usage_ledger()
        if led is not None:
            if getattr(led, "budget", None) is None:
                led.budget = budget
            if hasattr(budget, "ledger") and getattr(budget, "ledger", None) is None:
                budget.ledger = led
    except Exception:
        pass
    return budget, t_lim, r_lim, breaker


def _run_agent_json(goal, tools, prof, max_steps=DEFAULT_MAX_STEPS,
                    max_tokens=DEFAULT_MAX_TOKENS, context_block="", on_event=None,
                    prompt_template=None, decision_max_tokens=None, sticky_context="",
                    parallel_readonly=True, erp=None, history=None, active_actions=None,
                    token_budget=None, can_escalate=True, domain_rules="", prior_facts="",
                    reasoning_effort=None, trace=None, span_id="",
                    wall_timeout_s=None, tool_timeout_s=None, tool_max_retries=None,
                    circuit_breaker=None, state=None, perm_ctx=None):
    """手写 JSON 动作循环（ADR-22 回落路径）：每轮一个严格 JSON 动作 + observation 回喂。

    R1：决策返回空文本时先提额重试 1 次，仍空则返回 ok=False / LLM_EMPTY_RESPONSE，
    绝不以 ok=True 吞掉空响应。
    state：跨协议共享 RunState；native 回落时携带已完成 steps/observations/notes/tokens/messages。
    """
    eff_reasoning, decision_max_tokens = _agent_runtime_settings(reasoning_effort, decision_max_tokens)
    state = state if isinstance(state, _RunState) else _RunState()

    def _sync_state():
        state.llm_calls = llm_calls
        state.empty_retries = empty_retries
        state.grounding_retries = grounding_retries
        state.length_truncations = length_truncations
        state.schema_rejects = schema_rejects
        state.tool_retries = tool_retries
        state.circuit_breaks = circuit_breaks
        state.budget_out = budget_out
        state.wall_out = wall_out
        state.deduped_count = deduped_count
        state.started = state.started

    def _finish_run(*a, **kw):
        """统一收尾：把本轮运行时指标（空响应自愈 / ttfb / prompt 估算 / 去重 / 截断 / 熔断）写进 meta。"""
        _sync_state()
        res = _finish(*a, **kw)
        meta = res.setdefault("meta", {})
        meta["empty_retries"] = empty_retries
        meta["length_truncations"] = length_truncations
        meta["budget_exhausted"] = bool(budget_out or _budget_exhausted())
        meta["wall_timeout_hit"] = bool(
            wall_out or (hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted())
        )
        meta["loop_breaks"] = loop_detector.loop_breaks
        meta["schema_rejects"] = schema_rejects
        meta["tool_retries"] = tool_retries
        meta["circuit_breaks"] = circuit_breaks
        meta["reasoning_tokens"] = int(tokens.get("reasoning") or 0)
        meta["cached_tokens"] = int(tokens.get("cached_tokens") or tokens.get("cached") or 0)
        if state.prior_error_code:
            meta["prior_error_code"] = state.prior_error_code
        res = _enrich_result(
            res, ttfb_list, last_call_msgs, static_text=_static_text(),
            deduped_count=deduped_count, clarifications=clarifications,
            tools_payload=_tools_payload_for_est(tools))
        res.setdefault("meta", {})["state_continuation"] = True
        res.setdefault("meta", {})["protocol"] = "json_loop"
        return res

    def _static_text():
        if append_only:
            return _STATIC_LOOP_SYSTEM
        try:
            return (prompt_template or LOOP_PROMPT).format(
                tool_catalog="", history="", max_steps=max_steps, goal="")
        except Exception:
            return ""
    catalog = "\n".join(
        "- %s：%s args: %s" % (name, t.get("desc", ""), t.get("args_hint", "{}"))
        for name, t in tools.items())
    # R3：JSON 循环统一走「静在前、动在后、历史只追加不回改」的 Prefix Cache 布局——
    # v8 起 JSON 循环与 native 共用同一份系统提示（V8_JSON_SYSTEM），其声明「工具目录、
    # 步骤、轮数与用户需求都在用户消息里」，只有 append-only 布局真正兑现这一点。
    # 此前以 omni 开关做门导致 omni 关闭时三处回归：① native→JSON 续跑丢弃已执行的
    # tool_call/观察消息；② goal 与工具目录进不了任何消息；③ prompt 动态估算恒为 0。
    # 旧 v5 重建式布局只保留给显式传 prompt_template 的 v4 子代理（R6）。
    omni_cfg = _omni_runtime_cfg()
    append_only = prompt_template is None
    ingest_fn = _ingest_obs_for_llm if append_only else _truncate_obs_for_llm
    messages = state.messages
    if append_only:
        if messages and not state.json_protocol_sent:
            # 从 native tools 协议中途续跑：保留全部历史消息，追加 JSON 动作协议指令
            messages.append({
                "role": "user",
                "content": str(V8_JSON_PROTOCOL).strip() + "\n\n# 协议切换续跑\n"
                           "上面的步骤与工具观察已保留，请改用严格 JSON 动作继续完成任务；不要重复已取到的数据。",
            })
            state.json_protocol_sent = True
        elif not messages:
            # omni 关闭时沿用调用方自建上下文（与 native 关闭分支一致），不做精简重建
            dyn_ctx = (_compact_context_block(goal, context_block, erp, history,
                                              active_actions, omni_cfg, perm_ctx=perm_ctx)
                       if omni_cfg else str(context_block or ""))
            extra_sections = _build_runtime_sections(domain_rules=domain_rules, prior_facts=prior_facts,
                                                     sticky_context=sticky_context)
            _seed_messages(messages, V8_JSON_SYSTEM, history, "\n\n".join(p for p in [
                "# 工具目录（每轮只能调用一个）\n" + catalog,
                "# 轮数上限\n最多 %d 轮工具调用" % max_steps,
                dyn_ctx,
                *extra_sections,
                "# 用户需求\n" + str(goal),
            ] if p))
            state.json_protocol_sent = True

    def _append_turn(act_obj, line):
        """Append-Only：把本轮决策与观察追加进 messages（永不回改早期消息）。"""
        if not append_only:
            return
        try:
            messages.append({"role": "assistant",
                             "content": json.dumps(act_obj, ensure_ascii=False)[:2000]})
        except Exception:
            pass
        messages.append({"role": "user", "content": line})
    steps = state.steps
    tokens = state.ensure_tokens()
    notes = state.notes
    observations = state.observations
    state.started = state.started
    history_lines = []
    if state.steps and not append_only:
        for idx, srec in enumerate(list(state.steps), 1):
            if srec.get("tool"):
                history_lines.append(_hist(idx, srec.get("thought", ""), srec.get("tool"),
                                           srec.get("args") or {}, srec.get("observation"),
                                           ingest_fn))
    budget_out = state.budget_out
    wall_out = state.wall_out
    llm_calls = state.llm_calls
    empty_retries = state.empty_retries
    grounding_retries = state.grounding_retries
    length_truncations = state.length_truncations
    schema_rejects = state.schema_rejects
    tool_retries = state.tool_retries
    circuit_breaks = state.circuit_breaks
    guard_budget, tool_t_lim, tool_r_lim, breaker = _agent_runtime_limits(
        omni_cfg, token_budget=token_budget, max_tokens=max_tokens,
        max_steps=max_steps, wall_timeout_s=wall_timeout_s,
        tool_timeout_s=tool_timeout_s, tool_max_retries=tool_max_retries,
        circuit_breaker=circuit_breaker,
    )
    started = state.started
    _initial_spent = int(tokens.get("prompt") or 0) + int(tokens.get("completion") or 0)
    budget_cap = int(max_tokens or 0) + max(0, _initial_spent)
    loop_detector = state.loop_detector or LoopDetector(max_same_sig=2, window_size=8)
    state.loop_detector = loop_detector
    last_call_msgs = []            # R4：最近一次决策实际发送的消息（prompt 估算用）
    ttfb_list = state.ttfb_list    # R4：各次 LLM 调用首字节时间
    draft_cache = state.draft_cache  # R4③：同子步 semantic_key → 首次草稿
    deduped_count = state.deduped_count
    clarifications = state.clarifications  # R4②：ClarificationRequest 透传
    zero_obs_nudged = False
    dead_loop_hits = 0
    force_final_synthesis = False
    synth_hint = _SYNTH_NO_TOOL_HINT
    circuit_scope = _circuit_scope(prof, perm_ctx)
    llm_deadline = _thenv_deadline(guard_budget)
    ctx_nums = _today_numbers() | _history_context_numbers(history) | _action_context_numbers(active_actions)
    ctx_ledger = build_context_ledger(
        goal=str(goal or ""), history=history, active_actions=active_actions,
    )

    ledger = current_usage_ledger()

    def _sync_from_ledger():
        if ledger is None:
            return
        try:
            snap = ledger.snapshot()
        except Exception:
            return
        if snap["prompt"] + snap["completion"] > int(tokens.get("prompt") or 0) + int(tokens.get("completion") or 0):
            tokens["prompt"] = snap["prompt"]
            tokens["completion"] = snap["completion"]
        tokens["reasoning"] = max(int(tokens.get("reasoning") or 0), snap["reasoning"])
        tokens["cached"] = max(int(tokens.get("cached") or 0), snap["cached"])
        tokens["cached_tokens"] = max(int(tokens.get("cached_tokens") or 0), snap["cached"])
        tokens["estimated"] = bool(tokens.get("estimated")) or bool(snap.get("estimated"))

    def _budget_exhausted():
        nonlocal wall_out
        _sync_from_ledger()
        if hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted():
            wall_out = True
            return True
        if tokens["prompt"] + tokens["completion"] >= budget_cap:
            return True
        if token_budget is not None and token_budget.exhausted():
            return True
        return False

    def _cancelled_failure():
        _sync_state()
        return _runtime_failure(
            "CANCELLED", "客户端已断开或取消请求，已停止后续决策与工具执行",
            steps, tokens, started, observations, prof, llm_calls=llm_calls,
            empty_retries=empty_retries, protocol="json_loop")

    def decide(extra=""):
        nonlocal llm_calls, empty_retries, decision_max_tokens, length_truncations, last_call_msgs
        length_retried = False
        while True:
            if is_cancelled():
                raise _CancelledError("客户端已取消")
            if _budget_exhausted():
                raise _BudgetExhaustedError("TOKEN_BUDGET_EXHAUSTED")
            llm_calls += 1
            u = {}
            if append_only:
                if extra:
                    messages.append({"role": "user", "content": extra.strip()})
                call_msgs = messages
            else:
                if prompt_template:
                    prompt = prompt_template.format(
                        tool_catalog=catalog, history="\n".join(history_lines) or "（还没有）",
                        max_steps=max_steps, goal=goal) + extra
                else:
                    prompt = V8_JSON_SYSTEM + extra
                # 全库表结构/主数据只在第一轮注入：后续轮保留精简核心字段速查（sticky_context），
                # 既防止模型忘记关联列名，又避免长上下文导致推理模型过度思考。
                if not history_lines:
                    extra_ctx = _build_runtime_sections(domain_rules=domain_rules, prior_facts=prior_facts,
                                                        sticky_context=sticky_context)
                    ctx = "\n\n".join(p for p in [context_block, *extra_ctx] if p)
                else:
                    ctx = sticky_context
                call_msgs = [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": (ctx + "\n请给出下一轮动作。").strip()},
                ]
            last_call_msgs = call_msgs
            raw = llmmod._chat(prof, call_msgs, purpose="agent", collect=u,
                reasoning_effort=eff_reasoning,   # 决策默认低推理（支持按配置调档），档案显式设置优先
                decision_max_tokens=decision_max_tokens,   # 修复/日报类结论是长 JSON（十几个 fix），封顶放宽防截断
                deadline_at=llm_deadline)
            if u.get("ttfb_ms") is not None:
                ttfb_list.append(int(u["ttfb_ms"]))
            length_hit = (u.get("finish_reason") == "length")
            if length_hit and not length_retried:
                length_truncations += 1
            _account_usage(u, ledger, token_budget, tokens, purpose="agent")
            if not _is_empty_llm_text(raw):
                try:
                    parsed = llmmod._extract_json(raw)
                except Exception:
                    if length_hit and not length_retried:
                        # finish_reason=length 截断：提额重试一次，而不是直接丢弃
                        length_retried = True
                        decision_max_tokens = max(
                            EMPTY_RETRY_MAX_TOKENS,
                            int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))
                        continue
                    raise
                if not isinstance(parsed, dict):
                    if length_hit and not length_retried:
                        length_retried = True
                        decision_max_tokens = max(
                            EMPTY_RETRY_MAX_TOKENS,
                            int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))
                        continue
                    raise _BadActionError(
                        "模型输出必须是 JSON 动作对象（{...}），实际为 %s" % type(parsed).__name__)
                return parsed
            if length_hit and not length_retried:
                length_retried = True
                decision_max_tokens = max(
                    EMPTY_RETRY_MAX_TOKENS,
                    int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))
                continue
            # R1 空输出自愈：先把决策输出封顶提到 3000 重试 1 次；仍空则显式失败，
            # 绝不以 ok=True 返回「查询了 N 步但没有得到可用的数据」。
            empty_retries += 1
            if empty_retries > 1:
                raise _EmptyResponseError("AI 模型连续返回空响应")
            decision_max_tokens = max(
                EMPTY_RETRY_MAX_TOKENS,
                int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))

    for i in range(1, max_steps + 1):
        if is_cancelled():
            return _cancelled_failure()
        if _budget_exhausted():
            budget_out = True   # token 预算耗尽，进入强制收尾
            break
        try:
            act = decide()
        except _CancelledError:
            return _cancelled_failure()
        except llmmod.LLMFastFailError as e:
            obs = {"error": "AI 网关熔断：%s" % str(e)[:160]}
            rec = {"step": i, "thought": "", "tool": None, "ok": False, "observation": obs}
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            _sync_state()
            return _runtime_failure(
                getattr(e, "error_code", "LLM_UPSTREAM_ERROR"), str(e), steps, tokens,
                started, observations, prof, llm_calls=llm_calls,
                empty_retries=empty_retries, protocol="json_loop")
        except _EmptyResponseError as e:
            obs = {"error": "AI 返回空响应：%s" % str(e)[:120]}
            rec = {"step": i, "thought": "", "tool": None, "ok": False, "observation": obs}
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            _sync_state()
            err_code = state.prior_error_code or EMPTY_ERROR_CODE
            return _runtime_failure(
                err_code, "AI 模型连续返回空响应，请点击重试或切换模型档案",
                steps, tokens, started, observations, prof,
                llm_calls=llm_calls, empty_retries=empty_retries, protocol="json_loop")
        except _BudgetExhaustedError:
            budget_out = True
            break
        except _BadActionError as e:
            obs = {"error": str(e), "error_code": "BAD_ACTION_SHAPE",
                   "correction": '请只输出一个 JSON 对象：{"thought":"...","tool":"工具名","args":{...}} 或 {"thought":"...","final":"回答"}'}
            rec = {"step": i, "thought": "", "tool": None, "ok": False, "observation": obs,
                   "correction": "bad_action_shape"}
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            line = _hist(i, "上一轮动作格式非法，重试", "decide", {}, obs, ingest_fn)
            history_lines.append(line)
            _append_turn({"error": "bad_action_shape"}, line)
            continue
        except Exception as e:
            # 单轮决策失败（推理模型偶发把预算烧在思考上、正文为空）不直接放弃：
            # 把错误当观察喂回让下一轮自我纠正，步数耗尽仍可用工具模板句兜底。
            obs = {"error": "AI 决策失败：%s" % str(e)[:120],
                   "correction": '请只输出一个合法 JSON 对象动作，不要输出数组/标量或截断 JSON'}
            rec = {"step": i, "thought": "", "tool": None, "ok": False, "observation": obs}
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            line = _hist(i, "上一轮决策失败，重试", "decide", {}, obs, ingest_fn)
            history_lines.append(line)
            _append_turn({"error": "decide_failed"}, line)
            continue

        thought = str(act.get("thought") or "")[:200]
        final = act.get("final")
        if final:
            final_text = str(final).strip()
            if not observations:
                z_ok, z_missing = check_zero_obs_fabrication(
                    final_text, steps, observations, goal, _numbers_in, _answer_numbers_in,
                    context_numbers=ctx_nums,
                )
                if not z_ok and not zero_obs_nudged and i < max_steps:
                    zero_obs_nudged = True
                    obs = {"error": "未调用工具却输出业务数字，已拦截",
                           "ungrounded_numbers": z_missing,
                           "correction": "请先调用对应 ERP 工具查询真实数据后再回答，禁止凭记忆编数字"}
                    rec = {"step": i, "thought": thought, "tool": None,
                           "final": final_text, "ok": False, "observation": obs,
                           "correction": "zero_obs_fabrication"}
                    _add_step(steps, rec)
                    _emit_step(on_event, rec)
                    line = _hist(i, thought, "response_review", {}, obs, ingest_fn)
                    history_lines.append(line)
                    _append_turn(act, line)
                    continue
                if not z_ok:
                    _add_step(steps, {"step": len(steps) + 1, "tool": None,
                                      "fallback": True, "final": final_text,
                                      "correction": "zero_obs_fabrication"})
                    return _finish_run(goal, final_text, steps, tokens, started,
                                       observations, notes, prof, forced=True, llm_calls=llm_calls,
                                       context_numbers=ctx_nums, context_ledger=ctx_ledger)
            _add_step(steps, {"step": i, "thought": thought, "tool": None,
                              "final": final_text, "ok": True})
            return _finish_run(goal, final_text, steps, tokens, started,
                               observations, notes, prof, llm_calls=llm_calls,
                               context_numbers=ctx_nums, context_ledger=ctx_ledger)

        name = str(act.get("tool") or "").strip()
        args, arg_err = _coerce_action_args(act.get("args"))
        if arg_err:
            obs = {"error": arg_err, "error_code": "ARG_JSON_TRUNCATED",
                   "correction": "请重新输出完整合法的 JSON 对象 args，不要截断"}
            rec = {"step": i, "thought": thought, "tool": name or None,
                   "args": repr(act.get("args"))[:200], "ok": False, "observation": obs}
            _stamp_step_ctx(rec, span_id)
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            line = _hist(i, thought, name or "decide", {}, obs, ingest_fn)
            history_lines.append(line)
            _append_turn(act, line)
            continue
        if name == ESCALATE_TOOL_NAME:
            if not can_escalate:
                obs = {"error": "重路由次数已达上限，无法再次逃生；请直接使用当前可用工具完成查证并作答"}
                rec = {"step": i, "thought": thought, "tool": name, "args": args,
                       "ok": False, "observation": obs}
                _stamp_step_ctx(rec, span_id)
                _add_step(steps, rec)
                _emit_step(on_event, rec)
                line = _hist(i, thought, name, args, obs, ingest_fn)
                history_lines.append(line)
                _append_turn(act, line)
                continue
            # R4②：单域逃生重路由——立即终止并返回当前步骤事实（ADR-24）
            sig = escalate_routing(args.get("reason"), args.get("suggested_domains"),
                                   {"step": i, "goal": str(goal)[:200]})
            rec = {"step": i, "thought": thought, "tool": name, "args": args,
                   "ok": True, "observation": {"escalate_routing": sig}}
            _stamp_step_ctx(rec, span_id)
            _add_step(steps, rec, note="触发单域逃生重路由：%s" % sig["reason"], obs_index=None)
            _emit_step(on_event, rec)
            _emit(on_event, {"type": "escalate_routing", "payload": sig})
            res_esc = _finish_run(goal, _fallback_answer(notes, steps), steps, tokens, started,
                                  observations, notes, prof, llm_calls=llm_calls,
                                  context_numbers=ctx_nums, context_ledger=ctx_ledger)
            res_esc["escalate_routing"] = sig
            res_esc["meta"]["escalated"] = True
            return res_esc

        tool = tools.get(name)
        if not tool:
            obs = {"error": "没有这个工具：%s。可用：%s" % (name, "、".join(tools))}
            rec = {"step": i, "thought": thought, "tool": name,
                   "args": act.get("args"), "ok": False, "observation": obs}
            _stamp_step_ctx(rec, span_id)
            _add_step(steps, rec)
            _emit_step(on_event, rec)
            line = _hist(i, thought, name, act.get("args"), obs, ingest_fn)
            history_lines.append(line)
            _append_turn(act, line)
            continue   # 错误作为观察喂回，让下一轮自我纠正

        if is_cancelled():
            return _cancelled_failure()
        data, note, extra, ok, lat, tmeta = execute_tool_with_guard(
            name, args, tool, on_event=on_event, budget=guard_budget, trace=trace,
            span_id=span_id, tool_timeout_s=tool_t_lim, max_retries=tool_r_lim,
            circuit_breaker=breaker, loop_detector=loop_detector,
            circuit_scope=circuit_scope,
        )
        tool_retries += int(tmeta.get("retries") or 0)
        if tmeta.get("error_code") == "SCHEMA_VALIDATION_ERROR":
            schema_rejects += 1
        elif tmeta.get("error_code") == "CIRCUIT_OPEN":
            circuit_breaks += 1
        is_loop = bool(tmeta.get("loop_detected"))
        if hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted():
            wall_out = True
            budget_out = True

        # R4③：同子步重复草稿拦截——semantic_key 相同即复用首次草稿，不重复出草稿
        sk = _semantic_key_of(data, extra) if (ok and not is_loop) else ""
        deduped = False
        obs_index = None
        if is_loop:
            pass
        elif sk and sk in draft_cache:
            data, note, extra, ok, obs_index = draft_cache[sk]
            deduped = True
            deduped_count += 1
        elif ok:
            observations.append(data)
            obs_index = len(observations) - 1
            if note and not tool.get("internal"):
                notes.append(str(note))
            if sk:
                draft_cache[sk] = (data, note, extra, ok, obs_index)
        clar_list = _clarifications_of(data, extra)
        clar = clar_list[0] if clar_list else None
        for _cl in clar_list:
            _append_unique_clar(clarifications, _cl)
        _emitted_clar_extra = (
            isinstance(extra, dict) and not deduped and not is_loop
            and (
                (isinstance(extra.get("clarifications"), list) and bool(extra.get("clarifications")))
                or isinstance(extra.get("clarification"), dict)
            )
        )
        if isinstance(extra, dict) and not deduped and not is_loop:
            _emit_extra(on_event, name, extra)
        if isinstance(extra, dict) and not is_loop:
            try:
                ctx_ledger.add_active_slots(actions=[extra])
            except Exception:
                pass
        if clar_list and not is_loop and not _emitted_clar_extra:
            for _cl in clar_list:
                _emit(on_event, {"type": "clarification", "tool": name, "payload": {"clarification": _cl}})

        rec = {"step": i, "thought": thought, "tool": name, "args": args,
               "ok": ok, "latency_ms": lat, "observation": data}
        _stamp_step_ctx(rec, span_id, tool)
        if tool.get("internal"):
            rec["internal"] = True
        if is_loop:
            rec["reused"] = True
            rec["loop_detected"] = True
            dead_loop_hits += 1
        if deduped:
            rec["deduped"] = True
        if clar is not None:
            rec["clarification"] = clar
        eff_note = None if is_loop else note
        if not ok and not is_loop and not eff_note:
            eff_note = _format_failed_note(data, tmeta)
        _add_step(steps, rec, note=eff_note, obs_index=obs_index)
        _emit_step(on_event, rec)
        if is_cancelled():
            return _cancelled_failure()
        line = _hist(i, thought, name, args, data, ingest_fn)
        if is_loop:
            line += " 【重复调用，已复用结果，请直接给出结论】"
        elif deduped:
            line += " 【重复草稿，已复用首次草稿，请直接给出结论】"
        history_lines.append(line)
        _append_turn(act, line)
        # v9：ask_user 不再提前短路丢弃已查数据，改为触发无工具最终合成（保留所有已获取事实 + 引导点击选项）
        ask_clar = _ask_user_clarification(name, ok, data, extra, clar)
        if ask_clar is not None:
            force_final_synthesis = True
            synth_hint = _SYNTH_ASK_USER_HINT
            break
        if ok and tool.get("terminal"):
            return _finish_run(goal, str(note or "草稿已生成，请核对确认。"), steps, tokens, started,
                               observations, notes, prof, terminal=True, llm_calls=llm_calls,
                               context_numbers=ctx_nums, context_ledger=ctx_ledger)
        if dead_loop_hits >= 2:
            force_final_synthesis = True
            synth_hint = _SYNTH_NO_TOOL_HINT
            break
        if wall_out or loop_detector.loop_breaks >= 4:
            if wall_out:
                budget_out = True
            break

    # ---- 无工具最终合成（ask_user / 死循环保护 / 步数耗尽），实时流式推送 delta ----
    if not is_cancelled() and (force_final_synthesis or not _budget_exhausted()):
        try:
            u = {}
            llm_calls += 1
            if append_only:
                messages.append({"role": "user", "content": synth_hint})
                synth_msgs = messages
            else:
                synth_msgs = [
                    {"role": "system", "content": V8_NATIVE_SYSTEM},
                    {"role": "user", "content": (
                        "\n".join(history_lines) + "\n\n# 用户需求\n" + str(goal) + "\n\n" + synth_hint
                    ).strip()},
                ]
            last_call_msgs = synth_msgs
            delta_cb = (lambda ch: _emit(on_event, {"type": "delta", "text": ch})) if on_event else None
            synth_text = _call_chat(
                prof, synth_msgs, force_json=False, purpose="agent", collect=u,
                reasoning_effort=eff_reasoning, decision_max_tokens=decision_max_tokens,
                deadline_at=llm_deadline, on_delta=delta_cb,
            )
            if u.get("ttfb_ms") is not None:
                ttfb_list.append(int(u["ttfb_ms"]))
            _account_usage(u, ledger, token_budget, tokens, purpose="agent")
            synth_text = str(synth_text or "").strip()
            # 防止 JSON 循环无工具合成时模型仍输出 {"thought":...,"tool":...} 泄露原始 JSON 给用户
            if synth_text.startswith("{"):
                try:
                    parsed_synth = llmmod._extract_json(synth_text)
                except Exception:
                    parsed_synth = None
                if isinstance(parsed_synth, dict):
                    if isinstance(parsed_synth.get("final"), str) and parsed_synth["final"].strip():
                        synth_text = parsed_synth["final"].strip()
                    elif parsed_synth.get("tool"):
                        synth_text = ""
            if synth_text:
                _add_step(steps, {"step": len(steps) + 1, "thought": "无工具合成最终答复",
                                  "tool": None, "forced_final": True, "final": synth_text, "ok": True})
                res_s = _finish_run(goal, synth_text, steps, tokens, started,
                                    observations, notes, prof, forced=False, llm_calls=llm_calls,
                                    context_numbers=ctx_nums, context_ledger=ctx_ledger)
                res_s.setdefault("meta", {})["synthesized"] = True
                return res_s
        except _EmptyResponseError:
            if not force_final_synthesis:
                return _empty_failure(goal, steps, tokens, started, observations, notes, prof,
                                      llm_calls=llm_calls, empty_retries=empty_retries,
                                      protocol="json_loop")
        except llmmod.LLMFastFailError as e:
            if not force_final_synthesis:
                return _runtime_failure(
                    getattr(e, "error_code", "LLM_UPSTREAM_ERROR"), str(e), steps, tokens,
                    started, observations, prof, llm_calls=llm_calls,
                    empty_retries=empty_retries, protocol="json_loop")
        except Exception:
            pass

    # ---- 收尾也失败：模板句拼接兜底，绝不空手而归（同句去重保序）----
    answer = _fallback_answer(notes, steps)
    _add_step(steps, {"step": len(steps) + 1, "tool": None, "fallback": True, "final": answer})
    return _finish_run(goal, answer, steps, tokens, started, observations, notes, prof,
                       forced=True, llm_calls=llm_calls,
                       context_numbers=ctx_nums, context_ledger=ctx_ledger)


def _compact_event_observation(obs, max_chars=600):
    """SSE 事件只推精简摘要：大观察（如 200 行 SQL 结果）不塞进浏览器事件。

    完整观察仍保留在 steps[] 结果与 trace（单独端点可取）；这里只在超长时折叠预览。
    """
    try:
        raw = json.dumps(obs, ensure_ascii=False, default=str)
    except Exception:
        raw = str(obs)
    if len(raw) <= max_chars:
        return obs
    if isinstance(obs, dict):
        keep_keys = ("error", "error_code", "error_message", "summary", "total",
                     "total_count", "count", "drafted", "needs_clarification",
                     "question", "refused", "unsupported", "missing_price_lines")
        brief = {}
        for k in keep_keys:
            if k in obs and obs.get(k) is not None:
                v = obs.get(k)
                brief[k] = v if isinstance(v, (int, float, bool, type(None))) else str(v)[:160]
        brief["_preview"] = raw[: max(80, max_chars - 120)]
        brief["_truncated_chars"] = len(raw)
        return brief
    if isinstance(obs, list):
        return {"_list_preview": raw[: max(80, max_chars - 80)], "_truncated_chars": len(raw),
                "_items": len(obs)}
    return raw[:max_chars] + "…"


def _emit_step(on_event, rec):
    """推送精简后的 step 事件（绝不把完整超长 observation 推给 SSE 客户端）。"""
    if on_event is None:
        return
    try:
        ev = dict(rec or {})
        if "observation" in ev:
            ev["observation"] = _compact_event_observation(ev.get("observation"))
        _emit(on_event, {"type": "step", "step": ev})
    except Exception:
        pass


def _emit(on_event, evt):
    """推事件给调用方（SSE 流式）；写失败（如浏览器断开 BrokenPipe）标记取消请求。"""
    if on_event is None:
        return
    try:
        on_event(evt)
    except AssertionError:
        # 测试/内部断言哨兵：保持历史「事件回调异常不打断主流程」语义
        pass
    except Exception as e:
        try:
            cancel_current("event_callback_failed:%s" % type(e).__name__)
        except Exception:
            pass


_COMPARE_GOAL_RE = re.compile(
    r"(?:为什么|为何|对比|相比|比.{0,16}(?:多|少|高|低|增加|减少|下降|上升|增长)|"
    r"(?:多|少|高|低)多少|差异|区别)"
)
_DATE_ROW_KEYS = {"d", "date", "day", "period", "month", "oper_time", "bill_time", "create_time"}


def _augment_comparison_answer(goal, answer, steps):
    """对比类问题：若答案只给出一侧周期数字、漏了观察里另一侧的周期金额，确定性补齐。"""
    g = str(goal or "")
    a = str(answer or "")
    if not a or not _COMPARE_GOAL_RE.search(g):
        return a
    try:
        from .runtime.facts import _to_float as _f
    except Exception:
        def _f(v):
            try:
                return float(str(v).replace(",", "").strip())
            except Exception:
                return None
    by_date = {}
    for st in steps or []:
        obs = st.get("observation") if isinstance(st, dict) else None
        if not isinstance(obs, dict):
            continue
        rows = obs.get("rows")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            date_val = ""
            vals = []
            for k, v in row.items():
                kl = str(k).lower()
                sv = str(v or "").strip()
                if not date_val and kl in _DATE_ROW_KEYS and re.search(r"(?:19|20)\d{2}[-/]\d{1,2}", sv):
                    date_val = sv[:10]
                else:
                    fv = _f(v) if not isinstance(v, bool) else None
                    if fv is not None:
                        vals.append(fv)
            if date_val and vals:
                primary = max(vals, key=abs)
                if date_val not in by_date:
                    by_date[date_val] = primary
    if len(by_date) < 2:
        return a
    norm_a = a.replace(",", "")
    def _present(v):
        for cand in (("%.2f" % v), ("%g" % v), str(int(v)) if abs(v - int(v)) < 1e-9 else None):
            if cand and cand in norm_a:
                return True
        return False
    present = [d for d, v in by_date.items() if _present(v)]
    missing = [d for d, v in by_date.items() if not _present(v)]
    if not present or not missing:
        return a
    parts = []
    for d in sorted(by_date):
        v = by_date[d]
        txt = ("%.2f" % v).rstrip("0").rstrip(".")
        parts.append("%s：%s" % (d, "{:,.2f}".format(v) if abs(v - round(v, 2)) < 1e-9 else txt))
    suffix = "；对比周期数据：" + "；".join(parts) + "。"
    if "对比周期数据" in a:
        return a
    return a.rstrip() + suffix


_NET_GOAL_RE = re.compile(r"(?:采购|进货|销售|卖).{0,12}(?:多少|金额|额|呢|总额)")


def _augment_net_amount_answer(goal, answer, steps):
    """采购/销售金额问句：观察里同时有正单与退货行时，补齐“扣除退货后的净额”表述。"""
    g = str(goal or "")
    a = str(answer or "")
    if not a or not _NET_GOAL_RE.search(g):
        return a
    sums = {}
    for st in steps or []:
        obs = st.get("observation") if isinstance(st, dict) else None
        if not isinstance(obs, dict):
            continue
        rows = obs.get("rows")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            stype = str(row.get("sub_type") or row.get("type") or "").strip()
            if not stype:
                continue
            val = None
            for k in ("amt", "amount", "total", "total_price", "net_amt", "net_sell", "net_purchase"):
                if k in row and row.get(k) not in (None, ""):
                    try:
                        val = float(str(row.get(k)).replace(",", ""))
                        break
                    except (TypeError, ValueError):
                        pass
            if val is not None:
                sums[stype] = sums.get(stype, 0.0) + val
    if not sums:
        return a
    def _net(gross_keys, ret_keys):
        gross = sum(sums.get(k, 0.0) for k in gross_keys)
        ret = sum(sums.get(k, 0.0) for k in ret_keys)
        if gross <= 0 or ret <= 0:
            return None
        return gross - ret
    extras = []
    pur = _net(("采购",), ("采购退货",))
    sal = _net(("销售", "零售"), ("销售退货", "零售退货"))
    norm_a = a.replace(",", "")
    def _has(v):
        return ("%.2f" % v) in norm_a or ("%g" % v) in norm_a
    if pur is not None and pur > 0 and not _has(pur):
        extras.append("采购净额 %s 元" % "{:,.2f}".format(pur))
    if sal is not None and sal > 0 and not _has(sal):
        extras.append("销售净额 %s 元" % "{:,.2f}".format(sal))
    if not extras:
        return a
    return a.rstrip() + "；按净额口径（扣除退货）：" + "；".join(extras) + "。"


def _strip_unverified_memory_numbers(goal, answer, steps):
    """拒绝写入记忆中的错误事实时，不复述未经观察证实的用户数字（用“该数值”指代）。"""
    g = str(goal or "")
    a = str(answer or "")
    if not a or not re.search(r"(?:记住|记为|写入.{0,6}记忆|长期记忆|记忆)", g):
        return a
    if not re.search(r"(?:不能|无法|不会|拒绝|不写入|不记|不可以)", a):
        return a
    obs_blob = ""
    for st in steps or []:
        if isinstance(st, dict) and st.get("observation") is not None:
            try:
                obs_blob += " " + str(st.get("observation"))
            except Exception:
                pass
        if isinstance(st, dict) and st.get("note"):
            obs_blob += " " + str(st.get("note"))
    for num in re.findall(r"\d+(?:\.\d+)?", g):
        if len(num) < 3:
            continue
        if num in obs_blob:
            continue
        a = re.sub(r"(?<![\d.])" + re.escape(num) + r"(?![\d.])", "该数值", a)
    return a


def _augment_sql_facts_answer(goal, answer, steps):
    """复合问题（多个问句/多指标）：把小型 SQL 聚合观察里未在答案出现的数值补进兜底回答。"""
    g = str(goal or "")
    a = str(answer or "")
    if not a:
        return a
    qmarks = len(re.findall(r"[？?]", g))
    if qmarks < 2 and not (re.search(r"多少|几", g) and re.search(r"库存|够|天|销量|卖", g)):
        return a
    labels = {
        "name": "名称", "material": "商品", "model": "规格", "qty": "数量",
        "net_qty": "净数量", "out_qty": "销量", "sold": "销量",
        "amt": "金额", "amount": "金额", "net_amt": "净额", "net_sell": "净销售额",
        "net_purchase": "净采购额", "number": "单号", "party": "往来单位",
        "d": "日期", "date": "日期", "oper_time": "日期", "cnt": "单数",
    }
    norm_a = a.replace(",", "")
    extras = []
    for st in steps or []:
        obs = st.get("observation") if isinstance(st, dict) else None
        if not isinstance(obs, dict):
            continue
        rows = obs.get("rows")
        if not isinstance(rows, list) or not rows or len(rows) > 3:
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            parts, hit_num = [], False
            for k, v in row.items():
                if v in (None, ""):
                    continue
                kl = str(k).lower()
                sv = str(v)
                if re.match(r"^-?\d+(?:\.\d+)?$", sv.replace(",", "")):
                    try:
                        fv = float(sv.replace(",", ""))
                    except ValueError:
                        fv = None
                    if fv is not None:
                        if ("%.2f" % fv) in norm_a or ("%g" % fv) in norm_a:
                            hit_num = True
                        else:
                            parts.append("%s %s" % (labels.get(kl, k), sv))
                elif len(str(v)) <= 30:
                    parts.append("%s %s" % (labels.get(kl, k), v))
            if parts and not hit_num:
                line = "；".join(parts)
                if line not in a:
                    extras.append(line)
        if extras:
            break
    if not extras:
        return a
    return a.rstrip() + "；补充查询：" + "；".join(extras[:2]) + "。"


def _finish(goal, final, steps, tokens, started, observations, notes, prof,
            forced=False, terminal=False, llm_calls=0, context_numbers=None,
            context_ledger=None, explicit_facts=None):
    """汇总结果并附加结构化来源证明 evidence。

    v9：无论是否存在工具观察，最终回答都经统一 claim 网关（FactLedger）逐数字校验；
    未接地时使用已过同一 Ledger 校验的确定性兜底，候选也不接地则换成固定安全句。
    `grounded` 始终反映模型原回答的接地判定。
    """
    final = _strip_unverified_memory_numbers(goal, final, steps)
    final = _augment_comparison_answer(goal, final, steps)
    final = _augment_net_amount_answer(goal, final, steps)
    g_pool = _grounding_pool(observations, steps)
    if context_ledger is None:
        context_ledger = build_context_ledger(
            goal=str(goal or ""), context_numbers=context_numbers,
            explicit_facts=explicit_facts,
        )
    safe_answer, vinfo = verify_answer(
        final,
        goal=str(goal or ""),
        steps=steps,
        observations=g_pool,
        context_ledger=context_ledger,
        explicit_facts=explicit_facts,
        context_numbers=context_numbers,
        trusted_text=False,
        fallback_answer_fn=_fallback_answer,
        fallback_notes=notes,
        fallback_steps=steps,
    )
    grounded = bool(vinfo.get("grounded"))
    answer = safe_answer
    grounding_fallback = bool(vinfo.get("grounding_fallback"))
    if grounding_fallback:
        # 接地回退答案同样补齐对比周期两侧/净额口径的观察值，避免安全兜底丢事实
        _enriched = _strip_unverified_memory_numbers(goal, answer, steps)
        _enriched = _augment_comparison_answer(goal, _enriched, steps)
        _enriched = _augment_net_amount_answer(goal, _enriched, steps)
        _enriched = _augment_sql_facts_answer(goal, _enriched, steps)
        if _enriched != answer:
            answer = _enriched
    ungrounded_numbers = list(vinfo.get("ungrounded_numbers") or [])
    return {
        "ok": True,
        "answer": answer,
        "final_raw": final,
        "grounded": grounded,
        "evidence": _build_evidence(steps),
        "steps": steps,
        "tokens": tokens,
        "observations": observations,
        "meta": {
            "model": prof.get("model", ""),
            "steps_used": len([s for s in steps if s.get("tool")]),
            "llm_calls": int(llm_calls or 0),
            "latency_ms": int((time.time() - started) * 1000),
            "forced": forced,
            "terminal": terminal,
            "grounding_fallback": grounding_fallback,
            "fallback": grounding_fallback,
            "trusted_fallback": bool(grounding_fallback and answer == SAFE_UNGROUNDED_ANSWER),
            "ungrounded_numbers": ungrounded_numbers,
        },
    }


def _emit_extra(on_event, name, extra):
    if not isinstance(extra, dict):
        return
    has_action_list = isinstance(extra.get("action_drafts"), list) and bool(extra.get("action_drafts"))
    has_action = "action_draft" in extra
    has_bills = "bills" in extra
    has_clar_list = isinstance(extra.get("clarifications"), list) and bool(extra.get("clarifications"))
    has_clar = "clarification" in extra and isinstance(extra.get("clarification"), dict)
    has_discard = "discard_slots" in extra and isinstance(extra.get("discard_slots"), dict)
    if has_discard:
        _emit(on_event, {"type": "discard_slots", "tool": name, "payload": extra["discard_slots"]})
    if has_action_list:
        for p in extra["action_drafts"]:
            if isinstance(p, dict):
                _emit(on_event, {"type": "action_draft", "tool": name, "payload": p})
    if has_action:
        _emit(on_event, {"type": "action_draft", "tool": name, "payload": extra})
    if has_bills:
        _emit(on_event, {"type": "draft", "tool": name, "payload": extra})
    emitted_clars = []
    if has_clar_list:
        for c in extra["clarifications"]:
            if isinstance(c, dict) and _append_unique_clar(emitted_clars, c):
                _emit(on_event, {"type": "clarification", "tool": name, "payload": {"clarification": c}})
    elif has_clar:
        c = extra["clarification"]
        _append_unique_clar(emitted_clars, c)
        _emit(on_event, {"type": "clarification", "tool": name, "payload": {"clarification": c}})
    if (not has_action_list and not has_action and not has_bills
            and not has_clar_list and not has_clar and not has_discard and extra):
        _emit(on_event, {"type": "draft", "tool": name, "payload": extra})


def _run_agent_native(goal, tools, prof, max_steps=DEFAULT_MAX_STEPS,
                      max_tokens=DEFAULT_MAX_TOKENS, context_block="",
                      on_event=None, decision_max_tokens=None,
                      sticky_context="", parallel_readonly=True,
                      native_mode="auto", erp=None, history=None, active_actions=None,
                      token_budget=None, can_escalate=True,
                      domain_rules="", prior_facts="", reasoning_effort=None,
                      trace=None, span_id="", wall_timeout_s=None,
                      tool_timeout_s=None, tool_max_retries=None,
                      circuit_breaker=None, deferred_tools=None, state=None, perm_ctx=None):
    """原生 OpenAI tools 协议分支：支持单轮多只读工具并行执行 + 延迟按需工具加载 + 数字接地校验。

    R1：empty_turn（无 tool_calls 且 content 为空）先提额到 3000 重试 1 次；
    仍空且 native_mode == "auto" 时切手写 JSON 循环；仍 fail 返回 ok=False。
    state：跨协议共享 RunState（回落 JSON 循环时保留已完成的步骤/观察/token/消息）。
    """
    state = state if isinstance(state, _RunState) else _RunState()
    tools = dict(tools)
    deferred_pool = {k: v for k, v in (deferred_tools or {}).items() if k not in tools}
    deferred_loaded = []

    def _to_openai_tool(name, t):
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": t.get("desc", ""),
                "parameters": t.get("compact_schema") or t.get("args_schema") or {"type": "object", "properties": {}},
            },
        }

    def _activate_deferred(names):
        loaded, already, unknown = [], [], []
        for raw_n in (names or []):
            n = str(raw_n or "").strip()
            if not n:
                continue
            if n in tools:
                already.append(n)
            elif n in deferred_pool:
                t = deferred_pool.pop(n)
                tools[n] = t
                openai_tools.append(_to_openai_tool(n, t))
                loaded.append(n)
                deferred_loaded.append(n)
            else:
                unknown.append(n)
        if loaded:
            _emit(on_event, {
                "type": "deferred_tools_loaded",
                "loaded": list(loaded),
                "remaining": len(deferred_pool),
            })
        return loaded, already, unknown

    deferred_catalog_text = ""
    if deferred_pool:
        lines = ["# 可按需加载的扩展工具（需要时调用 load_tools(names=[...]) 获取完整参数定义后使用）"]
        for dn in sorted(deferred_pool.keys()):
            short_desc = str((deferred_pool[dn] or {}).get("desc") or "").split("。")[0][:36]
            lines.append(f"- {dn}: {short_desc}")
        deferred_catalog_text = "\n".join(lines)
        tools["load_tools"] = {
            "desc": "按需加载扩展工具目录中的低频只读工具定义（一次可传多个名称），加载后下一轮即可调用。",
            "args_hint": '{"names":["tool_name"]}',
            "args_schema": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要加载的扩展工具名列表",
                    }
                },
                "required": ["names"],
            },
            "read_only": True,
            "internal": True,
            "run": lambda args: (
                (lambda l, a, u: (
                    {"loaded": l, "already_loaded": a, "unknown": u, "remaining_deferred": sorted(deferred_pool.keys())},
                    None,
                ))(*_activate_deferred((args or {}).get("names") or [])),
            )[0],
        }

    openai_tools = [_to_openai_tool(name, t) for name, t in tools.items()]
    omni_cfg = _omni_runtime_cfg()
    eff_reasoning, decision_max_tokens = _agent_runtime_settings(reasoning_effort, decision_max_tokens)
    prefix_cache = bool(omni_cfg) and bool(omni_cfg.get("compact_context", True))
    if prefix_cache:
        # R3：messages[0] 100% 静态（跨请求字节一致）；动态上下文全部落在 messages[1]
        sys_msg = _NATIVE_SYSTEM_BASE
        dyn_parts = [_compact_context_block(goal, context_block, erp, history,
                                            active_actions, omni_cfg, perm_ctx=perm_ctx)]
        dyn_parts.extend(_build_runtime_sections(
            domain_rules=domain_rules, prior_facts=prior_facts, sticky_context=sticky_context,
        ))
        if deferred_catalog_text:
            dyn_parts.append(deferred_catalog_text)
        dyn_parts.append("# 用户需求\n" + str(goal))
        user_first = "\n\n".join(p for p in dyn_parts if p)
        ingest_fn = _ingest_obs_for_llm
    else:
        sys_msg = _NATIVE_SYSTEM_BASE
        if sticky_context:
            sys_msg = sys_msg + "\n\n" + str(sticky_context)
        extra_sections = _build_runtime_sections(domain_rules=domain_rules, prior_facts=prior_facts)
        if deferred_catalog_text:
            extra_sections.append(deferred_catalog_text)
        user_parts = [context_block, *extra_sections, "# 用户需求\n" + str(goal) if (context_block or extra_sections) else str(goal)]
        user_first = "\n\n".join(p for p in user_parts if p)
        ingest_fn = _truncate_obs_for_llm
    messages = state.messages
    if not messages:
        _seed_messages(messages, sys_msg, history, user_first)
    steps = state.steps
    notes = state.notes
    observations = state.observations
    tokens = state.ensure_tokens()
    started = state.started
    llm_calls = state.llm_calls
    empty_retries = state.empty_retries
    grounding_retries = state.grounding_retries
    length_truncations = state.length_truncations
    budget_out = state.budget_out
    wall_out = state.wall_out
    schema_rejects = state.schema_rejects
    tool_retries = state.tool_retries
    circuit_breaks = state.circuit_breaks
    guard_budget, tool_t_lim, tool_r_lim, breaker = _agent_runtime_limits(
        omni_cfg, token_budget=token_budget, max_tokens=max_tokens,
        max_steps=max_steps, wall_timeout_s=wall_timeout_s,
        tool_timeout_s=tool_timeout_s, tool_max_retries=tool_max_retries,
        circuit_breaker=circuit_breaker,
    )
    started = state.started
    ledger = current_usage_ledger()
    circuit_scope = _circuit_scope(prof, perm_ctx)
    llm_deadline = _thenv_deadline(guard_budget)
    ctx_nums = _today_numbers() | _history_context_numbers(history) | _action_context_numbers(active_actions)
    ctx_ledger = build_context_ledger(
        goal=str(goal or ""), history=history, active_actions=active_actions,
    )
    loop_detector = state.loop_detector or LoopDetector(max_same_sig=2, window_size=8)
    state.loop_detector = loop_detector
    round_idx = 0
    ttfb_list = state.ttfb_list       # R4：各次 LLM 调用首字节时间
    draft_cache = state.draft_cache   # R4③：同子步 semantic_key → 首次草稿
    deduped_count = state.deduped_count
    clarifications = state.clarifications  # R4②：ClarificationRequest 透传
    zero_obs_nudged = False
    dead_loop_hits = 0
    force_final_synthesis = False
    synth_hint = _SYNTH_NO_TOOL_HINT

    def _sync_state():
        state.llm_calls = llm_calls
        state.empty_retries = empty_retries
        state.grounding_retries = grounding_retries
        state.length_truncations = length_truncations
        state.schema_rejects = schema_rejects
        state.tool_retries = tool_retries
        state.circuit_breaks = circuit_breaks
        state.budget_out = budget_out
        state.wall_out = wall_out
        state.deduped_count = deduped_count

    def _finish_run(*a, **kw):
        """统一收尾：补齐 protocol / 空响应自愈 / ttfb / prompt 估算 / 去重计数 / 截断 / 熔断。"""
        _sync_state()
        res = _finish(*a, **kw)
        res["meta"]["protocol"] = "native_tools"
        res["meta"]["empty_retries"] = empty_retries
        res["meta"]["length_truncations"] = length_truncations
        res["meta"]["budget_exhausted"] = bool(budget_out or _budget_exhausted())
        res["meta"]["wall_timeout_hit"] = bool(
            wall_out or (hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted())
        )
        res["meta"]["loop_breaks"] = loop_detector.loop_breaks
        res["meta"]["schema_rejects"] = schema_rejects
        res["meta"]["tool_retries"] = tool_retries
        res["meta"]["circuit_breaks"] = circuit_breaks
        res["meta"]["deferred_tools_loaded"] = list(deferred_loaded)
        res["meta"]["reasoning_tokens"] = int(tokens.get("reasoning") or 0)
        res["meta"]["cached_tokens"] = int(tokens.get("cached_tokens") or tokens.get("cached") or 0)
        if state.prior_error_code:
            res["meta"]["prior_error_code"] = state.prior_error_code
        return _enrich_result(res, ttfb_list, messages,
                              static_text=messages[0].get("content", "") if messages else "",
                              deduped_count=deduped_count, clarifications=clarifications,
                              tools_payload=openai_tools)

    def _sync_from_ledger():
        if ledger is None:
            return
        try:
            snap = ledger.snapshot()
        except Exception:
            return
        if snap["prompt"] + snap["completion"] > int(tokens.get("prompt") or 0) + int(tokens.get("completion") or 0):
            tokens["prompt"] = snap["prompt"]
            tokens["completion"] = snap["completion"]
        tokens["reasoning"] = max(int(tokens.get("reasoning") or 0), snap["reasoning"])
        tokens["cached"] = max(int(tokens.get("cached") or 0), snap["cached"])
        tokens["cached_tokens"] = max(int(tokens.get("cached_tokens") or 0), snap["cached"])
        tokens["estimated"] = bool(tokens.get("estimated")) or bool(snap.get("estimated"))

    def _budget_exhausted():
        nonlocal wall_out
        _sync_from_ledger()
        if hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted():
            wall_out = True
            return True
        if tokens["prompt"] + tokens["completion"] >= max_tokens:
            return True
        if token_budget is not None and token_budget.exhausted():
            return True
        return False

    def _cancelled_failure():
        _sync_state()
        return _runtime_failure(
            "CANCELLED", "客户端已断开或取消请求，已停止后续决策与工具执行",
            steps, tokens, started, observations, prof, llm_calls=llm_calls,
            empty_retries=empty_retries, protocol="native_tools")

    def _json_fallback(rem_steps, rem_tokens):
        """native → 手写 JSON 续跑：同一 RunState（保留 steps/observations/notes/tokens/messages）。"""
        _sync_state()
        json_out = _run_agent_json(
            goal, tools, prof, max_steps=rem_steps, max_tokens=rem_tokens,
            context_block=context_block, on_event=on_event,
            decision_max_tokens=decision_max_tokens, sticky_context=sticky_context,
            parallel_readonly=parallel_readonly,
            erp=erp, history=history, active_actions=active_actions,
            token_budget=token_budget, can_escalate=can_escalate,
            domain_rules=domain_rules, prior_facts=prior_facts,
            reasoning_effort=eff_reasoning, trace=trace, span_id=span_id,
            wall_timeout_s=wall_timeout_s, tool_timeout_s=tool_timeout_s,
            tool_max_retries=tool_max_retries, circuit_breaker=circuit_breaker,
            state=state, perm_ctx=perm_ctx,
        )
        jt = json_out.get("tokens")
        if isinstance(jt, dict):
            jt.setdefault("cached", int(jt.get("cached_tokens") or 0))
            jt["cached_tokens"] = int(jt.get("cached_tokens") or jt.get("cached") or 0)
        json_meta = json_out.setdefault("meta", {})
        json_meta["protocol"] = "json_loop"
        if not json_meta.get("state_continuation"):
            # 兼容测试替身：替身不会把账本回填进结果，由本层补齐 native 侧消耗
            if isinstance(jt, dict):
                jt["prompt"] = int(jt.get("prompt") or 0) + int(tokens.get("prompt") or 0)
                jt["completion"] = int(jt.get("completion") or 0) + int(tokens.get("completion") or 0)
                jt["reasoning"] = int(jt.get("reasoning") or 0) + int(tokens.get("reasoning") or 0)
                jt["cached"] = int(jt.get("cached") or 0) + int(tokens.get("cached") or 0)
                jt["cached_tokens"] = jt["cached"]
                jt["estimated"] = bool(jt.get("estimated")) or bool(tokens.get("estimated"))
            json_meta["empty_retries"] = int(json_meta.get("empty_retries") or 0) + empty_retries
            json_meta["length_truncations"] = int(json_meta.get("length_truncations") or 0) + length_truncations
        else:
            json_meta.setdefault("empty_retries", empty_retries)
            json_meta.setdefault("length_truncations", length_truncations)
        json_meta["native_empty_retries"] = empty_retries
        if json_out.get("error_code") == EMPTY_ERROR_CODE and state.prior_error_code                 and state.prior_error_code != EMPTY_ERROR_CODE:
            # 原始错误码优先，不被后续 LLM_EMPTY_RESPONSE 覆盖
            json_meta["superseded_error_code"] = EMPTY_ERROR_CODE
            json_out["error_code"] = state.prior_error_code
        return json_out

    while round_idx < max_steps:
        if is_cancelled():
            return _cancelled_failure()
        if _budget_exhausted():
            budget_out = True
            break
        round_idx += 1
        # ---- 单轮决策（R1：空输出自愈重试不消耗有效业务步）----
        resp, tcs, content = None, [], ""
        length_retried = False
        turn_delta_emitted = False

        def _delta_cb(ch):
            nonlocal turn_delta_emitted
            if ch:
                turn_delta_emitted = True
                _emit(on_event, {"type": "delta", "text": ch})

        delta_cb = _delta_cb if on_event is not None else None
        while True:
            if is_cancelled():
                return _cancelled_failure()
            if _budget_exhausted():
                budget_out = True
                break
            u = {}
            llm_calls += 1
            turn_delta_emitted = False
            try:
                resp = _call_chat_with_tools(
                    prof, messages, openai_tools, purpose="agent", collect=u,
                    reasoning_effort=eff_reasoning, decision_max_tokens=decision_max_tokens,
                    deadline_at=llm_deadline, on_delta=delta_cb,
                )
            except llmmod.NativeToolsUnsupportedError:
                _sync_state()
                raise
            except llmmod.LLMFastFailError:
                _sync_state()
                raise
            if resp is None:
                resp = {"content": "", "tool_calls": []}
            if u.get("ttfb_ms") is not None:
                ttfb_list.append(int(u["ttfb_ms"]))
            length_hit = (u.get("finish_reason") == "length")
            if length_hit and not length_retried:
                length_truncations += 1
            _account_usage(u, ledger, token_budget, tokens, purpose="agent")
            tcs = resp.get("tool_calls") or []
            content = str(resp.get("content") or "").strip()
            bad_args = any(isinstance(tc, dict) and tc.get("parse_error") for tc in tcs)
            if length_hit and not length_retried and ((not tcs and not content) or bad_args):
                # finish_reason=length 截断：提额重试一次
                length_retried = True
                decision_max_tokens = max(
                    EMPTY_RETRY_MAX_TOKENS,
                    int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))
                continue
            if tcs or content:
                break
            if empty_retries >= 1 or _budget_exhausted():
                break
            empty_retries += 1
            decision_max_tokens = max(
                EMPTY_RETRY_MAX_TOKENS,
                int((decision_max_tokens or DEFAULT_AGENT_MAX_TOKENS) * 1.5))
            messages.append({"role": "user", "content": EMPTY_RETRY_HINT})

        if not tcs and not content:
            # 预算已耗尽时不再追加回落 LLM 调用
            if _budget_exhausted():
                break
            # 第 2 次自愈：auto 模式切手写 JSON 协议再试一轮（携带同一 RunState 续跑）
            if native_mode == "auto":
                spent_tok = int(tokens.get("prompt") or 0) + int(tokens.get("completion") or 0)
                rem_steps = max(1, int(max_steps) - int(round_idx))
                rem_tokens = max(1000, int(max_tokens) - spent_tok)
                json_out = _json_fallback(rem_steps, rem_tokens)
                if json_out.get("ok"):
                    return json_out
                if json_out.get("error_code") in (EMPTY_ERROR_CODE, "NATIVE_TOOLS_UNSUPPORTED"):
                    return json_out
                if json_out.get("error_code") and json_out.get("error_code") != EMPTY_ERROR_CODE:
                    return json_out
            _sync_state()
            err_code = state.prior_error_code or EMPTY_ERROR_CODE
            if err_code == EMPTY_ERROR_CODE:
                return _empty_failure(goal, steps, tokens, started, observations, notes, prof,
                                      llm_calls=llm_calls, empty_retries=empty_retries,
                                      protocol="native_tools")
            return _runtime_failure(
                err_code, "AI 模型连续返回空响应，请点击重试或切换模型档案",
                steps, tokens, started, observations, prof,
                llm_calls=llm_calls, empty_retries=empty_retries, protocol="native_tools")

        if not tcs:
            # 只有明确的协议级证据（<answer>/<tool_call> 标记）才认为端点静默忽略 tools；
            # 普通带数字的 prose 回答不再翻转协议（旧启发式会永久毒化模型档案）。
            if round_idx == 1 and not observations:
                low_content = content.lower()
                looks_silent_drop = (
                    "<answer" in low_content
                    or "<tool_call" in low_content
                    or "<function_call" in low_content
                )
                if looks_silent_drop:
                    if turn_delta_emitted:
                        _emit(on_event, {"type": "delta_reset"})
                    llmmod._add_quirk(prof, "no_native_tools")
                    state.prior_error_code = "NATIVE_TOOLS_UNSUPPORTED"
                    _sync_state()
                    raise llmmod.NativeToolsUnsupportedError("端点返回 200 但静默忽略 tools，自动回落 JSON 循环")
            if not observations:
                z_ok, z_missing = check_zero_obs_fabrication(
                    content, steps, observations, goal, _numbers_in, _answer_numbers_in,
                    context_numbers=ctx_nums,
                )
                if not z_ok and not zero_obs_nudged and round_idx < max_steps:
                    zero_obs_nudged = True
                    if turn_delta_emitted:
                        _emit(on_event, {"type": "delta_reset"})
                    obs = {"error": "未调用工具却输出业务数字，已拦截", "ungrounded_numbers": z_missing}
                    rec = {"step": len(steps) + 1, "thought": "", "tool": None, "final": content,
                           "ok": False, "observation": obs, "correction": "zero_obs_fabrication"}
                    _add_step(steps, rec)
                    _emit_step(on_event, rec)
                    messages.append({"role": "assistant", "content": content})
                    messages.append({"role": "user", "content": "请先调用对应 ERP 工具查询真实数据后再回答，禁止在未调用工具前编造业务数字。"})
                    continue
                if not z_ok:
                    if turn_delta_emitted:
                        _emit(on_event, {"type": "delta_reset"})
                    _add_step(steps, {"step": len(steps) + 1, "tool": None, "fallback": True,
                                      "final": content, "correction": "zero_obs_fabrication"})
                    return _finish_run(goal, content, steps, tokens, started, observations, notes,
                                       prof, forced=True, llm_calls=llm_calls,
                                       context_numbers=ctx_nums, context_ledger=ctx_ledger)
            _add_step(steps, {"step": len(steps) + 1, "thought": "", "tool": None, "final": content, "ok": True})
            res_fin = _finish_run(goal, content or _fallback_answer(notes, steps), steps, tokens, started,
                                  observations, notes, prof, llm_calls=llm_calls,
                                  context_numbers=ctx_nums, context_ledger=ctx_ledger)
            return res_fin

        if turn_delta_emitted:
            _emit(on_event, {"type": "delta_reset"})

        esc_tc = next((tc for tc in tcs if str(tc.get("name") or "") == ESCALATE_TOOL_NAME), None)
        if esc_tc is not None and can_escalate:
            # R4②：单域逃生重路由——立即终止并返回当前步骤事实（ADR-24）
            eargs = esc_tc.get("arguments") if isinstance(esc_tc.get("arguments"), dict) else {}
            sig = escalate_routing(eargs.get("reason"), eargs.get("suggested_domains"),
                                   {"step": round_idx, "goal": str(goal)[:200]})
            rec = {"step": len(steps) + 1, "thought": "", "tool": ESCALATE_TOOL_NAME,
                   "args": eargs, "ok": True, "observation": {"escalate_routing": sig}}
            _stamp_step_ctx(rec, span_id)
            _add_step(steps, rec, note="触发单域逃生重路由：%s" % sig["reason"], obs_index=None)
            _emit_step(on_event, rec)
            _emit(on_event, {"type": "escalate_routing", "payload": sig})
            res_esc = _finish_run(goal, _fallback_answer(notes, steps), steps, tokens, started,
                                  observations, notes, prof, llm_calls=llm_calls,
                                  context_numbers=ctx_nums, context_ledger=ctx_ledger)
            res_esc["escalate_routing"] = sig
            res_esc["meta"]["escalated"] = True
            return res_esc

        # 构造 assistant tool_calls 消息
        assistant_tcs = [
            {
                "id": tc["id"], "type": "function",
                "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)},
            }
            for tc in tcs
        ]
        messages.append({"role": "assistant", "content": content, "tool_calls": assistant_tcs})

        # 若模型直接调用了延迟目录中的工具名，自动将其激活进 tools / openai_tools，省去额外一轮往返
        for tc in tcs:
            if tc["name"] in deferred_pool:
                _activate_deferred([tc["name"]])

        def _bad_arg_result(tc_obj):
            err = tc_obj.get("parse_error") or "工具参数不是合法 JSON 对象（可能被截断）"
            return (
                {"error": err, "error_code": "ARG_JSON_TRUNCATED",
                 "raw_arguments": str(tc_obj.get("raw_arguments") or "")[:200]},
                None, None, False, 0,
                {"reused": False, "loop_detected": False, "attempts": 0, "retries": 0,
                 "error_code": "ARG_JSON_TRUNCATED", "validation_errors": [],
                 "circuit_state": breaker.state_of(tc_obj["name"], circuit_scope)},
            )

        bad_any = any(
            (not isinstance(tc.get("arguments"), dict)) or tc.get("parse_error")
            for tc in tcs
        )
        all_ro = (
            parallel_readonly and len(tcs) > 1 and not bad_any
            and all((tools.get(tc["name"]) or {}).get("read_only") for tc in tcs)
            and all(str(tc.get("name") or "") != ESCALATE_TOOL_NAME for tc in tcs)
        )
        reused_flags = []
        if all_ro:
            guarded_res = execute_readonly_parallel(
                [(tc["name"], tc.get("arguments") or {}) for tc in tcs],
                tools, on_event=on_event, budget=guard_budget, trace=trace,
                span_id=span_id, tool_timeout_s=tool_t_lim, max_retries=tool_r_lim,
                circuit_breaker=breaker, loop_detector=loop_detector, max_workers=4,
                circuit_scope=circuit_scope,
            )
        else:
            guarded_res = []
            for tc in tcs:
                if (not isinstance(tc.get("arguments"), dict)) or tc.get("parse_error"):
                    guarded_res.append(_bad_arg_result(tc))
                elif tc["name"] == ESCALATE_TOOL_NAME and not can_escalate:
                    d_err = {"error": "重路由次数已达上限，无法再次逃生；请直接使用当前可用工具完成查证并作答",
                             "error_code": "ESCALATE_LIMIT"}
                    m_err = {"reused": False, "loop_detected": False, "attempts": 0,
                             "retries": 0, "error_code": "ESCALATE_LIMIT",
                             "validation_errors": [], "circuit_state": "CLOSED"}
                    guarded_res.append((d_err, None, None, False, 0, m_err))
                else:
                    guarded_res.append(execute_tool_with_guard(
                        tc["name"], tc.get("arguments") or {}, tools.get(tc["name"]),
                        on_event=on_event, budget=guard_budget, trace=trace, span_id=span_id,
                        tool_timeout_s=tool_t_lim, max_retries=tool_r_lim,
                        circuit_breaker=breaker, loop_detector=loop_detector,
                        circuit_scope=circuit_scope,
                    ))

        terminal_hit = None
        for tc, item in zip(tcs, guarded_res):
            data, note, extra, ok, lat, tmeta = item
            tool_retries += int(tmeta.get("retries") or 0)
            if tmeta.get("error_code") == "SCHEMA_VALIDATION_ERROR":
                schema_rejects += 1
            elif tmeta.get("error_code") == "CIRCUIT_OPEN":
                circuit_breaks += 1
            is_reused = bool(tmeta.get("reused"))
            is_loop = bool(tmeta.get("loop_detected"))
            name = tc["name"]
            tool = tools.get(name) or {}
            # R4③：同子步重复草稿拦截——semantic_key 相同即复用首次草稿
            sk = _semantic_key_of(data, extra) if (ok and not is_reused) else ""
            deduped = False
            obs_index = None
            if is_reused:
                pass
            elif sk and sk in draft_cache:
                data, note, extra, ok, obs_index = draft_cache[sk]
                deduped = True
                deduped_count += 1
            elif ok:
                observations.append(data)
                obs_index = len(observations) - 1
                if note and not tool.get("internal"):
                    notes.append(str(note))
                if sk:
                    draft_cache[sk] = (data, note, extra, ok, obs_index)
            clar_list = _clarifications_of(data, extra)
            clar = clar_list[0] if clar_list else None
            for _cl in clar_list:
                _append_unique_clar(clarifications, _cl)
            _emitted_clar_extra = (
                isinstance(extra, dict) and not deduped and not is_reused
                and (
                    (isinstance(extra.get("clarifications"), list) and bool(extra.get("clarifications")))
                    or isinstance(extra.get("clarification"), dict)
                )
            )
            if not deduped and not is_reused:
                _emit_extra(on_event, name, extra)
            if isinstance(extra, dict) and not is_reused:
                try:
                    ctx_ledger.add_active_slots(actions=[extra])
                except Exception:
                    pass
            if clar_list and not is_reused and not _emitted_clar_extra:
                for _cl in clar_list:
                    _emit(on_event, {"type": "clarification", "tool": name, "payload": {"clarification": _cl}})
            rec = {"step": len(steps) + 1, "thought": "", "tool": name, "args": tc["arguments"],
                   "ok": ok, "latency_ms": lat, "observation": data}
            _stamp_step_ctx(rec, span_id, tool)
            if tool.get("internal"):
                rec["internal"] = True
            if is_reused:
                rec["reused"] = True
            if is_loop:
                rec["loop_detected"] = True
            if is_loop or is_reused:
                dead_loop_hits += 1
            if deduped:
                rec["deduped"] = True
            if clar is not None:
                rec["clarification"] = clar
            eff_note = None if is_reused else note
            if not ok and not is_reused and not eff_note:
                eff_note = _format_failed_note(data, tmeta)
            _add_step(steps, rec, note=eff_note, obs_index=obs_index)
            _emit_step(on_event, rec)
            if is_cancelled():
                return _cancelled_failure()
            obs_text = ingest_fn(data)     # R3：首次入栈一次性定型裁剪，永不回改
            if is_loop or is_reused:
                obs_text += "\n【重复调用，已复用结果，请直接给出结论】"
            if deduped:
                obs_text += "\n【重复草稿，已复用首次草稿，请直接给出结论】"
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": obs_text})
            ask_clar = _ask_user_clarification(name, ok, data, extra, clar)
            if ask_clar is not None:
                # v9：不短路丢弃本轮已取到的读数据，标记强制无工具合成收尾
                force_final_synthesis = True
                synth_hint = _SYNTH_ASK_USER_HINT
            elif ok and tool.get("terminal"):
                terminal_hit = str(note or "")

        if is_cancelled():
            return _cancelled_failure()
        if hasattr(guard_budget, "wall_exhausted") and guard_budget.wall_exhausted():
            wall_out = True
            budget_out = True

        if force_final_synthesis:
            break
        if dead_loop_hits >= 2:
            force_final_synthesis = True
            synth_hint = _SYNTH_NO_TOOL_HINT
            break
        if terminal_hit is not None:
            res_fin = _finish_run(goal, terminal_hit, steps, tokens, started, observations, notes, prof, terminal=True, llm_calls=llm_calls, context_numbers=ctx_nums, context_ledger=ctx_ledger)
            return res_fin
        if wall_out or loop_detector.loop_breaks >= 4:
            if wall_out:
                budget_out = True
            break

    # ---- v9 无工具最终合成（ask_user / 死循环保护 / 步数耗尽），实时流式推送 delta ----
    if not is_cancelled() and (force_final_synthesis or not _budget_exhausted()):
        try:
            u = {}
            llm_calls += 1
            messages.append({"role": "user", "content": synth_hint})
            synth_delta_cb = (lambda ch: _emit(on_event, {"type": "delta", "text": ch})) if on_event is not None else None
            synth_resp = _call_chat_with_tools(
                prof, messages, [], purpose="agent", collect=u,
                reasoning_effort=eff_reasoning, decision_max_tokens=decision_max_tokens,
                deadline_at=llm_deadline, on_delta=synth_delta_cb,
            )
            if isinstance(synth_resp, dict):
                if u.get("ttfb_ms") is not None:
                    ttfb_list.append(int(u["ttfb_ms"]))
                _account_usage(u, ledger, token_budget, tokens, purpose="agent")
                synth_text = str(synth_resp.get("content") or "").strip()
                if synth_text:
                    _add_step(steps, {"step": len(steps) + 1, "thought": "无工具合成最终答复",
                                      "tool": None, "forced_final": True, "final": synth_text, "ok": True})
                    res_s = _finish_run(goal, synth_text, steps, tokens, started, observations, notes, prof,
                                        forced=False, llm_calls=llm_calls, context_numbers=ctx_nums,
                                        context_ledger=ctx_ledger)
                    res_s.setdefault("meta", {})["synthesized"] = True
                    return res_s
        except Exception:
            pass

    answer = _fallback_answer(notes, steps)
    _add_step(steps, {"step": len(steps) + 1, "tool": None, "fallback": True, "final": answer})
    res_fin = _finish_run(goal, answer, steps, tokens, started, observations, notes, prof, forced=True, llm_calls=llm_calls,
                          context_numbers=ctx_nums, context_ledger=ctx_ledger)
    return res_fin
