#!/usr/bin/env python3
"""数字接地单一事实来源：FactLedger / Claim 抽取与校验。

模型只负责理解人话与组织表达；回答里出现的每个业务数字都必须能回溯到：
- 工具成功观察里的结构化事实（排除 sql/hint/error/message 等过程文本整棵子树）；
- 已执行失败工具步骤的 error/message 文本（系统对真实查询的回应）；
- 系统上下文事实（今天日期、长对话历史、活跃/本轮草稿槽位、RequestFrame 显式约束）；
- 用户原话里的数字与安全算式；
- 由以上事实经确定性推导得到的值（计数/求和/差/积/商/百分比/万元换算）。

本模块纯标准库、无 IO；不依赖 agent/verifier，供两者与上层共同调用。
"""
import datetime as _dt
import math
import re
from dataclasses import dataclass, field


#: 成功观察里的「过程文本」字段：整棵子树都不是业务事实（SQL 的 id、报错单号等）。
NON_FACT_KEYS = {
    "sql", "hint", "error", "error_code", "message", "query",
    "prompt", "url", "download_url", "tool", "reason", "correction",
}

#: 槽位/草稿中明确属于业务数值的字段（结构化抽取；名称/备注等文本数字不入账）。
BIZ_NUMERIC_KEYS = {
    "qty", "quantity", "price", "unit_price", "unitPrice",
    "amount", "allPrice", "all_price", "total", "total_price", "totalPrice",
    "pay_amount", "payAmount", "deposit", "discount_money", "discount",
    "taxRate", "tax_rate", "actual_qty", "actualQty",
    "eachAmount", "each_amount", "stock", "safety_stock",
    "sold_qty", "suggest_qty", "cost", "cost_price", "rate",
}
_DATE_BILL_KEYS = {
    "oper_time", "date", "bill_time", "bill_no", "number",
    "delivery_date", "create_time", "order_no",
}
_SLOT_SKIP_KEYS = {
    "confirm_token", "before_hash", "semantic_key", "token", "id",
    "request_id", "idempotency_key", "name", "remark", "summary",
    "model", "title", "content", "slot_id", "slot_rev", "slot_op",
}


# ---------------------------------------------------------------------------
# 数值抽取（含千分位/小数/负数/中文数字）
# ---------------------------------------------------------------------------
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "叁": 3, "肆": 4, "伍": 5,
              "陆": 6, "柒": 7, "捌": 8, "玖": 9}
_CN_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000,
             "万": 10000, "亿": 100000000}
#: 必须含至少一个单位字（十/百/千/万/亿），否则「一律」「一共」这类词会被误判成数字
_CN_NUM_RE = re.compile(
    r"[零〇一二两三四五六七八九叁肆伍陆柒捌玖]*(?:[十拾百佰千仟万亿][零〇一二两三四五六七八九叁肆伍陆柒捌玖]*)+")
_ARABIC_NUM_RE = re.compile(r"(?<!\d)-?\d[\d,]*(?:\.\d+)?")


def _cn_to_float(seq):
    total, section, num = 0.0, 0.0, 0.0
    for ch in seq:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit >= 10000:
                section = (section + (num or 0)) * unit
                total += section
                section = 0.0
            else:
                section += (num or 1) * unit
            num = 0.0
    return round(total + section + num, 2)


