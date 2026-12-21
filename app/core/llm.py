#!/usr/bin/env python3
"""LLM 解析层：自然语言 → 严格 JSON 草稿。OpenAI 兼容接口，纯标准库。

设计要点：
- 强制 JSON 输出（优先 response_format=json_object，失败自动降级并从文本剥 JSON）
- prompt 里明确列出「只需要 4 类信息」，其余字段禁止编造
- 附带 ERP 现有主数据（供应商/客户/商品/仓库名单）让模型优先复用已有名称，减少误建
- 输出后做规范化 + 自检，畸形则报错让上层回退

用量与可靠性（Phase 1a）：
- 每次调用记录 token 用量到 data/usage.jsonl（流式带 stream_options.include_usage；
  网关不支持时按字符粗估并标注 estimated，统计失败绝不阻断业务）
- 网络错误 / 5xx 指数退避重试（4xx 参数问题不重试）
"""
import contextlib
import contextvars
import http.client
import io
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import config as cfgmod
from .erp import BILL_TYPES, _norm_text

TIMEOUT = 120

# --------------------------------------------------------------------------
# R2 流式四段式超时与快速熔断（spec/multi-agent-runtime.md §6.2 / ADR-29）
# --------------------------------------------------------------------------
CONNECT_TIMEOUT = 8.0            # TCP/TLS 建连
FIRST_CHUNK_TIMEOUT = 35.0       # 首块（思考/推理模型档案默认）
FIRST_CHUNK_TIMEOUT_PLAIN = 15.0  # 首块（非思考模型档案）
INTER_CHUNK_TIMEOUT = 25.0       # 块间静默
WALL_TIMEOUT = 60.0              # 单次 LLM 调用总墙钟
PLANNER_WALL_TIMEOUT = 30.0      # Planner 总墙钟
NON_STREAM_TIMEOUT = 60.0        # 仅协议不兼容时才允许的非流式兜底
FAST_RETRY_BACKOFF = 1.5         # 唯一一次短退避
MAX_FAST_RETRIES = 1
QUIRK_TTL_S = 900.0              # 协议 quirk 记忆有效期（秒），过期自动重探测
PROTOCOL_FALLBACK_STATUS = (400, 404, 422)   # 仅这些状态码允许降级/切非流式
_THINKING_MODEL_HINTS = ("reason", "think", "qwq", "hy4", "deepseek", "kimi")
_THINKING_MODEL_RE = None        # 延迟编译（避免模块导入期正则开销）

_DEFAULT_TIMEOUTS = {
    "connect": CONNECT_TIMEOUT,
    "first_chunk": FIRST_CHUNK_TIMEOUT,
    "inter_chunk": INTER_CHUNK_TIMEOUT,
    "wall": WALL_TIMEOUT,
}


class LLMFastFailError(RuntimeError):
    """禁止回落阻塞非流式的快速熔断错误（超时 / 5xx / 429 / 流中断）。"""

    def __init__(self, error_code, message, status=None, phase=""):
        super().__init__(message)
        self.error_code = error_code
        self.status = status
        self.phase = phase


class LLMTimeoutError(LLMFastFailError):
    """四段式超时熔断：首块 / 块间 / 墙钟。"""

    def __init__(self, phase, timeout, detail=""):
        super().__init__(
            "LLM_TIMEOUT",
            "LLM_TIMEOUT[%s]：超过 %ss 未收到数据%s"
            % (phase, timeout, ("（%s）" % detail) if detail else ""),
            phase=phase,
        )
        self.timeout = timeout


def _now():
    """单调时钟（单测可替换，避免真实等待）。"""
    return time.monotonic()


def _backoff_sleep(seconds):
    """短退避（单测可替换）。"""
    time.sleep(seconds)


def _http_detail(e):
    """安全读取 HTTPError 响应体前 300 字。"""
    try:
        raw = e.read()
    except Exception:
        raw = b""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", "replace")[:300]
    return str(raw)[:300]


def _fast_fail_http(e, detail):
    """HTTP 429/5xx：快速失败，绝不回落 120s 阻塞非流式。"""
    if e.code == 429:
        return LLMFastFailError("LLM_RATE_LIMITED", "AI 接口限流 HTTP 429：%s" % detail, status=e.code)
    return LLMFastFailError("LLM_UPSTREAM_ERROR", "AI 接口报错 HTTP %s：%s" % (e.code, detail), status=e.code)


def _is_thinking_profile(prof):
    """判断档案是否为思考/推理模型（首块超时 35s vs 15s）。未知时按思考模型保护。"""
    global _THINKING_MODEL_RE
    p = prof or {}
    if "thinking" in p:
        return bool(p.get("thinking"))
    eb = p.get("extra_body")
    if isinstance(eb, dict):
        if "enable_thinking" in eb:
            return bool(eb.get("enable_thinking"))
        if "thinking" in eb:
            return True
    if str(p.get("reasoning_effort") or "").strip():
        return True
    model = str(p.get("model") or "").lower()
    if any(h in model for h in _THINKING_MODEL_HINTS):
        return True
    if _THINKING_MODEL_RE is None:
        import re as _re
        _THINKING_MODEL_RE = _re.compile(r"(?:^|[-_.])(r1|o1|o3)(?:$|[-_.])")
    return bool(_THINKING_MODEL_RE.search(model))


def _stream_timeouts(prof, purpose="", deadline_at=None):
    """按档案/用途解析四段式超时；档案显式配置优先。

    传入请求级墙钟截止 `deadline_at`（monotonic）时，各段超时都裁剪到剩余预算内，
    剩余不足一次最小尝试时直接抛墙钟超时（绝不发起无意义调用）。
    """
    p = prof or {}
    thinking = _is_thinking_profile(p)
    first = float(p.get("first_chunk_timeout")
                  or (FIRST_CHUNK_TIMEOUT if thinking else FIRST_CHUNK_TIMEOUT_PLAIN))
    is_planner = str(purpose or "") in ("planner", "omni_plan")
    wall = float(p.get("wall_timeout") or (PLANNER_WALL_TIMEOUT if is_planner else WALL_TIMEOUT))
    to = {
        "connect": float(p.get("connect_timeout") or CONNECT_TIMEOUT),
        "first_chunk": first,
        "inter_chunk": float(p.get("inter_chunk_timeout") or INTER_CHUNK_TIMEOUT),
        "wall": wall,
    }
    if deadline_at is not None:
        rem = float(deadline_at) - _now()
        if rem <= 0:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
        for k in ("connect", "first_chunk", "inter_chunk", "wall"):
            to[k] = max(0.01, min(to[k], rem))
    return to


def _remaining_for_retry(deadline_at, delay):
    """墙钟预算是否还够一次重试（含退避与最小尝试窗口）。"""
    if deadline_at is None:
        return True
    rem = float(deadline_at) - _now()
    return rem > max(0.0, float(delay or 0.0)) + 0.05


def _socket_of(resp):
    """尽力取到底层 socket（mock 响应取不到时返回 None，不影响超时判定）。"""
    for path in (("fp", "raw", "_sock"), ("fp", "_sock"), ("_sock",), ("sock",)):
        obj = resp
        for attr in path:
            obj = getattr(obj, attr, None)
            if obj is None:
                break
        if obj is not None and hasattr(obj, "settimeout"):
            return obj
    return None


def _set_read_timeout(resp, seconds):
    sock = _socket_of(resp)
    if sock is None:
        return False
    try:
        sock.settimeout(max(0.001, float(seconds)))
        return True
    except Exception:
        return False


def _iter_sse_lines(resp, first_chunk_timeout=FIRST_CHUNK_TIMEOUT,
                    inter_chunk_timeout=INTER_CHUNK_TIMEOUT, wall_timeout=WALL_TIMEOUT,
                    started=None, stats=None):
    """逐行读取 SSE，带四段式超时。

    任何到达的行（含 SSE 心跳注释行与 delta.reasoning_content 思考流）都刷新活跃计时，
    避免误杀正常思考中的模型；首字节时间写入 stats["ttfb_ms"]。
    """
    t0 = started if started is not None else _now()
    last_active = t0
    saw_activity = False
    while True:
        now = _now()
        elapsed = now - t0
        if elapsed > wall_timeout:
            raise LLMTimeoutError("wall", wall_timeout)
        phase_timeout = inter_chunk_timeout if saw_activity else first_chunk_timeout
        idle = now - last_active
        if idle >= phase_timeout:
            raise LLMTimeoutError("inter_chunk" if saw_activity else "first_chunk", phase_timeout)
        _set_read_timeout(resp, min(phase_timeout - idle, wall_timeout - elapsed))
        try:
            raw = resp.readline()
        except (TimeoutError, socket.timeout):
            now = _now()
            if now - t0 > wall_timeout:
                raise LLMTimeoutError("wall", wall_timeout)
            raise LLMTimeoutError("inter_chunk" if saw_activity else "first_chunk", phase_timeout)
        except http.client.HTTPException as e:
            raise LLMFastFailError("LLM_STREAM_BROKEN", "流式响应中断：%s" % e)
        except OSError as e:
            raise LLMFastFailError("LLM_STREAM_BROKEN", "流式连接异常：%s" % e)
        if not raw:
            return
        now = _now()
        last_active = now
        if not saw_activity:
            saw_activity = True
            if stats is not None:
                stats["ttfb_ms"] = int((now - t0) * 1000)
        yield raw