def _norm_num(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    v = round(v, 2)
    return 0.0 if v == 0 else v


def extract_number_tokens(text):
    """返回 [(raw_token, numeric_value), ...]，保留原始写法用于 provenance。"""
    out = []
    s = str(text or "")
    for m in _ARABIC_NUM_RE.finditer(s):
        raw = m.group(0)
        try:
            val = round(float(raw.replace(",", "")), 2)
        except ValueError:
            continue
        if math.isfinite(val):
            out.append((raw, 0.0 if val == 0 else val))
    for m in _CN_NUM_RE.finditer(s):
        seq = m.group(0)
        val = _cn_to_float(seq)
        if val:
            out.append((seq, 0.0 if val == 0 else val))
    return out


def numbers_in(text):
    """抽出文本里所有数字（含千分位/小数/中文数字），按数值归一化。

    用 (?<!\\d)-? 避免把日期 "2026-11-25" 的 "-11"、"-25" 误当成负数。
    """
    return {v for _, v in extract_number_tokens(text)}


# ---------------------------------------------------------------------------
# 统一噪声剥离（答案声明抽取前执行）
# ---------------------------------------------------------------------------
_API_VERSION_RE = re.compile(r"/api/v\d+/")
_RISK_LEVEL_RE = re.compile(r"\bL[1-4]\b", re.I)
_LIST_ORDINAL_RE = re.compile(
    r"(?:^|(?<=[。；;：:\n]))\s*(?:\d{1,2}[.、](?!\d)|[（(]\d{1,2}[）)])\s*", re.MULTILINE)
_RANK_ORDINAL_RE = re.compile(r"第\s*\d{1,2}\s*(?:名|位|条|张|笔|步)?")
_CN_RANK_ORDINAL_RE = re.compile(
    r"第[零〇一二两三四五六七八九十百千万亿叁肆伍陆柒捌玖拾佰仟]{1,8}\s*(?:名|位|条|张|笔|步)?")
_DATETIME_RE = re.compile(
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|\d{4}年\d{1,2}月(?:\d{1,2}日)?"
    r"|\d{4}[-/]\d{1,2}(?!\d)"
    r"|\d{1,2}月\d{1,2}日"
    r"|\d{1,2}:\d{2}(?::\d{2})?"
)
_SLOT_NO_RE = re.compile(r"(?:槽位\s*#?|slot[_\s]*(?:index\s*=\s*)?|#)\s*\d+", re.I)
_MINUTES_RE = re.compile(r"\d+\s*分钟")
_TABLE_RANK_RE = re.compile(r"(?m)^\s*\|\s*\d{1,2}\s*\|")
_QUANTIFIER_NOISE_RE = re.compile(
    r"(?<!\d)\d+\s*(?:条|个|项)\s*(?:原则|规则|铁律|红线|边界|规定|限制|权限|要求|建议|步骤|说明|原因|注意|提示|功能|能力|模块|维度|方面|问题|选项|条件|场景|类型|字段|操作|要点|策略|方法|方案|区别|例子|示例|技巧)",
    re.I,
)
_RULE_NO_RE = re.compile(r"(?:规则|条款|格式|模板|接口)\s*(?:编号|号)?\s*[#:]?\s*\d+", re.I)


def strip_claim_noise(text):
    """剥离序号、排名、风险等级、API 版本、槽位号、日期时间、分钟与规则/权限计数等噪声。"""
    s = str(text or "")
    s = _API_VERSION_RE.sub("/api/v/", s)
    s = _RISK_LEVEL_RE.sub("L", s)
    s = _DATETIME_RE.sub(" ", s)
    s = _SLOT_NO_RE.sub(" ", s)
    s = _LIST_ORDINAL_RE.sub(" ", s)
    s = _RANK_ORDINAL_RE.sub("第名", s)
    s = _CN_RANK_ORDINAL_RE.sub("第名", s)
    s = _QUANTIFIER_NOISE_RE.sub(" ", s)
    s = _RULE_NO_RE.sub(" ", s)
    s = _TABLE_RANK_RE.sub("| |", s)
    s = _MINUTES_RE.sub(" ", s)
    return s


def answer_numbers_in(text):
    """从最终回答中抽取数字（统一噪声剥离后，含中文数字/负数/千分位）。"""
    return numbers_in(strip_claim_noise(text))


def extract_answer_claims(answer, numbers_in_fn=None, answer_numbers_in_fn=None):
    """抽取最终回答里的全部业务数字声明（去重排序）。"""
    txt = str(answer or "")
    vals = None
    if answer_numbers_in_fn is not None:
        try:
            vals = answer_numbers_in_fn(txt)
        except Exception:
            vals = None
    if vals is None and numbers_in_fn is not None:
        try:
            vals = numbers_in_fn(strip_claim_noise(txt))
        except Exception:
            vals = None
    if vals is None:
        vals = answer_numbers_in(txt)
    out = set()
    for v in vals or ():
        rv = _norm_num(v)
        if rv is not None:
            out.add(rv)
    return sorted(out)


# ---------------------------------------------------------------------------
# 展示变体（禁止伪 0；正负号不丢；abs 仅 observed/derived）
# ---------------------------------------------------------------------------
def display_variants(value, kind="observed", raw=""):
    try:
        raw_v = float(value)
    except (TypeError, ValueError):
        return frozenset()
    if not math.isfinite(raw_v):
        return frozenset()
    v = round(raw_v, 2)
    if v == 0:
        v = 0.0
    if kind in ("user_given", "failed_step"):
        return frozenset({v})
    allow_abs = kind in ("observed", "derived")
    av = abs(raw_v)
    out = {v}
    if allow_abs:
        out.add(0.0 if av == 0 else round(av, 2))

    def _add(cand, base_abs):
        try:
            c = float(cand)
        except (TypeError, ValueError):
            return
        if not math.isfinite(c):
            return
        if c == 0 and base_abs > 1e-9:
            return  # 禁止把非零值换算/四舍五入成伪 0
        out.add(0.0 if c == 0 else c)

    _add(round(raw_v, 1), av)
    _add(round(raw_v, 0), av)
    if allow_abs:
        _add(round(av, 1), av)
        _add(round(av, 0), av)
    # 万元展示换算：仅当绝对值 >= 10000（且不产生伪 0）
    if av >= 10000:
        w = av / 10000.0
        _add(round(w, 2), av)
        _add(round(w, 1), av)
        _add(round(w, 0), av)
    # 比例转百分比展示（0 < |v| <= 1 且 pct >= 1 才加整百分比；禁止伪 0）
    if 0 < av <= 1.0:
        pct = av * 100.0
        _add(round(pct, 2), av)
        _add(round(pct, 1), av)
        _add(round(pct, 0), av)
    return frozenset(out)


def add_display_variants(allow, value):
    """兼容旧接口：把合法业务数值及其安全展示形式加入集合。"""
    allow.update(display_variants(value, kind="observed"))


# ---------------------------------------------------------------------------
# 安全算式求值（禁止 eval；优先委托 kernel.safe_eval_arithmetic 单源）
# ---------------------------------------------------------------------------
def _fmt_value_text(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == int(f):
        return str(int(f))
    return ("%.4f" % f).rstrip("0").rstrip(".")


class _ExprParser(object):
    """极小的递归下降算术解析器：数字/括号/+-*/ 与百分号后缀。"""

    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0

    def _peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _take(self):
        tok = self._peek()
        if tok is not None:
            self.pos += 1
        return tok

    def parse(self):
        val = self._expr()
        if self._peek() is not None:
            raise ValueError("trailing token")
        return val

    def _expr(self):
        val = self._term()
        while self._peek() in ("+", "-"):
            op = self._take()
            rhs = self._term()
            val = val + rhs if op == "+" else val - rhs
        return val

    def _term(self):
        val = self._factor()
        while self._peek() in ("*", "/"):
            op = self._take()
            rhs = self._factor()
            if op == "*":
                val = val * rhs
            else:
                if abs(rhs) < 1e-15:
                    raise ZeroDivisionError("div0")
                val = val / rhs
        return val

    def _factor(self):
        tok = self._peek()
        if tok == "+":
            self._take()
            return self._factor()
        if tok == "-":
            self._take()
            return -self._factor()
        if tok == "(":
            self._take()
            val = self._expr()
            if self._take() != ")":
                raise ValueError("missing )")
        else:
            if tok is None or not re.match(r"^\d+(?:\.\d+)?$", tok):
                raise ValueError("expected number")
            self._take()
            val = float(tok)
        while self._peek() == "%":
            self._take()
            val = val / 100.0
        return val


def _normalize_expr_text(raw):
    s = str(raw or "").strip()
    # 中文运算符（先长词）
    s = s.replace("除以", "/")
    s = s.replace("×", "*").replace("÷", "/")
    s = s.replace("加", "+").replace("减", "-").replace("乘", "*")
    return s


def _local_safe_eval_arithmetic(raw):
    s = str(raw or "").strip()
    if not s or len(s) > 120:
        return None
    norm = _normalize_expr_text(s)
    tokens = re.findall(r"\d+(?:\.\d+)?|[()+\-*/%]", norm)
    if len(tokens) < 3 or len(tokens) > 40:
        return None
    leftover = re.sub(r"\d+(?:\.\d+)?|[()+\-*/%]", "", norm)
    if leftover.strip():
        return None
    if not any(t in ("+", "-", "*", "/") for t in tokens[1:-1]):
        return None
    if sum(1 for t in tokens if re.match(r"^\d", t)) < 2:
        return None
    try:
        val = _ExprParser(tokens).parse()
    except Exception:
        return None
    if not math.isfinite(val) or abs(val) > 1e15:
        return None
    val = round(val, 2)
    return {"raw": s, "value": 0.0 if val == 0 else val, "value_text": _fmt_value_text(val)}


def safe_eval_arithmetic(raw):
    """安全算式求值：优先使用 kernel.safe_eval_arithmetic（单源），缺失时本地兼容实现。"""
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        from .. import kernel as _kernel  # 惰性导入：kernel 可能尚未落地
    except Exception:
        _kernel = None
    fn = getattr(_kernel, "safe_eval_arithmetic", None) if _kernel is not None else None
    if callable(fn):
        try:
            res = fn(s)
        except Exception:
            res = None
        if isinstance(res, dict) and res.get("value") is not None:
            rv = _norm_num(res.get("value"))
            if rv is not None:
                return {
                    "raw": str(res.get("raw") or s),
                    "value": rv,
                    "value_text": str(res.get("value_text") or _fmt_value_text(rv)),
                }
        if res is None:
            # kernel 不认识中文运算符等写法时回落到本地解析器
            return _local_safe_eval_arithmetic(s)
        return None
    return _local_safe_eval_arithmetic(s)


_EXPR_ATOM = r"(?:\d+(?:\.\d+)?|\([^()]{1,40}\))"
_EXPR_CAND_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(" + _EXPR_ATOM
    + r"(?:\s*(?:\+|-|\*|/|×|÷|加|减|乘|除以)\s*" + _EXPR_ATOM + r")+%?)"
)
_RANGE_RE = re.compile(
    r"\d+(?:\.\d+)?\s*[-~至到]\s*\d+(?:\.\d+)?\s*(?:天|日|年|月|小时|分钟|秒|周|步|个|条|张|行|页|次)"
)


def _mask_expr_noise(text):
    s = str(text or "")
    s = _DATETIME_RE.sub(" ", s)
    s = _RANGE_RE.sub(" ", s)
    s = _API_VERSION_RE.sub(" ", s)
    s = _RISK_LEVEL_RE.sub(" ", s)
    s = _SLOT_NO_RE.sub(" ", s)
    return s


def parse_user_expressions(text):
    """从用户原话抽取安全算式并求值（最多 8 条）。"""
    masked = _mask_expr_noise(text)
    out = []
    for m in _EXPR_CAND_RE.finditer(masked):
        cand = m.group(1).strip()
        if not cand:
            continue
        res = safe_eval_arithmetic(cand)
        if res and res.get("value") is not None:
            out.append(res)
        if len(out) >= 8:
            break
    return out


# ---------------------------------------------------------------------------
# Fact / ClaimReport / FactLedger
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Fact:
    value: float
    raw: str = ""
    kind: str = "observed"
    source: str = ""
    formula: str = None
    unit: str = None
    display_forms: frozenset = frozenset()
    trusted: bool = False


@dataclass
class ClaimReport:
    ok: bool
    claims: list = field(default_factory=list)
    ungrounded: list = field(default_factory=list)
    missing_sorted: list = field(default_factory=list)


def _numeric_str(v):
    """把纯数字字符串（含千分位/负号）解析为 float；非纯数字返回 None。"""
    if not isinstance(v, str):
        return None
    t = v.strip().replace(",", "")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", t or ""):
        try:
            return float(t)
        except ValueError:
            return None
    return None


def collect_top_scalars(obj, out, depth=0, cap=24):
    """收集观察中的关键数值标量与列汇总值，用于跨观察 1 步/2 步确定性加减推导。"""
    if depth > 4 or obj is None or len(out) >= cap:
        return
    if isinstance(obj, dict):
        failed_step = bool(obj.get("__failed_step__"))
        for k, v in obj.items():
            if len(out) >= cap:
                return
            if k in NON_FACT_KEYS and not (failed_step and k in ("error", "message")):
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                if fv not in out:
                    out.append(fv)
            elif isinstance(v, str):
                nv = _numeric_str(v)
                if nv is not None and nv not in out:
                    out.append(nv)
            elif isinstance(v, dict):
                collect_top_scalars(v, out, depth + 1, cap=cap)
            elif isinstance(v, list):
                collect_top_scalars(v, out, depth + 1, cap=cap)
    elif isinstance(obj, list):
        col_sums = {}
        col_counts = {}
        for item in obj[:200]:
            if isinstance(item, dict):
                for k, v in item.items():
                    if k in NON_FACT_KEYS:
                        continue
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        fv = float(v)
                        if len(out) < cap and fv not in out:
                            out.append(fv)
                        col_sums[k] = col_sums.get(k, 0.0) + fv
                        col_counts[k] = col_counts.get(k, 0) + 1
                    elif isinstance(v, str):
                        nv = _numeric_str(v)
                        if nv is not None:
                            if len(out) < cap and nv not in out:
                                out.append(nv)
                            col_sums[k] = col_sums.get(k, 0.0) + nv
                            col_counts[k] = col_counts.get(k, 0) + 1
                    elif isinstance(v, (dict, list)) and len(out) < cap:
                        collect_top_scalars(v, out, depth + 1, cap=cap)
        for k, total in list(col_sums.items())[:8]:
            if len(out) >= cap:
                return
            if col_counts.get(k, 0) >= 2 and total not in out:
                out.append(total)


def _normalize_action_entries(entries):
    """把 action_draft/action_drafts/draft_events/events 等形态扁平为动作草稿列表。"""
    if isinstance(entries, dict):
        entries = [entries]
    out = []

    def walk(it):
        if hasattr(it, "to_dict"):
            try:
                it = it.to_dict()
            except Exception:
                pass
        if not isinstance(it, dict):
            return
        if isinstance(it.get("action_drafts"), list):
            for x in it["action_drafts"]:
                walk(x)
            return
        if isinstance(it.get("action_draft"), dict):
            walk(it["action_draft"])
            return
        if str(it.get("type") or "") in ("action_draft", "draft") and isinstance(it.get("payload"), dict):
            walk(it["payload"])
            return
        if isinstance(it.get("draft"), dict) and not any(
                k in it for k in ("payload", "items", "biz", "fields")):
            walk(it["draft"])
            return
        if any(k in it for k in ("payload", "items", "rows", "biz", "fields", "kind", "meta")):
            out.append(it)

    for e in entries or []:
        walk(e)
    return out


class FactLedger(object):
    """事实/推导/上下文/用户原话的唯一入账处。"""

    def __init__(self):
        self.facts = []
        self._values = set()
        self._fact_keys = set()
        self._obs_objects = []
        self._context_vals = []
        self._today_parts = []
        self._goal_text = ""
        self._cross_done = False

    # ---- 基础登记 ----
    def _register(self, fact):
        if not isinstance(fact, Fact):
            return
        key = (fact.value, fact.kind, fact.source, fact.formula, fact.raw, fact.trusted)
        if key in self._fact_keys:
            return
        self._fact_keys.add(key)
        self.facts.append(fact)
        for v in (fact.value, *tuple(fact.display_forms or ())):
            rv = _norm_num(v)
            if rv is not None:
                self._values.add(rv)

    def add(self, fact):
        if isinstance(fact, Fact):
            self._register(fact)

    def _add_value(self, value, kind="observed", source="", raw="", formula=None,
                   trusted=False, unit=None):
        try:
            raw_v = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(raw_v):
            return None
        v = _norm_num(raw_v)
        if v is None:
            return None
        forms = display_variants(raw_v, kind=kind, raw=raw)
        fact = Fact(value=v, raw=str(raw or ""), kind=str(kind or "observed"),
                    source=str(source or ""), formula=formula, unit=unit,
                    display_forms=forms, trusted=bool(trusted))
        self._register(fact)
        return fact

    def merge(self, other):
        if not isinstance(other, FactLedger):
            return
        for f in other.facts:
            self._register(f)
        for ob in other._obs_objects:
            self._obs_objects.append(ob)
        for cv in getattr(other, "_context_vals", []):
            if cv not in self._context_vals and len(self._context_vals) < 16:
                self._context_vals.append(cv)
        if not self._today_parts:
            self._today_parts = list(getattr(other, "_today_parts", []))
        if not self._goal_text:
            self._goal_text = str(getattr(other, "_goal_text", "") or "")
        self._cross_done = False

    # ---- 观察 / 失败步骤 ----
    def add_failed_step(self, step):
        """失败工具步骤的 error/message 是系统对真实查询的回应，作为可信事实入账。

        支持两种入口：完整 step（ok is False 且带 tool）与 `_grounding_pool` 扁平项
        （带 `__failed_step__=True`，按 `{"ok": False, "observation": flat}` 语义）。
        """
        if not isinstance(step, dict):
            return
        is_flat = step.get("__failed_step__") is True
        if not is_flat:
            if not (step.get("ok") is False and step.get("tool")):
                return
        source = str(step.get("tool") or "failed_step")
        texts = []
        for key in ("error", "message"):
            val = step.get(key)
            if isinstance(val, str):
                texts.append(val)
        obs = step.get("observation")
        if isinstance(obs, dict):
            for key in ("error", "message"):
                val = obs.get(key)
                if isinstance(val, str):
                    texts.append(val)
        for text in texts:
            for raw, val in extract_number_tokens(text):
                self._add_value(val, kind="failed_step", source=source, raw=raw, trusted=True)

    def add_observation(self, obj, source="observation", trusted=False):
        if obj is None:
            return
        if isinstance(obj, dict) and obj.get("__failed_step__") is True:
            self.add_failed_step(obj)
            return
        self._obs_objects.append(obj)
        self._cross_done = False
        self._ingest_observation(obj, source=source, depth=0, trusted=trusted)

    def _ingest_observation(self, obj, source="observation", depth=0, trusted=False):
        if depth > 6 or obj is None:
            return
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            self._add_value(obj, kind="observed", source=source, raw=str(obj), trusted=trusted)
            return
        if isinstance(obj, str):
            for raw, val in extract_number_tokens(obj):
                self._add_value(val, kind="observed", source=source, raw=raw, trusted=trusted)
            return
        if isinstance(obj, dict):
            if obj.get("__failed_step__") is True:
                self.add_failed_step(obj)
                return
            nums = []
            for k, v in obj.items():
                ks = str(k)
                if ks in NON_FACT_KEYS:
                    continue  # 过程文本整棵子树排除
                path = "%s.%s" % (source, ks)
                if isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)):
                    self._add_value(v, kind="observed", source=path, raw=str(v), trusted=trusted)
                    nums.append(float(v))
                elif isinstance(v, str):
                    nv = _numeric_str(v)
                    for raw, val in extract_number_tokens(v):
                        self._add_value(val, kind="observed", source=path, raw=raw, trusted=trusted)
                    if nv is not None:
                        nums.append(nv)
                elif isinstance(v, (dict, list)):
                    self._ingest_observation(v, source=path, depth=depth + 1, trusted=trusted)
            # 同对象内两两推导：加减、乘积、商、百分比
            if 2 <= len(nums) <= 8:
                for i in range(len(nums)):
                    a = nums[i]
                    for j in range(i + 1, len(nums)):
                        b = nums[j]
                        self._add_value(a + b, kind="derived", source=source,
                                        formula="%s+%s" % (a, b), trusted=trusted)
                        self._add_value(a - b, kind="derived", source=source,
                                        formula="%s-%s" % (a, b), trusted=trusted)
                        self._add_value(a * b, kind="derived", source=source,
                                        formula="%s*%s" % (a, b), trusted=trusted)
                        if abs(b) > 1e-9:
                            self._add_value(a / b, kind="derived", source=source,
                                            formula="%s/%s" % (a, b), trusted=trusted)
                            self._add_value(a * 100.0 / b, kind="derived", source=source,
                                            formula="%s*100/%s" % (a, b), trusted=trusted)
                        if abs(a) > 1e-9:
                            self._add_value(b / a, kind="derived", source=source,
                                            formula="%s/%s" % (b, a), trusted=trusted)
                            self._add_value(b * 100.0 / a, kind="derived", source=source,
                                            formula="%s*100/%s" % (b, a), trusted=trusted)
            return
        if isinstance(obj, list):
            n_items = len(obj)
            self._add_value(n_items, kind="derived", source=source,
                            formula="count(%s)" % source, trusted=trusted)
            col_sums = {}
            col_counts = {}
            for item in obj[:200]:
                self._ingest_observation(item, source=source, depth=depth + 1, trusted=trusted)
                if isinstance(item, dict):
                    for k, v in item.items():
                        ks = str(k)
                        if ks in NON_FACT_KEYS:
                            continue
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            col_sums[ks] = col_sums.get(ks, 0.0) + float(v)
                            col_counts[ks] = col_counts.get(ks, 0) + 1
                        elif isinstance(v, str):
                            nv = _numeric_str(v)
                            if nv is not None:
                                col_sums[ks] = col_sums.get(ks, 0.0) + nv
                                col_counts[ks] = col_counts.get(ks, 0) + 1
                        elif isinstance(v, dict):
                            for nk, nv in v.items():
                                if str(nk) in NON_FACT_KEYS:
                                    continue
                                if isinstance(nv, (int, float)) and not isinstance(nv, bool):
                                    ck = "%s.%s" % (ks, nk)
                                    col_sums[ck] = col_sums.get(ck, 0.0) + float(nv)
                                    col_counts[ck] = col_counts.get(ck, 0) + 1
                                elif isinstance(nv, str):
                                    fv = _numeric_str(nv)
                                    if fv is not None:
                                        ck = "%s.%s" % (ks, nk)
                                        col_sums[ck] = col_sums.get(ck, 0.0) + fv
                                        col_counts[ck] = col_counts.get(ck, 0) + 1
            sum_vals = []
            for k, total in list(col_sums.items())[:12]:
                if col_counts.get(k, 0) >= 2:
                    self._add_value(total, kind="derived", source=source,
                                    formula="sum(%s)" % k, trusted=trusted)
                    sum_vals.append(total)
            if 2 <= len(sum_vals) <= 8:
                for i in range(len(sum_vals)):
                    for j in range(i + 1, len(sum_vals)):
                        self._add_value(sum_vals[i] + sum_vals[j], kind="derived", source=source,
                                        formula="colsum+", trusted=trusted)
                        self._add_value(sum_vals[i] - sum_vals[j], kind="derived", source=source,
                                        formula="colsum-", trusted=trusted)
            # 行级任意子集合计（如按月份/区域小计）：<=12 行的数值列做 2^n 子集和推导
            if 2 <= len(obj) <= 12:
                col_vals = {}
                for item in obj:
                    if not isinstance(item, dict):
                        continue
                    for k, v in item.items():
                        ks = str(k)
                        if ks in NON_FACT_KEYS:
                            continue
                        nv = _numeric_str(v) if isinstance(v, str) else (
                            float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
                        if nv is not None:
                            col_vals.setdefault(ks, []).append(nv)
                for k, vals in col_vals.items():
                    if len(vals) >= 2:
                        sums = {0.0}
                        for val in vals:
                            sums |= {round(x + val, 4) for x in list(sums)}
                        for sm in sums:
                            if sm != 0.0:
                                self._add_value(sm, kind="derived", source=source,
                                                formula="subset_sum(%s)" % k, trusted=trusted)

    def derive_all(self):
        """跨观察确定性推导（1 步/2 步加减）；幂等。"""
        if self._cross_done:
            return
        self._cross_done = True
        top_nums = []
        for obs in self._obs_objects:
            if isinstance(obs, dict) and obs.get("__failed_step__") is True:
                continue
            collect_top_scalars(obs, top_nums, cap=24)
        ratios = []
        n_top = len(top_nums)
        for i in range(n_top):
            a = top_nums[i]
            for j in range(i + 1, n_top):
                b = top_nums[j]
                self._add_value(a + b, kind="derived", source="cross_observation", formula="cross+")
                self._add_value(a - b, kind="derived", source="cross_observation", formula="cross-")
                self._add_value(b - a, kind="derived", source="cross_observation", formula="cross-")
                self._add_value(a * b, kind="derived", source="cross_observation", formula="cross*")
                if abs(b) > 1e-9:
                    r1 = a / b
                    self._add_value(r1, kind="derived", source="cross_observation", formula="cross/")
                    self._add_value(a * 100.0 / b, kind="derived", source="cross_observation", formula="cross%")
                    self._add_value((a - b) * 100.0 / b, kind="derived", source="cross_observation", formula="cross_diff%")
                    ratios.append(r1)
                if abs(a) > 1e-9:
                    r2 = b / a
                    self._add_value(r2, kind="derived", source="cross_observation", formula="cross/")
                    self._add_value(b * 100.0 / a, kind="derived", source="cross_observation", formula="cross%")
                    self._add_value((a - b) * 100.0 / a, kind="derived", source="cross_observation", formula="cross_diff%")
                    ratios.append(r2)
        time_intent = bool(re.search(r"天|日|周|月|年|多久|够用|够卖|周转|日均", self._goal_text or ""))
        if time_intent:
            for v in top_nums[:16]:
                if abs(v) >= 1:
                    for div in (7.0, 30.0, 30.4, 365.0):
                        self._add_value(v / div, kind="derived", source="cross_observation", formula="time_conv")
            # 今天日号与观察值之间的确定性比值（如本月日均 = 月销量 / 已过天数）
            day_val = None
            if len(self._today_parts) >= 3:
                try:
                    day_val = float(self._today_parts[2])
                except (TypeError, ValueError):
                    day_val = None
            if day_val and day_val >= 1:
                for v in top_nums[:16]:
                    r1 = v / day_val
                    self._add_value(r1, kind="derived", source="context_observation", formula="day/")
                    ratios.append(r1)
            for r in ratios:
                if abs(r) < 1e-9:
                    continue
                for v in top_nums[:16]:
                    q = v / r
                    p = v * r
                    self._add_value(q, kind="derived", source="context_observation", formula="ctx_ratio/")
                    self._add_value(p, kind="derived", source="context_observation", formula="ctx_ratio*")
                    for x in (q, p):
                        if abs(x) >= 30:
                            self._add_value(x / 30.4, kind="derived", source="context_observation", formula="months")
                            self._add_value(x / 30.0, kind="derived", source="context_observation", formula="months")
        core_nums = top_nums[:10]
        n_core = len(core_nums)
        for i in range(n_core):
            a = core_nums[i]
            for j in range(i + 1, n_core):
                b = core_nums[j]
                ab_sum = a + b
                ab_diff = a - b
                ba_diff = b - a
                for k in range(j + 1, n_core):
                    c = core_nums[k]
                    for val in (ab_sum + c, ab_sum - c, ab_diff + c, ab_diff - c, ba_diff - c):
                        self._add_value(val, kind="derived", source="cross_observation",
                                        formula="cross2")

    # ---- 上下文事实 ----
    def add_context(self, numbers, source="context", trusted=True):
        if numbers is None:
            return
        self._cross_done = False
        if str(source or "") == "context:today":
            try:
                for _n in list(numbers):
                    self._today_parts.append(float(_n))
            except Exception:
                pass
        if isinstance(numbers, bool):
            return
        if isinstance(numbers, (int, float)):
            items = [numbers]
        elif isinstance(numbers, str):
            items = [v for _, v in extract_number_tokens(numbers)]
        elif isinstance(numbers, dict):
            items = list(numbers.values())
        else:
            try:
                items = list(numbers)
            except TypeError:
                items = [numbers]
        for n in items:
            if isinstance(n, bool):
                continue
            if isinstance(n, str):
                for raw, val in extract_number_tokens(n):
                    self._add_value(val, kind="context", source=source, raw=raw, trusted=trusted)
                    if trusted and val not in self._context_vals and len(self._context_vals) < 16:
                        self._context_vals.append(float(val))
                continue
            self._add_value(n, kind="context", source=source, raw=str(n), trusted=trusted)
            try:
                fv = float(n)
                if trusted and fv not in self._context_vals and len(self._context_vals) < 16:
                    self._context_vals.append(fv)
            except (TypeError, ValueError):
                pass

    def add_goal(self, goal):
        text = str(goal or "")
        if not text:
            return
        self._goal_text = (self._goal_text + " " + text).strip()
        self._cross_done = False
        for raw, val in extract_number_tokens(text):
            self._add_value(val, kind="user_given", source="goal", raw=raw)
        for expr in parse_user_expressions(text):
            raw = str(expr.get("raw") or "")
            val = expr.get("value")
            if val is None:
                continue
            vtext = str(expr.get("value_text") or _fmt_value_text(val))
            self._add_value(val, kind="derived", source="goal", raw=raw,
                            formula="user_expr(%s)=%s" % (raw, vtext))

    def add_explicit_facts(self, facts):
        if facts is None:
            return
        if hasattr(facts, "explicit_facts") and callable(getattr(facts, "explicit_facts")):
            try:
                facts = facts.explicit_facts()
            except Exception:
                return
        if isinstance(facts, dict):
            facts = [facts]
        for item in facts or []:
            if hasattr(item, "to_dict"):
                try:
                    item = item.to_dict()
                except Exception:
                    pass
            if isinstance(item, str):
                for raw, val in extract_number_tokens(item):
                    self._add_value(val, kind="user_given", source="explicit", raw=raw)
                continue
            if not isinstance(item, dict):
                if isinstance(item, (int, float)) and not isinstance(item, bool):
                    self._add_value(item, kind="user_given", source="explicit", raw=str(item))
                continue
            kind = str(item.get("kind") or ("context" if "numbers" in item else "user_given"))
            source = str(item.get("source") or "explicit")
            raw = item.get("raw")
            raw_s = str(raw) if raw is not None else ""
            val = item.get("value")
            sign = item.get("sign")
            unit = item.get("unit")
            if kind == "context":
                nums = item.get("numbers")
                if isinstance(nums, (list, tuple, set)):
                    self.add_context(nums, source=source, trusted=True)
                if val is not None:
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        self._add_value(val, kind="context", source=source, raw=raw_s, trusted=True, unit=unit)
                    else:
                        for r, v in extract_number_tokens(str(val)):
                            self._add_value(v, kind="context", source=source, raw=r, trusted=True, unit=unit)
                if raw_s:
                    for r, v in extract_number_tokens(raw_s):
                        self._add_value(v, kind="context", source=source, raw=r, trusted=True, unit=unit)
                continue
            if kind == "expression":
                num = None
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    num = float(val)
                elif val is not None and str(val).strip():
                    try:
                        num = float(str(val).strip())
                    except ValueError:
                        num = None
                if num is None and raw_s:
                    res = safe_eval_arithmetic(raw_s)
                    if res:
                        num = res.get("value")
                if num is not None:
                    v = _norm_num(num)
                    vtext = _fmt_value_text(v)
                    self._add_value(v, kind="derived", source=source, raw=raw_s,
                                    formula="user_expr(%s)=%s" % (raw_s or vtext, vtext),
                                    unit=unit)
                if raw_s:
                    for r, v in extract_number_tokens(raw_s):
                        self._add_value(v, kind="user_given", source=source, raw=r, unit=unit)
                continue
            if kind in ("date", "bill_no"):
                texts = []
                if raw is not None:
                    texts.append(str(raw))
                if val is not None:
                    texts.append(str(val))
                for t in texts:
                    for r, v in extract_number_tokens(t):
                        self._add_value(v, kind="user_given", source=source, raw=r)
                continue
            # 通用 user_given / 其它
            nums = item.get("numbers")
            if isinstance(nums, (list, tuple, set)):
                for n in nums:
                    if isinstance(n, (int, float)) and not isinstance(n, bool):
                        self._add_value(n, kind="user_given", source=source, raw=str(n))
                    else:
                        for r, v in extract_number_tokens(str(n)):
                            self._add_value(v, kind="user_given", source=source, raw=r)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                v = float(val)
                if sign in (-1, "-", "−", "负"):
                    if v > 0:
                        v = -v
                self._add_value(v, kind="user_given", source=source, raw=raw_s or str(v), unit=unit)
            elif val is not None:
                for r, v in extract_number_tokens(str(val)):
                    if sign in (-1, "-", "−", "负") and v > 0:
                        v = -v
                    self._add_value(v, kind="user_given", source=source, raw=r, unit=unit)
            elif raw_s:
                for r, v in extract_number_tokens(raw_s):
                    if sign in (-1, "-", "−", "负") and v > 0:
                        v = -v
                    self._add_value(v, kind="user_given", source=source, raw=r, unit=unit)

    def _ingest_context_object(self, obj, source="slot", depth=0):
        if depth > 6 or obj is None:
            return
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            self._add_value(obj, kind="context", source=source, raw=str(obj), trusted=True)
            return
        if isinstance(obj, str):
            return  # 槽位文本字段不入账（避免名称/备注里的规格数字）
        if isinstance(obj, list):
            self._add_value(len(obj), kind="derived", source=source,
                            formula="count(%s)" % source, trusted=True)
            for item in obj[:200]:
                self._ingest_context_object(item, source=source, depth=depth + 1)
            return
        if isinstance(obj, dict):
            nums = []
            for k, v in obj.items():
                ks = str(k)
                kl = ks.lower()
                if ks in _SLOT_SKIP_KEYS or kl in _SLOT_SKIP_KEYS or "token" in kl or "hash" in kl:
                    continue
                path = "%s.%s" % (source, ks)
                if ks in BIZ_NUMERIC_KEYS:
                    if isinstance(v, bool):
                        continue
                    if isinstance(v, (int, float)):
                        self._add_value(v, kind="context", source=path, raw=str(v), trusted=True)
                        nums.append(float(v))
                    elif isinstance(v, str):
                        try:
                            fv = float(v.strip())
                        except ValueError:
                            continue
                        self._add_value(fv, kind="context", source=path, raw=v, trusted=True)
                        nums.append(fv)
                elif ks in _DATE_BILL_KEYS and isinstance(v, str):
                    for raw, val in extract_number_tokens(v):
                        self._add_value(val, kind="context", source=path, raw=raw, trusted=True)
                elif isinstance(v, (dict, list)):
                    self._ingest_context_object(v, source=path, depth=depth + 1)
            if 2 <= len(nums) <= 8:
                for i in range(len(nums)):
                    a = nums[i]
                    for j in range(i + 1, len(nums)):
                        b = nums[j]
                        self._add_value(a + b, kind="derived", source=source, formula="slot+", trusted=True)
                        self._add_value(a - b, kind="derived", source=source, formula="slot-", trusted=True)
                        self._add_value(a * b, kind="derived", source=source, formula="slot*", trusted=True)
                        if abs(b) > 1e-9:
                            self._add_value(a / b, kind="derived", source=source, formula="slot/", trusted=True)
                            self._add_value(a * 100.0 / b, kind="derived", source=source,
                                            formula="slot%", trusted=True)
                        if abs(a) > 1e-9:
                            self._add_value(b / a, kind="derived", source=source, formula="slot/", trusted=True)
                            self._add_value(b * 100.0 / a, kind="derived", source=source,
                                            formula="slot%", trusted=True)

    def _add_action_draft(self, draft, source):
        if not isinstance(draft, dict):
            return
        meta = draft.get("meta")
        if isinstance(meta, dict):
            for mk in ("replace_slot", "slot_no", "slot_index"):
                mv = meta.get(mk)
                if isinstance(mv, (int, float)) and not isinstance(mv, bool):
                    self._add_value(mv, kind="context", source="%s.meta.%s" % (source, mk),
                                    raw=str(mv), trusted=True)
        payload = draft.get("payload")
        if isinstance(payload, (dict, list)):
            self._ingest_context_object(payload, source=source, depth=0)
            extra = {k: v for k, v in draft.items()
                     if k in BIZ_NUMERIC_KEYS or k in _DATE_BILL_KEYS}
            if extra:
                self._ingest_context_object(extra, source=source, depth=0)
        else:
            self._ingest_context_object(draft, source=source, depth=0)

    def add_active_slots(self, slots, actions=None):
        if isinstance(slots, dict):
            slots = [slots]
        for idx, slot in enumerate(slots or []):
            if hasattr(slot, "to_dict"):
                try:
                    slot = slot.to_dict()
                except Exception:
                    pass
            if not isinstance(slot, dict):
                continue
            source = "slot:%d" % idx
            si = slot.get("slot_index")
            if not isinstance(si, (int, float)) or isinstance(si, bool):
                for sk in ("slot", "slot_no", "slot_index"):
                    cand = slot.get(sk)
                    if isinstance(cand, (int, float)) and not isinstance(cand, bool):
                        si = cand
                        break
            if isinstance(si, (int, float)) and not isinstance(si, bool):
                self._add_value(si, kind="context", source=source, raw=str(si), trusted=True)
            else:
                self._add_value(idx, kind="context", source=source, raw=str(idx), trusted=True)
            draft = slot.get("action_draft") if isinstance(slot.get("action_draft"), dict) else None
            if draft is None and isinstance(slot.get("draft"), dict):
                draft = slot.get("draft")
            if draft is not None:
                self._add_action_draft(draft, source)
            elif isinstance(slot.get("payload"), (dict, list)) or any(
                    k in slot for k in BIZ_NUMERIC_KEYS):
                self._add_action_draft(slot, source)
        for action in _normalize_action_entries(actions):
            self._add_action_draft(action, "action")

    # ---- 查询与校验 ----
    def allow_set(self):
        self.derive_all()
        return set(self._values)

    def allows(self, value):
        rv = _norm_num(value)
        if rv is None:
            return False
        self.derive_all()
        return rv in self._values

    def claim_check(self, answer, numbers_in_fn=None, answer_numbers_in_fn=None):
        self.derive_all()
        claims = extract_answer_claims(answer, numbers_in_fn=numbers_in_fn,
                                       answer_numbers_in_fn=answer_numbers_in_fn)
        ungrounded = sorted({c for c in claims if c not in self._values})
        return ClaimReport(
            ok=not ungrounded,
            claims=claims,
            ungrounded=ungrounded,
            missing_sorted=list(ungrounded),
        )


# ---------------------------------------------------------------------------
# 上下文构造
# ---------------------------------------------------------------------------
def _today_date(now=None):
    try:
        from .. import kernel as _kernel
        fn = getattr(_kernel, "today", None)
        if callable(fn):
            try:
                d = fn(now)
                if isinstance(d, _dt.datetime):
                    return d.date()
                if isinstance(d, _dt.date):
                    return d
            except Exception:
                pass
    except Exception:
        pass
    if isinstance(now, _dt.datetime):
        return now.date()
    if isinstance(now, _dt.date):
        return now
    if isinstance(now, str) and now.strip():
        try:
            return _dt.date.fromisoformat(now.strip()[:10])
        except ValueError:
            pass
    return _dt.date.today()


def today_numbers(now=None):
    d = _today_date(now)
    out = set()
    for part in (d.year, d.month, d.day):
        out.add(round(float(part), 2))
    return out


def history_context_numbers(history, max_turns=4):
    """兼容旧接口：从最近 max_turns 轮的助手回复中提取已核实数字。"""
    out = set()
    if not history:
        return out
    seen_asst = 0
    for m in reversed(list(history)[-(max_turns * 2):]):
        if not isinstance(m, dict):
            continue
        if str(m.get("role") or "") != "assistant":
            continue
        content = str(m.get("content") or "")
        if content:
            out |= numbers_in(content)
        seen_asst += 1
        if seen_asst >= max_turns:
            break
    return out


def _add_history_facts(ledger, history, max_messages=60, max_chars=20000):
    if not history:
        return
    msgs = list(history)[-max_messages:]
    used = 0
    for m in msgs:
        if isinstance(m, dict):
            role = str(m.get("role") or "")
            content = m.get("content")
        else:
            role = ""
            content = m
        if not isinstance(content, str):
            content = str(content or "")
        if not content:
            continue
        if used + len(content) > max_chars:
            content = content[: max(0, max_chars - used)]
        used += len(content)
        if role == "user":
            for raw, val in extract_number_tokens(content):
                ledger._add_value(val, kind="user_given", source="history:user", raw=raw)
        elif role == "assistant":
            for raw, val in extract_number_tokens(content):
                ledger._add_value(val, kind="context", source="history:assistant",
                                  raw=raw, trusted=True)
        if used >= max_chars:
            break


def _try_request_frame_facts():
    try:
        from .. import request_frame as _rfmod
    except Exception:
        return None
    fn = getattr(_rfmod, "current_request_frame", None)
    if not callable(fn):
        return None
    try:
        rf = fn()
    except Exception:
        return None
    if rf is None:
        return None
    ef = getattr(rf, "explicit_facts", None)
    if callable(ef):
        try:
            return ef()
        except Exception:
            return None
    return None


def _try_slot_binder_facts(active_slots=None, current_actions=None):
    try:
        from .. import slot_binder as _sbmod
    except Exception:
        return None
    fn = getattr(_sbmod, "current_slot_binder", None)
    if not callable(fn):
        return None
    try:
        binder = fn()
    except Exception:
        return None
    if binder is None:
        return None
    cf = getattr(binder, "context_facts", None)
    if callable(cf):
        try:
            return cf(active_slots, current_actions)
        except TypeError:
            try:
                return cf()
            except Exception:
                return None
        except Exception:
            return None
    cn = getattr(binder, "context_numbers", None)
    if callable(cn):
        try:
            return cn(active_slots, current_actions)
        except TypeError:
            try:
                return cn()
            except Exception:
                return None
        except Exception:
            return None
    return None


def _ingest_binder_facts(ledger, entries):
    if entries is None:
        return
    if isinstance(entries, dict):
        entries = [entries]
    if isinstance(entries, (int, float)) and not isinstance(entries, bool):
        ledger.add_context([entries], source="slot_binder", trusted=True)
        return
    if isinstance(entries, (set, frozenset, tuple)):
        ledger.add_context(entries, source="slot_binder", trusted=True)
        return
    if not isinstance(entries, list):
        return
    for entry in entries:
        if isinstance(entry, dict):
            if any(k in entry for k in ("value", "raw", "numbers", "kind")):
                ledger.add_explicit_facts([entry])
            else:
                ledger._ingest_context_object(entry, source="slot_binder", depth=0)
        elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
            ledger.add_context([entry], source="slot_binder", trusted=True)


def build_context_ledger(*, goal="", history=None, active_actions=None,
                         actions=None, action_slots=None, draft_events=None,
                         explicit_facts=None, context_numbers=None, now=None):
    """构造系统上下文事实账本：今天日期、长对话历史、活跃/本轮草稿槽位、显式约束与用户算式。"""
    ledger = FactLedger()
    d = _today_date(now)
    ledger.add_context([d.year, d.month, d.day], source="context:today", trusted=True)
    _add_history_facts(ledger, history)
    ledger.add_active_slots(active_actions, actions=actions)
    ledger.add_active_slots(action_slots, actions=draft_events)
    if context_numbers is not None:
        ledger.add_context(context_numbers, source="context", trusted=True)
    if explicit_facts is None:
        explicit_facts = _try_request_frame_facts()
    if explicit_facts is not None:
        ledger.add_explicit_facts(explicit_facts)
    # 消费 state 提供的 SlotBinder 结构化上下文（惰性导入；缺失回退空）
    binder_facts = _try_slot_binder_facts(active_actions or None, actions or None)
    _ingest_binder_facts(ledger, binder_facts)
    if goal:
        ledger.add_goal(str(goal))
    return ledger


def ledger_from_observations(observations, *, failed_steps=None, goal="",
                             context_ledger=None, explicit_facts=None):
    """从观察池 + 失败步骤 + 上下文/显式事实构造账本，并完成确定性推导。"""
    ledger = FactLedger()
    if isinstance(context_ledger, FactLedger):
        ledger.merge(context_ledger)
    if explicit_facts is not None:
        ledger.add_explicit_facts(explicit_facts)
    if goal:
        ledger.add_goal(str(goal))
    for obj in observations or []:
        if isinstance(obj, dict) and obj.get("__failed_step__") is True:
            ledger.add_failed_step(obj)
        else:
            ledger.add_observation(obj)
    for step in failed_steps or []:
        ledger.add_failed_step(step)
    ledger.derive_all()
    return ledger


__all__ = [
    "NON_FACT_KEYS",
    "BIZ_NUMERIC_KEYS",
    "Fact",
    "ClaimReport",
    "FactLedger",
    "numbers_in",
    "extract_number_tokens",
    "strip_claim_noise",
    "answer_numbers_in",
    "extract_answer_claims",
    "display_variants",
    "add_display_variants",
    "safe_eval_arithmetic",
    "parse_user_expressions",
    "collect_top_scalars",
    "today_numbers",
    "history_context_numbers",
    "build_context_ledger",
    "ledger_from_observations",
]