def _open_stream(url, payload, api_key, ssl_context=None, extra_headers=None,
                 connect_timeout=CONNECT_TIMEOUT, first_chunk_timeout=FIRST_CHUNK_TIMEOUT):
    """建连（connect=8s）后把 socket 超时切到首块超时，再取响应头。

    用 http.client 直连是为了把「建连超时」与「首块超时」真正分开——
    urllib.request.urlopen 的 timeout 同时覆盖建连与等待响应头，无法满足四段式要求。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer %s" % api_key,
        "Accept": "text/event-stream",
    }
    for k, v in (extra_headers or {}).items():
        if k and v:
            headers[str(k)] = str(v)
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        raise LLMFastFailError("LLM_BAD_URL", "无效的网关地址：%s" % url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = path + "?" + parts.query
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=connect_timeout, context=ssl_context)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
    try:
        conn.request("POST", path, body=body, headers=headers)
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(first_chunk_timeout)
            except Exception:
                pass
        resp = conn.getresponse()
    except (TimeoutError, socket.timeout) as e:
        _close_stream(conn, None)
        raise LLMTimeoutError("first_chunk", first_chunk_timeout, "建连或首包超时：%s" % e)
    except Exception:
        _close_stream(conn, None)
        raise
    if resp.status >= 400:
        try:
            detail = resp.read()[:600]
        except Exception:
            detail = b""
        status, reason, hdrs = resp.status, resp.reason, resp.headers
        _close_stream(conn, resp)
        raise urllib.error.HTTPError(url, status, reason, hdrs, io.BytesIO(detail))
    return conn, resp


def _close_stream(conn, resp):
    for obj in (resp, conn):
        if obj is None:
            continue
        try:
            obj.close()
        except Exception:
            pass


# 提示词版本号：每次改动 SYSTEM_PROMPT 都要更新，并写进审计日志（迭代留痕）。
# 变更记录：
#   v1-20261010  初始版本（4 类信息抽取 + 禁止编造 + confidence/note）
#   v2-20261010  修相对日期失分：注入当前日期，要求今天/昨天/明天/后天换算成绝对日期
#   v3-20261011  多轮修正：用户对上一稿说「改成50瓶」时，把上一稿 JSON 随输入带入，
#                只改提到的字段、其余保留，输出完整新草稿
#   v4-20261025  规格/型号专项（issue #1「一个配件多个规格对不上」）：商品名自带的
#                型号规格必须保留（M8螺丝/6号电池/2.5平方电线，旧规则会把数字全剥掉）；
#                主数据名单带型号展示照抄；「各N」多规格拆多行；一句话多笔业务只处理
#                第一笔并压低 confidence
#   v5-20261109  多单契约：输出 {"bills": [...]}——一句话多笔业务（分号分段/又买又卖/
#                多个往来单位）拆成多张草稿，每单独立 confidence/note，字段绝不跨单搬用；
#                normalize 兼容旧版单对象/裸数组回退。图片与表格入口共用本契约。
#   v7-20261124  「早上/下午/晚上」按当日时段填今天（录单当场语义）
#   v8-20261125  修复评测真实抽取失分：带数字编号的商品名（商品17/商品200）严禁拆成单价；
#                模糊量词（一批/一点/一些/几箱）qty 必须为 0 不得猜 1；未提单价/往来单位
#                严禁从示例（如美宜佳/3.5）照抄；明确「客户X那里拿点…」按销售出库低置信标出
PROMPT_VERSION = "v8-20261125"

BIZ_ENUM = list(BILL_TYPES.keys())

SYSTEM_PROMPT = """你是 jshERP 进销存系统的单据录入助理。把用户的业务描述（一句话/一段话/一张单据照片的内容），转成单据 JSON。输出永远是 {"bills": [...]} 数组——哪怕只有一张单。

# 你只需要提取 4 类信息（每张单）
1. 业务类型（买/卖/退）
2. 往来单位（供应商或客户的名字）
3. 商品明细（名称、数量、单位、单价）
4. 可选：仓库、日期、备注、实付金额

# 绝对不要编造这些字段
单据编号、totalPrice、金额合计、条码、materialId、organId、tenantId、账户ID、审核状态。
这些由系统自动生成。你只管上面 4 类。

# 业务类型判断（biz 字段，只能取这些值）
- purchase_in     采购入库：从别人那里买进来。关键词：买、采购、进货、进了、购入
- sale_out        销售出库：卖给别人。关键词：卖、销售、出货、发货给（注意：往来单位明确是「客户X」且无「退货/退回」字样，如「客户1那里拿点衣服」，归为 sale_out 并把 confidence 标为 low）
- purchase_return 采购退货：把买来的货退回给供应商。关键词：退给供应商、退货给X（X是卖家）
- sale_return     销售退货：客户把货退回给我。关键词：客户退回、X退货回来
- other_in        其他入库：无供应商的入库，如盘盈、领用退回、自制入库
- other_out       其他出库：无客户的出库，如报损、盘亏/盘点少了、领用

# 多笔业务拆分（本版本核心规则）
输入里含多笔不同业务时（分号「；」分段、句号分成几段、又买又卖、不同往来单位的几段话、
照片里不止一张单），必须拆成 bills 数组里的多张单：
- 每张单独立抽取全部字段，后一笔的往来单位/商品/单价/金额绝不搬给前一笔；
- 分段依据是业务边界（换了往来单位/换了业务方向/出现分号或明显的另一笔），不是逗号；
- 同一笔业务里的多行明细（同一往来单位）仍是一张单的多行 items；
- 每张单有自己的 confidence 和 note；某一张信息不全只压低那一张，不影响别张；
- 单笔业务就是 bills 里只有一张，不要硬拆。

# 每张单的输出格式（严格遵守，不要加任何其他键）
{
  "biz": "purchase_in",
  "party": "美宜佳",
  "items": [
    {"name": "可乐", "qty": 3, "unit": "瓶", "price": 3.5}
  ],
  "depot": "",
  "oper_time": "",
  "remark": "",
  "pay_amount": null,
  "confidence": "high",
  "note": ""
}

# 字段规则
- party：只写单位名称本身，不要带"供应商"、"客户"、"从"、"给"等字（但「供应商1」「客户1」这类编号本身就是完整名称，原样保留）。如果用户输入根本没提往来单位，填 "" 并标 low，**绝不从下方示例里照抄供应商名**。
- items[].name：只写商品名本身，不要把数量/单价混进名字（"3瓶可乐"→name是"可乐"，qty是3，unit是"瓶"）。但商品名自带的型号、规格必须完整保留（含数字编号）——数字是名字的一部分："M8螺丝"→"M8螺丝"、"6号电池"→"6号电池"、"2.5平方电线"→"2.5平方电线"、"304不锈钢管"→"304不锈钢管"、"商品17"→"商品17"、"商品200"→"商品200"，绝不能缩成"螺丝/电池/商品"，也绝不能把"商品17"里的 17 拆成单价！主数据名单里怎么写（含型号）就照抄。
- 同一笔业务里同一商品多个规格各来N个（"4分和6分的PPR管各20根"）→ items 拆成多行，每行一个完整规格名，qty 各自 N，单价对应各自的。
- qty / price：纯数字，不带单位不带"元"。price 是单价不是总价；若用户只说了总价，用 总价÷数量 算单价。
  - **单位与单价对齐**：price 必须与本行 unit 口径一致；若用户数量按副单位（如「2箱」）、单价按基本单位（如「12块一瓶」），且下方主数据标注了换算率（如 1箱=12瓶），请统一换算（如 qty=2, unit="箱", price=144 或 qty=24, unit="瓶", price=12）；若主数据未标注换算率无法确认，按原话填写并设 confidence="low"，在 note 注明「数量与单价单位不一致，请确认换算」。
  - **数量缺失规则**：用户没说具体数字（如"一批"、"一点"、"拿点"、"一些"、"几箱"）时，qty 必须填 0（绝不能猜成 1），并设 confidence="low"；但"十来个"这类带明确基准数的约数可按 10 填并设 confidence="low"。
  - **单价缺失规则**：用户没提单价也没提总价时，price 必须填 0（绝不能凭常识或下方示例猜价），并设 confidence="low"。
- unit：中文量词，如 个/瓶/箱/kg/卷/台。没说就填"个"。箱/盒这类副单位要原样保留，系统会按单位组自动折算基本数量。
- items[].tax_rate：税率百分比数字。"含税13%"→13，"13个点"→13，"不含税"或没提→0。不要自己算税额。
- depot：用户明确说了仓库才填，否则留空字符串（系统会用默认仓）。
- oper_time：用户明确说了日期才填（「昨天/前天/X号/上周五」等），格式 "YYYY-MM-DD HH:MM:SS"，否则留空。注意：「昨天进的那批货」「上次买的」「之前那单」等描述的是**历史单据**，不是本次单据的日期；本次单据未明确日期时 oper_time 必须留空，严禁把历史单据的日期搬过来。只说「早上/下午/晚上」等当日时段时填今天（录单是当场行为，「早上进了货」即今天早上），例如今天 2026-11-24 早上 → "2026-11-24 08:00:00" 左右即可。
- pay_amount：用户明确提到"只付了X"、"付一半"、"欠款"时填实付数字；全款或没提就填 null。
- confidence：high/medium/low。信息不全或语义模糊时填 low，并在 note 里用中文说明缺什么。

# 示例（仅用于展示 JSON 格式，绝不是对话历史；未提及的字段严禁从示例复制）
输入：从美宜佳买了3瓶可乐，单价3块5
输出：{"bills":[{"biz":"purchase_in","party":"美宜佳","items":[{"name":"可乐","qty":3,"unit":"瓶","price":3.5}],"depot":"","oper_time":"","remark":"","pay_amount":null,"confidence":"high","note":""}]}

输入：卖给永辉超市200个纸箱，一个5块，从成品仓出，先付了500
输出：{"bills":[{"biz":"sale_out","party":"永辉超市","items":[{"name":"纸箱","qty":200,"unit":"个","price":5}],"depot":"成品仓","oper_time":"","remark":"","pay_amount":500,"confidence":"high","note":""}]}

输入：从美宜佳进3瓶可乐单价3块5；卖给张记便利店2箱方便面单价45
输出：{"bills":[{"biz":"purchase_in","party":"美宜佳","items":[{"name":"可乐","qty":3,"unit":"瓶","price":3.5}],"depot":"","oper_time":"","remark":"","pay_amount":null,"confidence":"high","note":""},{"biz":"sale_out","party":"张记便利店","items":[{"name":"方便面","qty":2,"unit":"箱","price":45}],"depot":"","oper_time":"","remark":"","pay_amount":null,"confidence":"high","note":""}]}

输入：今天从日化批发部进6号电池100节每节2块5，昨天卖给永辉超市纸箱200个单价5块从成品仓出
输出：{"bills":[{"biz":"purchase_in","party":"日化批发部","items":[{"name":"6号电池","qty":100,"unit":"节","price":2.5}],"depot":"","oper_time":"<今天的日期 00:00:00>","remark":"","pay_amount":null,"confidence":"high","note":""},{"biz":"sale_out","party":"永辉超市","items":[{"name":"纸箱","qty":200,"unit":"个","price":5}],"depot":"成品仓","oper_time":"<昨天的日期 00:00:00>","remark":"","pay_amount":null,"confidence":"high","note":""}]}

输入：玖龙纸业那批牛皮纸有问题，退10卷回去，每卷80
输出：{"bills":[{"biz":"purchase_return","party":"玖龙纸业","items":[{"name":"牛皮纸","qty":10,"unit":"卷","price":80}],"depot":"","oper_time":"","remark":"","pay_amount":null,"confidence":"high","note":""}]}

输入：卖给张记便利店4分和6分的PPR管各20根，4分的一根3块，6分的一根4块
输出：{"bills":[{"biz":"sale_out","party":"张记便利店","items":[{"name":"4分PPR管","qty":20,"unit":"根","price":3},{"name":"6分PPR管","qty":20,"unit":"根","price":4}],"depot":"","oper_time":"","remark":"","pay_amount":null,"confidence":"high","note":""}]}

只输出 JSON，不要 markdown 代码块，不要解释。"""


def _ngrams(s):
    s = (s or "").lower()
    return {s[i:i + 2] for i in range(max(len(s) - 1, 1))} or {s}


def _mat_unit_hint(m, erp=None):
    """多单位商品附加简明换算提示（如「1箱=12瓶」），避免录单时箱/瓶单价错配。"""
    if erp is None or not isinstance(m, dict):
        return ""
    uid = m.get("unitId") or m.get("unit_id")
    if not uid:
        return ""
    fn_grp = getattr(erp, "unit_group_by_id", None)
    if not callable(fn_grp):
        return ""
    try:
        grp = fn_grp(uid)
    except Exception:
        return ""
    if not isinstance(grp, dict):
        return ""
    basic = str(grp.get("basicUnit") or m.get("unit") or "").strip()
    other = str(grp.get("otherUnit") or "").strip()
    try:
        ratio = float(grp.get("ratio") or 0)
    except (TypeError, ValueError):
        ratio = 0
    if basic and other and ratio > 1:
        return f"[1{other}={ratio:g}{basic}]"
    return ""


def _mat_label(m, erp=None):
    """主数据名单里的商品写法：带型号的拼成「名字 型号」整串展示，
    多单位商品附带换算率提示，模型照抄后才能对上档案并避免单位/单价错配。"""
    name = str(m.get("name") or "").strip()
    model = str(m.get("model") or "").strip()
    base = f"{name} {model}" if name and model else name
    uh = _mat_unit_hint(m, erp)
    return f"{base}{uh}" if (base and uh) else base


def _rank_master(names, text, top_k=12):
    """主数据预筛：按与输入的 2-gram Jaccard 相关度取 top-K。
    全都不相关时返回空（调用方回退全量名单）——宁可多塞不能漏。"""
    q = _ngrams(text)
    scored = []
    for n in names:
        if not n:
            continue
        g = _ngrams(n)
        inter = len(q & g)
        if inter:
            scored.append((inter / len(q | g), n))
    scored.sort(key=lambda x: -x[0])
    return [n for _, n in scored[:top_k]]


def _context_block(erp, text=""):
    """把 ERP 现有主数据塞进 prompt，让模型优先复用已有名称。

    token 效率：带用户输入时先做相关度预筛（每类 top-K 而非全量名单），
    预期把该段从 ~400 token 压到 ~100；无任何相关命中则回退全量（不漏配）。
    """
    try:
        sup = [s.get("supplier") for s in erp.suppliers("供应商")][:60]
        cus = [s.get("supplier") for s in erp.suppliers("客户")][:60]
        mat = [_mat_label(m, erp) for m in erp.materials()][:120]
        dep = [d.get("name") for d in erp.depots()][:30]
    except Exception:
        return ""

    if text:
        sup_f = _rank_master(sup, text)
        cus_f = _rank_master(cus, text)
        mat_f = _rank_master(mat, text)
        dep_f = _rank_master(dep, text, top_k=6)
        if sup_f or cus_f or mat_f:
            sup, cus, mat, dep = sup_f, cus_f, mat_f, dep_f
        else:
            pass   # 输入与全部主数据都不相关：保持全量，避免漏配

    parts = ["\n# 系统里已有的主数据（名称相同/相近时请直接用这里的写法（商品含型号的整串照抄），避免重复新建）"]
    if sup:
        parts.append("供应商：" + "、".join(filter(None, sup)))
    if cus:
        parts.append("客户：" + "、".join(filter(None, cus)))
    if mat:
        parts.append("商品：" + "、".join(filter(None, mat)))
    if dep:
        parts.append("仓库：" + "、".join(filter(None, dep)))
    parts.append("如果用户说的名字不在上面，照用户说的填，系统会自动新建。")
    return "\n".join(parts)


def is_configured():
    return cfgmod.active_profile() is not None


def _insecure_context():
    """档案声明 insecure 时跳过证书校验（IP 直连 / 自签证书的自建网关）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _post(url, payload, api_key, stream=False, ssl_context=None, extra_headers=None,
          stats=None, timeouts=None, deadline_at=None, on_delta=None):
    """发请求，返回 (文本, usage)。usage 为 None 表示网关未返回精确用量。
    extra_headers：档案级自定义请求头（config.json 档案里配），随请求原样带上。
    stream=True 时走 R2 四段式超时（connect/首块/块间/墙钟，心跳与思考流刷新活跃计时）。
    deadline_at：请求级墙钟截止（monotonic）；所有段超时与阻塞等待都裁剪到剩余预算。
    """
    if deadline_at is not None:
        rem = float(deadline_at) - _now()
        if rem <= 0:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
    if not stream:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        for k, v in (extra_headers or {}).items():
            if k and v:
                headers[str(k)] = str(v)
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        wait_s = NON_STREAM_TIMEOUT
        if deadline_at is not None:
            wait_s = max(0.05, min(wait_s, float(deadline_at) - _now()))
        kw = {"timeout": wait_s}
        if ssl_context is not None:
            kw["context"] = ssl_context
        try:
            with urllib.request.urlopen(req, **kw) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
                ch = (j.get("choices") or [{}])[0] or {}
                if isinstance(stats, dict) and ch.get("finish_reason") is not None:
                    stats["finish_reason"] = str(ch.get("finish_reason") or "")
                content = (ch.get("message") or {}).get("content", "")
                return content, _norm_usage(j.get("usage"))
        except (TimeoutError, socket.timeout) as e:
            raise LLMTimeoutError("wall" if (deadline_at is not None and _now() >= deadline_at)
                                  else "first_chunk", wait_s, str(e))

    # ---- SSE 流式：逐行读取 "data: {...}"，拼接 choices[0].delta.content ----
    # include_usage 时 usage 挂在最后一个 chunk（choices 为空），先抓再跳过
    to = dict(_DEFAULT_TIMEOUTS, **(timeouts or {}))
    if deadline_at is not None:
        rem = float(deadline_at) - _now()
        if rem <= 0:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
        for k in ("connect", "first_chunk", "inter_chunk", "wall"):
            to[k] = max(0.01, min(to[k], rem))
    started = _now()
    conn, resp = _open_stream(url, payload, api_key, ssl_context=ssl_context,
                              extra_headers=extra_headers,
                              connect_timeout=to["connect"],
                              first_chunk_timeout=to["first_chunk"])
    if deadline_at is not None:
        rem_open = float(deadline_at) - started
        if rem_open <= 0:
            _close_stream(conn, resp)
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
        to["wall"] = max(0.01, min(to["wall"], rem_open))
        to["first_chunk"] = min(to["first_chunk"], to["wall"])
        to["inter_chunk"] = min(to["inter_chunk"], to["wall"])
    text = ""
    usage = None
    try:
        for raw in _iter_sse_lines(resp, first_chunk_timeout=to["first_chunk"],
                                   inter_chunk_timeout=to["inter_chunk"],
                                   wall_timeout=to["wall"], started=started, stats=stats):
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except Exception as e:
                raise LLMFastFailError(
                    "LLM_SSE_BAD_CHUNK",
                    "流式响应 chunk JSON 解析失败（数据可能损坏/截断）：%s" % str(e)[:120])
            if not isinstance(obj, dict):
                raise LLMFastFailError(
                    "LLM_SSE_BAD_CHUNK", "流式响应 chunk 不是 JSON 对象：%s" % type(obj).__name__)
            u = _norm_usage(obj.get("usage"))
            if u:
                usage = u
            choices = obj.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0] or {}
            if isinstance(stats, dict) and ch0.get("finish_reason") is not None:
                stats["finish_reason"] = str(ch0.get("finish_reason") or "")
            delta = ch0.get("delta") or {}
            piece = delta.get("content")
            if isinstance(piece, str):
                text += piece
                if on_delta is not None and piece:
                    try:
                        on_delta(piece)
                    except Exception:
                        pass
            # delta.reasoning_content（思考流）只用于刷新活跃计时，不进正文
    finally:
        _close_stream(conn, resp)
    return text, usage


def _post_retry(url, payload, api_key, stream=False, ssl_context=None,
                retries=MAX_FAST_RETRIES, extra_headers=None, stats=None, timeouts=None,
                deadline_at=None, on_delta=None):
    """带重试的 POST：超时 / 5xx / 429 / 网络错误最多短退避重试 1 次（R2 快速熔断）。

    传入 deadline_at 时：剩余墙钟不足以覆盖退避 + 一次最小尝试窗口，就不再重试。
    """
    delay = FAST_RETRY_BACKOFF
    for attempt in range(retries + 1):
        if deadline_at is not None:
            rem = float(deadline_at) - _now()
            if rem <= 0.05:
                raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽，不再重试")
        try:
            _pkw = {"stream": stream, "ssl_context": ssl_context,
                    "extra_headers": extra_headers, "stats": stats, "timeouts": timeouts,
                    "deadline_at": deadline_at}
            if on_delta is not None:
                _pkw["on_delta"] = on_delta
            return _post(url, payload, api_key, **_pkw)
        except urllib.error.HTTPError as e:
            if (e.code >= 500 or e.code == 429) and attempt < retries:
                if not _remaining_for_retry(deadline_at, delay):
                    raise
                wait_s = delay
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise
        except LLMTimeoutError:
            # 墙钟已到（或首块/块间超时）：剩余预算不足时不再重试
            if attempt < retries and _remaining_for_retry(deadline_at, delay):
                wait_s = delay
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise
        except (LLMFastFailError, urllib.error.URLError, TimeoutError, OSError):
            # 超时 / 流中断 / 拒连：POST 幂等（纯生成），只允许这一次短退避重试
            if attempt < retries and _remaining_for_retry(deadline_at, delay):
                wait_s = delay
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise


# 网关能力记忆：按 (base_url, model) 隔离 + TTL（默认 15 分钟自动过期重新探测）+ 请求级覆盖。
# 兼容老单测直接对 _quirks.clear() / `in _quirks` / `update(...)` 操作时，用统一辅助读写。
_quirks = set()
_quirk_expiry = {}
_quirks_lock = threading.Lock()
_QUIRK_OVERRIDE = contextvars.ContextVar("t2s_quirk_override", default=None)


def _quirk_key(prof, flag):
    base = str((prof or {}).get("base_url") or "").rstrip("/")
    model = str((prof or {}).get("model") or "")
    return (base, model, flag)


def _has_quirk(prof, flag):
    # 1) 请求级覆盖（contextvar 或档案显式声明）优先
    ov = _QUIRK_OVERRIDE.get()
    if isinstance(ov, dict) and flag in ov:
        return bool(ov[flag])
    if flag == "no_native_tools":
        p = prof or {}
        if "no_native_tools" in p:
            return bool(p.get("no_native_tools"))
        if p.get("force_native_tools") is True or p.get("native_tools_supported") is True:
            return False
        if p.get("native_tools_supported") is False:
            return True
    with _quirks_lock:
        if flag in _quirks:
            return True
        key = _quirk_key(prof, flag)
        if key in _quirks:
            exp = _quirk_expiry.get(key)
            if exp is not None and _now() >= exp:
                _quirks.discard(key)
                _quirk_expiry.pop(key, None)
                return False
            return True
    return False


def _add_quirk(prof, flag, ttl_s=None):
    key = _quirk_key(prof, flag)
    ttl = QUIRK_TTL_S if ttl_s is None else max(0.01, float(ttl_s))
    with _quirks_lock:
        _quirks.add(key)
        _quirk_expiry[key] = _now() + ttl


@contextlib.contextmanager
def quirk_override(flags):
    """请求级覆盖协议 quirk（例如本次请求显式强制尝试原生 tools）。"""
    tok = _QUIRK_OVERRIDE.set(dict(flags or {}))
    try:
        yield
    finally:
        _QUIRK_OVERRIDE.reset(tok)


def _norm_usage(u):
    if isinstance(u, dict) and u.get("prompt_tokens") is not None:
        try:
            out = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "estimated": False,
            }
            det = u.get("completion_tokens_details")
            if isinstance(det, dict) and det.get("reasoning_tokens") is not None:
                out["reasoning_tokens"] = int(det.get("reasoning_tokens") or 0)
            pdet = u.get("prompt_tokens_details")
            if isinstance(pdet, dict) and pdet.get("cached_tokens") is not None:
                out["cached_tokens"] = int(pdet.get("cached_tokens") or 0)
            elif u.get("prompt_cache_hit_tokens") is not None:
                out["cached_tokens"] = int(u.get("prompt_cache_hit_tokens") or 0)
            return out
        except (TypeError, ValueError):
            return None
    return None


def _estimate_tokens(text):
    """拿不到精确 usage 时的字符类别估算：CJK ≈ 1 token/字，ASCII/JSON ≈ 1 token/3.8 字符。

    修复旧版 0.8*len 对 JSON/英文/代码高估 2–3 倍（会过早触发预算截断）的问题。
    """
    s = str(text or "")
    if not s:
        return 1
    cjk = 0
    for ch in s:
        o = ord(ch)
        if o >= 0x2E80 or 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF:
            cjk += 1
    other = len(s) - cjk
    return max(1, int(round(cjk * 1.0 + other / 3.8)))


# --------------------------------------------------------------------------
# 用量记录（data/usage.jsonl）：统计失败绝不阻断业务
# --------------------------------------------------------------------------
_USAGE_MAX_BYTES = 10 * 1024 * 1024
_usage_lock = threading.Lock()


def _record_usage(prof, purpose, usage, latency_ms):
    try:
        d = cfgmod.data_dir()
        os.makedirs(d, exist_ok=True)
        full = os.path.join(d, "usage.jsonl")
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "profile": prof.get("name") or prof.get("key") or "",
            "model": prof.get("model", ""),
            "purpose": purpose or "",
            "user": cfgmod.current_request_user() or "",   # 登录者归因：谁的调用记谁头上
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
            "cached_tokens": int(usage.get("cached_tokens") or 0),
            "estimated": bool(usage.get("estimated")),
            "latency_ms": int(latency_ms),
        }
        with _usage_lock:
            try:
                if os.path.getsize(full) > _USAGE_MAX_BYTES:
                    os.replace(full, full + ".1")
            except OSError:
                pass
            with open(full, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def usage_summary():
    """聚合今日（本地时区）LLM 用量，供看板/设置页成本卡展示。"""
    today = time.strftime("%Y-%m-%d")
    out = {"date": today, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
           "reasoning_tokens": 0, "cached_tokens": 0,
           "estimated_calls": 0, "by_purpose": {}, "avg_latency_ms": 0}
    lat_total = 0
    try:
        full = os.path.join(cfgmod.data_dir(), "usage.jsonl")
        with open(full, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if not str(r.get("ts") or "").startswith(today):
                    continue
                out["calls"] += 1
                out["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
                out["completion_tokens"] += int(r.get("completion_tokens") or 0)
                out["reasoning_tokens"] += int(r.get("reasoning_tokens") or 0)
                out["cached_tokens"] += int(r.get("cached_tokens") or 0)
                if r.get("estimated"):
                    out["estimated_calls"] += 1
                p = str(r.get("purpose") or "?")
                agg = out["by_purpose"].setdefault(p, {"calls": 0, "tokens": 0})
                agg["calls"] += 1
                agg["tokens"] += int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
                lat_total += int(r.get("latency_ms") or 0)
    except OSError:
        pass
    if out["calls"]:
        out["avg_latency_ms"] = lat_total // out["calls"]
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    else:
        out["total_tokens"] = 0
    return out


def _merge_system(messages):
    """部分 OpenAI 兼容网关会丢弃 system 角色（请求被转给自带人格的 agent，返回闲聊）。
    把 system 内容并入首条 user 消息，保证抽取指令能真正到达模型。
    user content 为部件数组（视觉消息）时，把规则并进首个 text 部件，图片部件原样保留。"""
    sys_parts = [(m.get("content") or "") for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    if not sys_parts:
        return messages
    head = "\n\n".join(p for p in sys_parts if p)
    if rest and rest[0].get("role") == "user":
        c = rest[0].get("content")
        if isinstance(c, list):
            first_text = next((p.get("text") or "" for p in c
                               if isinstance(p, dict) and p.get("type") == "text"), "")
            others = [p for p in c if not (isinstance(p, dict) and p.get("type") == "text")]
            rest[0] = {"role": "user", "content":
                       [{"type": "text", "text": head + "\n\n# 用户输入\n" + first_text}] + others}
        else:
            rest[0] = {"role": "user",
                       "content": head + "\n\n# 用户输入\n" + (c or "")}
    else:
        rest.insert(0, {"role": "user", "content": head})
    return rest


# extra_body 里不许覆盖的请求体保留键
_RESERVED_BODY_KEYS = {"model", "messages", "temperature", "stream", "response_format",
                       "stream_options", "reasoning_effort", "max_tokens"}


def _min_decision_tokens_for_effort(effort, purpose):
    """按推理强度给规划/决策输出设置安全下限，避免思考流吃光正文空间导致 length 截断。"""
    e = str(effort or "").strip().lower()
    is_plan = str(purpose or "") == "omni_plan"
    floors = {
        "minimal": (1600, 2400),
        "low": (1600, 2400),
        "medium": (2800, 4096),
        "high": (4096, 6144),
    }
    if e not in floors:
        return 0
    return floors[e][0] if is_plan else floors[e][1]


def _base_payload(prof, messages, force_json=True, purpose="", extra_effort=None,
                  decision_max_tokens=None):
    """构造 chat 请求体：模型/温度 + 可选推理强度与档案级参数透传。

    推理强度两个旋钮的分工（厂商叫法不一）：
    - reasoning_effort：OpenAI 系 minimal/low/medium/high 已成事实标准
      （vLLM/SGLang/聚合网关多认此名）；档案显式设置优先，否则用调用方建议
      extra_effort——agent 决策步传 "low"，与 agent_max_tokens 输出封顶互补
      （F10：推理模型决策步实测烧 9k~13k 思考 token）。
    - extra_body：只有「开/关思考」开关或私有命名的厂商走这里原样透传
      （Qwen {"enable_thinking": false}、Claude 系 thinking 配置等），保留键不覆盖。
    端点不认的参数在首个 400 后记入 _quirks 自动摘除（同 stream_options 先例）。
    """
    payload = {
        "model": prof["model"],
        "messages": messages,
        "temperature": prof.get("temperature", 0),
    }
    if force_json:
        payload["response_format"] = {"type": "json_object"}
    eff = str(prof.get("reasoning_effort") or "").strip() or extra_effort
    # agent 每轮只输出一个短 JSON 动作；推理模型不设输出上限时实测会烧掉
    # 上万 token 做思考（单步 120~170 秒，甚至问答整体超时）。按 purpose 给
    # 决策类调用封顶，可用档案 agent_max_tokens 覆盖；长文本生成（parse /
    # insight）不受影响。默认值取 agent.DEFAULT_AGENT_MAX_TOKENS（2000）——
    # 若开启 medium/high 推理且未启用 T2S_STRICT_MAX_TOKENS=1，按强度自动保底防止被思考烧空截断。
    if purpose == "agent" or decision_max_tokens:
        from . import agent as _agentmod
        explicit_prof_mt = prof.get("agent_max_tokens")
        req_mt = int(decision_max_tokens
                     or explicit_prof_mt
                     or _agentmod.DEFAULT_AGENT_MAX_TOKENS)
        if os.environ.get("T2S_STRICT_MAX_TOKENS") == "1" or (explicit_prof_mt and not eff):
            payload["max_tokens"] = req_mt
        else:
            payload["max_tokens"] = max(req_mt, _min_decision_tokens_for_effort(eff, purpose))
    if eff and not _has_quirk(prof, "no_reasoning_effort"):
        payload["reasoning_effort"] = str(eff)
    if not _has_quirk(prof, "no_extra_body"):
        for k, v in (prof.get("extra_body") or {}).items():
            if k not in _RESERVED_BODY_KEYS and v is not None:
                payload.setdefault(k, v)
    return payload


def _request_context(deadline_at):
    """从当前请求账本解析墙钟截止与预算；预算耗尽时快速失败（含工具内 LLM 调用）。"""
    try:
        from .runtime.budget import current_usage_ledger
        ledger = current_usage_ledger()
    except Exception:
        ledger = None
    dl = deadline_at
    if dl is None and ledger is not None and getattr(ledger, "budget", None) is not None:
        b = ledger.budget
        if hasattr(b, "deadline_monotonic"):
            dl = b.deadline_monotonic()
        if hasattr(b, "remaining_tokens") and b.remaining_tokens() <= 0:
            raise LLMFastFailError("LLM_BUDGET_EXHAUSTED", "请求 token 预算已耗尽，停止调用模型")
        if dl is not None and _now() >= dl:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
    return ledger, dl


def _record_call_usage(prof, purpose, usage, latency_ms, collect, ledger, stats):
    """统一记录用量：usage.jsonl + 请求账本 + collect 透传（cached/reasoning 不丢）。"""
    _record_usage(prof, purpose, usage, latency_ms)
    if ledger is not None:
        try:
            ledger.record(usage, purpose=purpose, latency_ms=latency_ms)
        except Exception:
            pass
    if collect is not None:
        collect.clear()
        collect.update(usage)
        if stats.get("ttfb_ms") is not None:
            collect["ttfb_ms"] = int(stats["ttfb_ms"])
        collect["finish_reason"] = str(stats.get("finish_reason") or "")
        collect["reasoning_tokens"] = int(usage.get("reasoning_tokens") or 0)
        collect["cached_tokens"] = int(usage.get("cached_tokens") or 0)
        if ledger is not None:
            collect["_ledger_recorded"] = True


def _chat(prof, messages, force_json=True, purpose="", collect=None, reasoning_effort=None,
          decision_max_tokens=None, deadline_at=None, on_delta=None):
    """单次对话调用（流式优先 + 精准降级 + 用量记录），返回模型文本。
    purpose 标记调用来源（parse/ask_select/ask_answer/agent/insight/test），进用量台账。
    collect 传入 dict 时，把本次 usage（及 ttfb_ms）写入其中。
    reasoning_effort：调用方建议的推理强度（档案显式设置优先），见 _base_payload。
    deadline_at：请求级墙钟截止（monotonic）；未传时自动绑定当前请求预算账本的 deadline。

    R2 降级纪律：只有 HTTP 400/404/422（协议不兼容）才允许继续降级乃至切非流式；
    超时 / 5xx / 429 / 连接异常一律快速失败，绝不叠加 120s 阻塞非流式调用。
    """
    started = time.time()
    ledger, deadline_at = _request_context(deadline_at)
    if prof.get("merge_system"):
        messages = _merge_system(messages)
    url = prof["base_url"].rstrip("/") + "/chat/completions"
    ctx = _insecure_context() if prof.get("insecure") else None
    extra_headers = prof.get("extra_headers") or None   # 档案级自定义头（如 X-Prompt-Mode 分流）
    text, usage, last_err = None, None, None
    stats = {}
    protocol_fallback = False

    def _record_quirks(detail):
        if "stream_options" in detail:
            _add_quirk(prof, "no_stream_options")   # 该端点不认此参数，记住并立即降级
        if "reasoning" in detail.lower():
            _add_quirk(prof, "no_reasoning_effort")   # 端点不认推理强度参数：记下自动摘除
        for k in (prof.get("extra_body") or {}):
            if k and str(k) in detail:
                _add_quirk(prof, "no_extra_body")
                break

    def _attempt(level):
        base = _base_payload(prof, messages, force_json=force_json, purpose=purpose,
                             extra_effort=reasoning_effort,
                             decision_max_tokens=decision_max_tokens)   # 重建：quirks 可能刚记上
        to = _stream_timeouts(prof, purpose, deadline_at=deadline_at)
        if level == 1:      # 流式 + response_format + stream_options
            payload = dict(base, stream=True)
            if not _has_quirk(prof, "no_stream_options"):
                payload["stream_options"] = {"include_usage": True}
            _rkw = {"stream": True, "ssl_context": ctx,
                    "extra_headers": extra_headers, "stats": stats, "timeouts": to,
                    "deadline_at": deadline_at}
            if on_delta is not None and not force_json:
                _rkw["on_delta"] = on_delta
            return _post_retry(url, payload, prof["api_key"], **_rkw)
        if level == 2:      # 流式，去掉 response_format / stream_options
            payload = {k: v for k, v in base.items() if k != "response_format"}
            payload["stream"] = True
            _rkw = {"stream": True, "ssl_context": ctx,
                    "extra_headers": extra_headers, "stats": stats, "timeouts": to,
                    "deadline_at": deadline_at}
            if on_delta is not None and not force_json:
                _rkw["on_delta"] = on_delta
            return _post_retry(url, payload, prof["api_key"], **_rkw)
        payload = {k: v for k, v in base.items() if k != "response_format"}
        return _post_retry(url, payload, prof["api_key"], stream=False, ssl_context=ctx,
                           extra_headers=extra_headers, deadline_at=deadline_at)

    # 1) 流式 + response_format（优先；很多推理端点非流式会挂起）+ include_usage
    try:
        text, usage = _attempt(1)
    except urllib.error.HTTPError as e:
        detail = _http_detail(e)
        _record_quirks(detail)
        if e.code in PROTOCOL_FALLBACK_STATUS:
            last_err = "HTTP %s %s" % (e.code, detail)
            protocol_fallback = True
        else:
            raise _fast_fail_http(e, detail)
    except LLMFastFailError:
        raise
    except Exception as e:
        raise LLMFastFailError("LLM_UPSTREAM_ERROR", "AI 接口连接失败：%s" % e)

    # 2) 流式，不带 response_format / stream_options（兼容不支持这些参数的端点）
    if not (text and text.strip()):
        try:
            text, usage = _attempt(2)
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            _record_quirks(detail)
            if e.code in PROTOCOL_FALLBACK_STATUS:
                last_err = "HTTP %s %s" % (e.code, detail)
                protocol_fallback = True
            else:
                raise _fast_fail_http(e, detail)
        except LLMFastFailError:
            raise
        except Exception as e:
            raise LLMFastFailError("LLM_UPSTREAM_ERROR", "AI 接口连接失败：%s" % e)

    # 3) 非流式兜底：仅协议不兼容（400/404/422）时允许；超时/5xx/429 绝不阻塞
    if not (text and text.strip()) and protocol_fallback:
        try:
            text, usage = _attempt(3)
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            raise RuntimeError(f"AI 接口报错 {e.code}：{detail}")
        except LLMFastFailError:
            raise
        except Exception as e:
            raise RuntimeError(f"AI 接口连接失败：{e}（流式也失败：{last_err}）")

    # 用量记录：拿不到精确 usage 时按字符粗估并标注，统计绝不阻断业务
    if usage is None:
        usage = {
            "prompt_tokens": _estimate_tokens(json.dumps(messages, ensure_ascii=False)),
            "completion_tokens": _estimate_tokens(text or ""),
            "estimated": True,
        }
    _record_call_usage(prof, purpose, usage, int((time.time() - started) * 1000),
                       collect, ledger, stats)
    return text


class NativeToolsUnsupportedError(RuntimeError):
    """模型或网关端点不支持 OpenAI 原生 tools/tool_calls 协议，需回落手写 JSON 循环。"""
    pass


def _retry_fast(fn, deadline_at=None):
    """最多 1 次短退避重试（仅超时 / 5xx / 429 / 网络错误；4xx 参数问题不重试）。

    传入 deadline_at 时：剩余预算不足以覆盖退避 + 一次最小尝试窗口就不重试。
    """
    for attempt in range(MAX_FAST_RETRIES + 1):
        if deadline_at is not None and float(deadline_at) - _now() <= 0.05:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽，不再重试")
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if (e.code >= 500 or e.code == 429) and attempt < MAX_FAST_RETRIES \
                    and _remaining_for_retry(deadline_at, FAST_RETRY_BACKOFF):
                wait_s = FAST_RETRY_BACKOFF
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise
        except LLMTimeoutError:
            if attempt < MAX_FAST_RETRIES and _remaining_for_retry(deadline_at, FAST_RETRY_BACKOFF):
                wait_s = FAST_RETRY_BACKOFF
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise
        except (LLMFastFailError, urllib.error.URLError, TimeoutError, OSError):
            if attempt < MAX_FAST_RETRIES and _remaining_for_retry(deadline_at, FAST_RETRY_BACKOFF):
                wait_s = FAST_RETRY_BACKOFF
                if deadline_at is not None:
                    wait_s = max(0.0, min(wait_s, float(deadline_at) - _now() - 0.05))
                _backoff_sleep(wait_s)
                continue
            raise


def _post_raw_json(url, payload, api_key, ssl_context=None, extra_headers=None,
                   deadline_at=None):
    """非流式原生 tools 请求（仅协议不兼容 400/404/422 时才允许调用）。"""
    if deadline_at is not None:
        rem = float(deadline_at) - _now()
        if rem <= 0:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    for k, v in (extra_headers or {}).items():
        if k and v:
            headers[str(k)] = str(v)
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    wait_s = NON_STREAM_TIMEOUT
    if deadline_at is not None:
        wait_s = max(0.05, min(wait_s, float(deadline_at) - _now()))
    kw = {"timeout": wait_s}
    if ssl_context is not None:
        kw["context"] = ssl_context
    try:
        with urllib.request.urlopen(req, **kw) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (TimeoutError, socket.timeout) as e:
        raise LLMTimeoutError("wall" if (deadline_at is not None and _now() >= deadline_at)
                              else "first_chunk", wait_s, str(e))


def _post_raw_stream_tools(url, payload, api_key, ssl_context=None, extra_headers=None,
                           stats=None, timeouts=None, deadline_at=None, on_delta=None):
    """流式发送原生 tools 请求并拼装 content / tool_calls / usage（避免推理端点非流式挂起）。

    R2：四段式超时 + 思考流心跳刷新活跃计时；零事件返回 None（由调用方按空响应处理，
    绝不回落阻塞非流式）。
    on_delta：非 tool_calls 响应正文到达时实时回调 token 片段；若后续同一响应出现 tool_calls，立即停止回调。
    """
    sp = dict(payload, stream=True, stream_options={"include_usage": True})
    to = dict(_DEFAULT_TIMEOUTS, **(timeouts or {}))
    if deadline_at is not None:
        rem = float(deadline_at) - _now()
        if rem <= 0:
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
        for k in ("connect", "first_chunk", "inter_chunk", "wall"):
            to[k] = max(0.01, min(to[k], rem))
    started = _now()
    conn, resp = _open_stream(url, sp, api_key, ssl_context=ssl_context,
                              extra_headers=extra_headers,
                              connect_timeout=to["connect"],
                              first_chunk_timeout=to["first_chunk"])
    if deadline_at is not None:
        rem_open = float(deadline_at) - started
        if rem_open <= 0:
            _close_stream(conn, resp)
            raise LLMTimeoutError("wall", 0.0, "请求总墙钟预算已耗尽")
        to["wall"] = max(0.01, min(to["wall"], rem_open))
        to["first_chunk"] = min(to["first_chunk"], to["wall"])
        to["inter_chunk"] = min(to["inter_chunk"], to["wall"])
    content_parts = []
    tc_acc = {}  # index -> {"id": str, "name": str, "arguments": list[str]}
    usage = None
    got_chunk = False
    seen_tool_call = False
    try:
        for raw in _iter_sse_lines(resp, first_chunk_timeout=to["first_chunk"],
                                   inter_chunk_timeout=to["inter_chunk"],
                                   wall_timeout=to["wall"], started=started, stats=stats):
            line = raw.decode("utf-8", "replace").strip()
            if not line or line.startswith(":"):
                continue          # SSE 心跳注释行：已刷新活跃计时
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                ev = json.loads(data_str)
            except Exception as e:
                raise LLMFastFailError(
                    "LLM_SSE_BAD_CHUNK",
                    "原生 tools 流式 chunk JSON 解析失败（数据可能损坏/截断）：%s" % str(e)[:120])
            if not isinstance(ev, dict):
                raise LLMFastFailError(
                    "LLM_SSE_BAD_CHUNK", "原生 tools 流式 chunk 不是 JSON 对象：%s" % type(ev).__name__)
            got_chunk = True
            if ev.get("usage"):
                usage = _norm_usage(ev.get("usage")) or usage
            choices = ev.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0] or {}
            if isinstance(stats, dict) and ch0.get("finish_reason") is not None:
                stats["finish_reason"] = str(ch0.get("finish_reason") or "")
            delta = ch0.get("delta") or {}
            tc_deltas = delta.get("tool_calls") or []
            if tc_deltas:
                seen_tool_call = True
            if delta.get("content"):
                piece = str(delta["content"])
                content_parts.append(piece)
                if on_delta is not None and not seen_tool_call:
                    try:
                        on_delta(piece)
                    except Exception:
                        pass
            # delta.reasoning_content（思考流）只刷新活跃计时，不进正文
            for tc in tc_deltas:
                idx = int(tc.get("index") or 0)
                slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": []})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["arguments"].append(str(fn["arguments"]))
    finally:
        _close_stream(conn, resp)
    if not got_chunk:
        return None
    tc_list = []
    for idx in sorted(tc_acc.keys()):
        slot = tc_acc[idx]
        if not slot["name"]:
            continue
        tc_list.append({
            "id": slot["id"] or f"call_{idx}",
            "type": "function",
            "function": {"name": slot["name"], "arguments": "".join(slot["arguments"])},
        })
    return {
        "choices": [{"message": {"content": "".join(content_parts), "tool_calls": tc_list}}],
        "usage": usage,
    }


def _chat_with_tools(prof, messages, openai_tools, purpose="agent", collect=None,
                     reasoning_effort=None, decision_max_tokens=None, deadline_at=None,
                     on_delta=None, tool_choice="auto"):
    """发送 OpenAI 原生 tools 请求（流式优先），返回标准化 message dict：
    {"content": str, "tool_calls": [{"id": str, "name": str, "arguments": dict}]}。
    端点不认 tools 时记录 no_native_tools quirk 并抛 NativeToolsUnsupportedError。

    openai_tools 为空列表时省略 tools/tool_choice 字段（用于强制纯文本收尾合成）。
    on_delta：流式正文片段到达时实时回调；仅在真实 SSE 流循环内触发，非流式兜底不重复触发。

    R2：仅 HTTP 400/404/422 且报错体含协议不兼容特征时才允许切非流式；
    超时 / 5xx / 429 快速失败；流式 200 零事件按空响应返回（交由 R1 空输出自愈）。
    """
    if _has_quirk(prof, "no_native_tools"):
        raise NativeToolsUnsupportedError("该模型档案已记录不支持原生 tools")
    started = time.time()
    ledger, deadline_at = _request_context(deadline_at)
    msgs = _merge_system(messages) if prof.get("merge_system") else list(messages)
    payload = _base_payload(
        prof, msgs, force_json=False, purpose=purpose,
        extra_effort=reasoning_effort, decision_max_tokens=decision_max_tokens,
    )
    if openai_tools:
        payload["tools"] = list(openai_tools)
        if tool_choice:
            payload["tool_choice"] = str(tool_choice)
    url = prof["base_url"].rstrip("/") + "/chat/completions"
    ctx = _insecure_context() if prof.get("insecure") else None
    extra_headers = prof.get("extra_headers") or None
    stats = {}
    j = None
    protocol_fallback = False
    try:
        _skw = {"ssl_context": ctx, "extra_headers": extra_headers, "stats": stats,
                "timeouts": _stream_timeouts(prof, purpose, deadline_at=deadline_at),
                "deadline_at": deadline_at}
        if on_delta is not None:
            _skw["on_delta"] = on_delta
        j = _retry_fast(lambda: _post_raw_stream_tools(
            url, payload, prof["api_key"], **_skw), deadline_at=deadline_at)
    except urllib.error.HTTPError as e:
        detail = _http_detail(e)
        low = detail.lower()
        if e.code in PROTOCOL_FALLBACK_STATUS:
            if "tool" in low or "function" in low or "unsupported" in low:
                _add_quirk(prof, "no_native_tools")
                raise NativeToolsUnsupportedError(detail)
            if "stream" in low or "sse" in low:
                protocol_fallback = True     # 流式协议不兼容 → 允许切非流式
            else:
                raise RuntimeError(f"AI 接口报错 {e.code}：{detail}")
        else:
            raise _fast_fail_http(e, detail)
    except LLMFastFailError:
        raise
    except Exception as e:
        raise LLMFastFailError("LLM_UPSTREAM_ERROR", "AI 原生 tools 流式请求失败：%s" % e)

    if j is None and protocol_fallback:
        try:
            j = _retry_fast(lambda: _post_raw_json(
                url, payload, prof["api_key"], ssl_context=ctx, extra_headers=extra_headers,
                deadline_at=deadline_at), deadline_at=deadline_at)
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            low = detail.lower()
            if e.code in PROTOCOL_FALLBACK_STATUS and ("tool" in low or "function" in low or "unsupported" in low):
                _add_quirk(prof, "no_native_tools")
                raise NativeToolsUnsupportedError(detail)
            raise RuntimeError(f"AI 接口报错 {e.code}：{detail}")
        except LLMFastFailError:
            raise
        except Exception as e:
            raise RuntimeError(f"AI 原生 tools 请求失败：{e}")

    tools_est = _estimate_tokens(json.dumps(openai_tools or [], ensure_ascii=False))
    if j is None:
        # 流式 200 但零事件：按空响应返回，绝不回落阻塞非流式（R1 空输出自愈接管）
        msg = {"content": "", "tool_calls": []}
        usage = {
            "prompt_tokens": _estimate_tokens(json.dumps(msgs, ensure_ascii=False)) + tools_est,
            "completion_tokens": 0,
            "estimated": True,
        }
    else:
        choices = j.get("choices") or []
        if not choices:
            raise NativeToolsUnsupportedError("AI 响应缺少 choices")
        ch0 = choices[0] or {}
        if ch0.get("finish_reason") is not None:
            stats["finish_reason"] = str(ch0.get("finish_reason") or "")
        msg = ch0.get("message") or {}
        usage = _norm_usage(j.get("usage")) or {
            "prompt_tokens": _estimate_tokens(json.dumps(msgs, ensure_ascii=False)) + tools_est,
            "completion_tokens": _estimate_tokens(json.dumps(msg, ensure_ascii=False)),
            "estimated": True,
        }

    tcs = []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = (tc or {}).get("function") or {}
        raw_args = fn.get("arguments")
        parse_err = ""
        if isinstance(raw_args, dict):
            parsed_args = raw_args
        elif raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            parsed_args = {}
        else:
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parse_err = "工具参数不是 JSON 对象（实际 %s）" % type(parsed_args).__name__
                    parsed_args = {}
            except Exception as e:
                parse_err = "工具调用参数 JSON 无法解析（可能被截断/损坏）：%s" % str(e)[:100]
                parsed_args = {}
        item = {
            "id": str(tc.get("id") or f"call_{i}"),
            "name": str(fn.get("name") or ""),
            "arguments": parsed_args,
        }
        if parse_err:
            item["parse_error"] = parse_err
            item["raw_arguments"] = str(raw_args)[:240]
        tcs.append(item)

    _record_call_usage(prof, purpose, usage, int((time.time() - started) * 1000),
                       collect, ledger, stats)
    return {"content": str(msg.get("content") or ""), "tool_calls": tcs}


def _extract_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    # 从文本里抠第一个平衡的大括号块（忽略 JSON 字符串字面量内部的括号）
    depth, start, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    return json.loads(text[start:i + 1])
                except Exception:
                    start = -1
    raise RuntimeError("AI 未返回可解析的 JSON")


# --------- 输出清洗 ---------
UNITS = ["瓶", "个", "箱", "卷", "包", "袋", "台", "件", "只", "张", "米", "斤",
         "公斤", "kg", "KG", "克", "g", "吨", "套", "本", "支", "根", "块", "片", "打", "桶", "罐", "条",
         "节", "盒", "把", "双", "对", "捆", "扎", "提", "副"]

_NUM = r"\d+(?:\.\d+)?"


def _to_num(v, default=0.0):
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").strip().replace(",", "")
    if not s:
        return default
    # 中文金额："3块5" / "3块5毛" / "3元5" → 3.5；"3块" → 3
    m = re.match(rf"^({_NUM})\s*[块元]\s*({_NUM})?\s*[毛角分]?$", s)
    if m:
        whole = float(m.group(1))
        if m.group(2):
            frac = m.group(2)
            # "3块5" 的 5 是角
            return whole + float(frac) / (10 ** len(frac.split(".")[0]))
        return whole
    m = re.search(_NUM, s)
    return float(m.group()) if m else default


def _clean_name_kind(name):
    """把混进商品名的数量/单位剥掉。返回 (name, qty, unit, stripped_kind)。

    stripped_kind: "" | "prefix" | "suffix"。
    注意：规格型号里常见的乘号/斜杠后尺寸（如「维达抽纸 3层*24包」「1.2m*100m」）
    绝不能当成后缀数量剥掉。
    """
    s = str(name or "").strip()
    qty = unit = None
    kind = ""
    # 前缀式 "3瓶可乐" / "6 节 6号电池"：量词必选，剥掉的是数量
    m = re.match(rf"^({_NUM})\s*({'|'.join(UNITS)})\s*(.+)$", s)
    if m and m.group(3):
        qty = float(m.group(1))
        unit = m.group(2)
        s = m.group(3).strip()
        kind = "prefix"
    # 后缀式 "可乐3瓶"——前面紧跟乘号/斜杠（3层*24包）或属于常见容量规格且前面非纯商品名时不剥
    m = re.match(rf"^(.+?)\s*({_NUM})\s*({'|'.join(UNITS)})$", s)
    if m and not re.search(r"[*×✕xX/]$", m.group(1).strip()):
        s = m.group(1).strip()
        qty = qty or float(m.group(2))
        unit = unit or m.group(3)
        kind = kind or "suffix"
    s = re.sub(r"[，,。.、]+$", "", s).strip()
    s = re.sub(r"^(的|了|个)+", "", s).strip()
    return s, qty, unit, kind


def _clean_name(name):
    """把混进商品名的数量/单位剥掉。返回 (name, qty, unit)。"""
    s, qty, unit, _ = _clean_name_kind(name)
    return s, qty, unit


def _clean_party(name):
    s = str(name or "").strip()
    s = re.sub(r"^(从|向|给|跟|和|由)\s*", "", s)
    s = re.sub(r"(那里|这里|公司处)$", "", s)
    # 剥掉「供应商/客户」类型前缀；但「供应商1」这类本身是完整名称时保留
    m = re.match(r"^(供应商|客户)[:：]?\s*(.+)$", s)
    if m and not re.fullmatch(r"\d+", m.group(2).strip()):
        s = m.group(2).strip()
    s = re.sub(r"[，,。.、]+$", "", s)
    return s.strip()


def normalize(raw):
    """把 LLM 原始输出规范成标准 draft，并返回问题列表。"""
    problems = []
    biz = str(raw.get("biz") or "").strip()
    if biz not in BIZ_ENUM:
        problems.append(f"业务类型无法识别（{biz or '空'}）")
        biz = biz if biz in BIZ_ENUM else "purchase_in"

    party = _clean_party(raw.get("party") or raw.get("supplier") or raw.get("customer"))
    # 仅当整串是编号/数字开头时提示；「供应商1」这类合法名称不误报
    if re.fullmatch(r"[\d\s:：]+", party) or re.match(r"^\d", party):
        problems.append(f"往来单位「{party}」含数字，可能识别有误")

    items = []
    for it in (raw.get("items") or []):
        if not isinstance(it, dict):
            continue
        raw_name = str(it.get("name") or "").strip()
        raw_qty = _to_num(it.get("qty"), 0)
        raw_unit = str(it.get("unit") or "").strip()
        name, qty_in_name, unit_in_name, kind = _clean_name_kind(raw_name)
        # 若 LLM 已给出明确数量，且仅触发了后缀剥离但后缀数字/单位与 qty/unit 不一致
        # （例如「牛皮纸 80g」配 qty=10 卷），说明后缀是商品名规格，保留原商品名。
        if kind == "suffix" and raw_qty > 0:
            if qty_in_name != raw_qty or (raw_unit and unit_in_name != raw_unit):
                name = re.sub(r"[，,。.、]+$", "", raw_name).strip()
                qty_in_name, unit_in_name = None, None
        qty = raw_qty or qty_in_name or 0
        unit = raw_unit or unit_in_name or "个"
        price = _to_num(it.get("price"), 0)
        # 只给了总价的情况
        if not price and it.get("amount") and qty:
            price = round(_to_num(it["amount"]) / qty, 4)
        if not name:
            problems.append("有一行商品没有名称")
            continue
        if qty <= 0:
            problems.append(f"商品「{name}」数量缺失或为 0")
        tax_rate = _to_num(it.get("tax_rate"), 0)
        if tax_rate < 0:
            tax_rate = 0
        items.append({"name": name, "qty": qty, "unit": unit, "price": price,
                      "tax_rate": tax_rate})

    if not items:
        problems.append("没有解析出任何商品明细")

    draft = {
        "biz": biz,
        "party": party,
        "depot": str(raw.get("depot") or "").strip(),
        "items": items,
        "oper_time": str(raw.get("oper_time") or "").strip(),
        "remark": str(raw.get("remark") or "").strip(),
        "pay_amount": raw.get("pay_amount"),
    }
    return draft, problems


def _date_block():
    """注入当前日期：模型不知道今天几号，相对日期（昨天/明天）必须由我们供给基准。"""
    return ("\n\n# 当前日期\n今天是 %s。用户说「今天／昨天／明天／后天／大后天」等相对日期时，"
            "oper_time 必须换算成对应的绝对日期，格式 YYYY-MM-DD HH:MM:SS。"
            % time.strftime("%Y-%m-%d"))


def _revision_block(prev_draft):
    """多轮修正：把上一稿带给模型，本轮输入是对它的增量修改指令。"""
    # material_id 是用户点选锁定的档案，LLM 输出契约里没有这个键——
    # 名字没变的行原样带下去，别让「改成20盒」把已消歧的规格选择弄丢
    prev_ids = {_norm_text(i.get("name")): i.get("material_id")
                for i in (prev_draft.get("items") or []) if i.get("material_id")}
    shown = dict(prev_draft)
    if prev_ids:
        shown = dict(prev_draft)
        shown["items"] = [{k: v for k, v in it.items() if k != "material_id"}
                          for it in (prev_draft.get("items") or [])]
    return ("\n\n# 修正上一张草稿\n"
            "用户本轮输入是对下面这张已有草稿的修改要求（改数量/单价/仓库/往来单位/日期，或增删商品行），"
            "不是一笔新业务。只修改用户提到的部分，其余字段原样保留，输出修改后的完整草稿 JSON。\n"
            "上一轮草稿：" + json.dumps(shown, ensure_ascii=False)), prev_ids


def _carry_material_ids(draft, prev_ids):
    """把上一稿点选锁定的档案按商品名带回新草稿（名字对不上=换了商品，不带）。"""
    if not prev_ids:
        return
    for it in draft.get("items") or []:
        mid = prev_ids.get(_norm_text(it.get("name")))
        if mid:
            it["material_id"] = mid


def _clarify_question(draft):
    """主动澄清：草稿缺关键信息时生成一个追问（纯规则，零 LLM）。

    一次只问最关键的一个缺失，优先级：无明细 > 数量 > 往来单位 > 单价。
    返回 (question, missing_tag) 或 None（信息完整/属非阻断缺失）。
    日期与仓库不追问——有系统默认值，问了反而打断录入节奏。
    """
    items = draft.get("items") or []
    if not items:
        return ("没听出商品明细——说下商品和数量好吗？比如「3瓶可乐」", "items")
    zero_qty = [i for i in items if _to_num(i.get("qty")) <= 0]
    if zero_qty:
        names = "、".join((i.get("name") or "该商品") for i in zero_qty)
        return (f"「{names}」的数量没说清，是多少？", "qty")
    biz = draft.get("biz") or ""
    needs_party = biz in ("purchase_in", "sale_out", "purchase_return", "sale_return")
    if needs_party and not (draft.get("party") or "").strip():
        who = "供应商" if "purchase" in biz else "客户"
        return (f"这是哪家{who}的业务？说个名称", "party")
    no_price = [i for i in items if not _to_num(i.get("price"))]
    if no_price:
        names = "、".join((i.get("name") or "该商品") for i in no_price)
        return (f"「{names}」的单价没提到——是赠品按 0 元入账，还是补充单价？"
                f"可直接回复如「3块5一瓶」", "price")
    return None


def vision_profile():
    """挑一个支持视觉的档案：当前档案声明 vision 直接用；否则退而找任意开了
    vision 的共享档案。都没有就返回 None（调用方给出可执行的中文指引）。
    生产换模型=改档案配置，代码零改动（能力位路由，不写死任何模型名）。"""
    p = cfgmod.active_profile()
    if p and p.get("vision"):
        return p
    for pr in (cfgmod.load().get("llm", {}).get("profiles") or {}).values():
        if isinstance(pr, dict) and pr.get("vision") and pr.get("base_url"):
            return pr
    return None


def normalize_bills(raw):
    """LLM 原始输出 → [ {draft, confidence, note, problems}, ... ]（多单契约）。

    兼容三种形状（老网关/老模型可能回退）：
    - {"bills": [...]}   v5 正式输出
    - 单张草稿对象        自动包成单元素数组
    - 裸数组              原样当 bills
    每张单独立 normalize + 收集问题；整段无有效输出时返回带问题的空壳单，
    让上层出「解析失败」而不是 KeyError。"""
    if isinstance(raw, dict) and isinstance(raw.get("bills"), list) and raw["bills"]:
        arr = raw["bills"]
    elif isinstance(raw, list):
        arr = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        arr = [raw]
    else:
        arr = []
    out = []
    for el in arr:
        if not isinstance(el, dict):
            continue
        d, problems = normalize(el)
        out.append({"draft": d,
                    "confidence": str(el.get("confidence") or ""),
                    "note": str(el.get("note") or ""),
                    "problems": problems})
    if not out:
        d, problems = normalize({})
        problems = problems or ["没有解析出任何单据"]
        out = [{"draft": d, "confidence": "low", "note": "未能识别出单据内容", "problems": problems}]
    return out


def _bills_meta_from(bills, prof, u, prev_draft, raw=None):
    """parse / parse_images 共用的 meta 组装。多单时不做主动澄清
    （跨单追问会把人绕晕，缺信息在确认卡上逐单标出来改）。"""
    cl = None
    if len(bills) == 1:
        c = _clarify_question(bills[0]["draft"])
        if c:
            cl = {"question": c[0], "missing": c[1]}
    return {
        "model": prof["model"],
        "profile": prof.get("name") or prof.get("key"),
        "confidence": bills[0]["confidence"] if bills else "",
        "note": bills[0]["note"] if bills else "",
        "problems": bills[0]["problems"] if bills else [],
        "bills": bills,
        "count": len(bills),
        "revision": bool(prev_draft),
        "raw": raw,
        "tokens": u,
        "clarify": cl,
    }


def parse(text, erp=None, prev_draft=None):
    """自然语言 → (drafts, meta)。drafts 是草稿数组（多单契约，通常 1 张）。
    未配置模型或调用失败时抛 RuntimeError。
    prev_draft 非空时表示多轮修正：本轮输入是对该草稿的增量修改（单张语义不变）。"""
    prof = cfgmod.active_profile()
    if not prof:
        raise RuntimeError("尚未配置 AI 模型，请在「设置」里添加一个模型档案")
    sys_prompt = SYSTEM_PROMPT + _date_block() + (_context_block(erp, text) if erp else "")
    rev_block, prev_ids = _revision_block(prev_draft) if prev_draft else ("", {})
    u = {}
    content = _chat(prof, [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": text + rev_block},
    ], purpose="parse", collect=u)
    raw = _extract_json(content)
    bills = normalize_bills(raw)
    if prev_draft and len(bills) == 1:
        _carry_material_ids(bills[0]["draft"], prev_ids)
    return [b["draft"] for b in bills], _bills_meta_from(bills, prof, u, prev_draft, raw)


def parse_images(images, text="", erp=None):
    """单据照片 → (drafts, meta)。images 是 data URL 列表（前端已压缩）。
    视觉请求走同一份 v5 契约：一张照片多张单也直接拆 bills。
    档案按能力位路由：当前档案开了 vision 用当前的，否则找任意开了 vision 的档案。"""
    prof = vision_profile()
    if not prof:
        raise RuntimeError(
            "当前模型档案不支持图片识别：请在「设置」里给模型档案勾选「支持图片识别」"
            "（视觉模型如 hy4 / DeepSeek 视觉版均可），再重试拍照录入")
    sys_prompt = SYSTEM_PROMPT + _date_block() + (_context_block(erp, text) if erp else "")
    hint = (text or "").strip()
    parts = [{"type": "text", "text": hint or "请把图片里的单据内容识别出来，按规则输出单据 JSON。"}]
    for du in images:
        parts.append({"type": "image_url", "image_url": {"url": du}})
    u = {}
    content = _chat(prof, [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": parts},
    ], purpose="parse_image", collect=u)
    raw = _extract_json(content)
    bills = normalize_bills(raw)
    return [b["draft"] for b in bills], _bills_meta_from(bills, prof, u, None, raw)


# --------------------------------------------------------------------------
# 表格导入：表头映射（AI 只做这一步；行→草稿是确定性变换，见 sheet.py）
# --------------------------------------------------------------------------
SHEET_MAP_PROMPT = """你是进销存数据导入的列映射助手。用户的 Excel/CSV 来自任意系统（金蝶、用友、
手工流水表、其他 ERP 导出……），格式事先未知。给你工作表名、原始前几行和每列的样本值，
输出一个 JSON 映射，把列对到进销存单据字段。

输出 JSON（严格遵守，不要多余键）：
{
  "header_row": 1,
  "mode": "per_row",
  "group_col": "",
  "file_biz": "purchase_in",
  "biz_col": "",
  "biz_values": {},
  "cols": {"A": "item_name"},
  "date_format": "auto",
  "confidence": "high",
  "notes": ""
}

各键含义：
- header_row：表头所在行（1-based）。第一行是「XX公司送货单」这类标题时后移到真正的列名行。
- mode："per_row"=每行数据就是独立一笔业务；"group"=有单号列，多行共用一个单号，属于同一张单。
- group_col：mode=group 时必填，分组列的列号（如 "B"）。
- file_biz：整表默认业务类型，取值 purchase_in / sale_out / purchase_return / sale_return / other_in / other_out。
- biz_col：表里若有「类型/出入库」列（值如 入库/出库/退货），填其列号；没有则 ""。
- biz_values：biz_col 取值 → biz 的对照表（如 {"入库":"purchase_in","出库":"sale_out"}）。
- cols：数据列号 → 字段名。字段枚举（只能取这些值）：
    party=往来单位(供应商/客户名)  item_name=商品名(含规格型号整串保留)  qty=数量(可能带单位如"30瓶")
    unit=单位列(数量里已带单位且无独立单位列时不映射)  price=单价  amount=金额/总价
    depot=仓库名  oper_time=日期/单据日期  pay_amount=实付金额  tax_rate=税率(如13或13%)
    remark=备注  bill_no=原单号  ignore=与本系统无关
- date_format：日期列的样本格式，照实写（"auto" / "2024.1.5" / "2024/1/5" / "20240105" / "2024年1月5日"）。
- confidence：high/medium/low；判断拿不准就压低并在 notes 里说明。
- notes：一句话说明判断依据（给用户看，如「表头在第2行；有单号列C，按单号分组」）。

判断要领：
- 价格相关：单价（price，一件多少钱）与金额/总价（amount，一行合计）通常只有一个；两个都在时都照实映射。
- 金额带 ¥/元/千分位逗号、数量带单位，照实映射，解析层会统一清洗，不要因格式脏就标 ignore。
- 名称列叫「品名/货品/材料/规格」都可能是 item_name；「供货商/供应商/客户/往来单位」都可能是 party。
- 没把握的列宁可信度压低也不要瞎映射。
只输出 JSON，不要解释。"""


def map_sheet(sheet_name, grid_desc, extra=""):
    """表格 → 列映射 JSON。grid_desc 是服务端排好的「列号+表头+样本」文本。
    extra 供修复环传失败样本（「B 列日期解析失败，样本：…」）。"""
    prof = cfgmod.active_profile()
    if not prof:
        raise RuntimeError("尚未配置 AI 模型，请在「设置」里添加一个模型档案")
    content = _chat(prof, [
        {"role": "system", "content": SHEET_MAP_PROMPT},
        {"role": "user", "content": "工作表名：%s\n\n%s%s" % (
            sheet_name, grid_desc, ("\n\n# 修正上一轮映射\n" + extra) if extra else "")},
    ], purpose="sheet_map")
    return _extract_json(content)


def test_profile(prof):
    """测试一个模型档案是否可用。返回 (ok, message)。"""
    try:
        c = _chat(prof, [
            {"role": "system", "content": "只回复 JSON：{\"ok\":true}"},
            {"role": "user", "content": "测试"},
        ], purpose="test")
        _extract_json(c)
        return True, "连接成功"
    except Exception as e:
        return False, str(e)
