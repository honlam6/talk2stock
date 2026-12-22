#!/usr/bin/env python3
"""RequestFrame：用户原话确定性约束抽取与服务端强制（纯函数 + contextvar）。

模型只负责理解与组织表达；显式负数/日期/单号/算式/阈值等约束由本模块确定性抽取，
在工具参数补齐（fill_tool_args）与动作解析（enforce_action）时强制校验，
不依赖模型记住、也不依赖提示词特判。
"""
import contextvars
import datetime as _dt
import re
from contextlib import contextmanager

from . import kernel

_CURRENT = contextvars.ContextVar("t2s_request_frame", default=None)

_DATE_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?")
_REL_DAYS = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2, "明天": 1}
_BILL_NO_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,6}\d{4,20}|\d{8,20})(?![A-Za-z0-9])")
_NEG_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:(-)\s*|(负)\s*|(−)\s*)(\d+(?:\.\d+)?)")
_NUM_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(个|瓶|箱|件|卷|包|袋|盒|张|本|支|条|套|根|吨|kg|公斤|克|g|升|L|ml|杯|桶|提|打|双|台|把|只)"
)
_TOP_RE = re.compile(r"(?:前|top|Top|TOP)\s*(\d+)\s*(?:个|名|种|条|张)?")
_MIN_STOCK_RE = re.compile(r"(?:超过|大于|高于|>|>=)\s*(\d+(?:\.\d+)?)")
_DEPOT_NAME = r"(?:(?!从|到|至|往|把|将|在|于|的|入|出|存|放|调|移|转)[\u4e00-\u9fa5A-Za-z0-9]){1,8}?仓"
_DEPOT_RE = re.compile(
    r"(?:^|[\s，,。；;：:、\"'（(]|从|到|至|往|把|将|在|于|入|出|存|放|的)"
    r"(" + _DEPOT_NAME + r")"
)
_EXPR_RE = re.compile(
    r"(?<![A-Za-z0-9_.])((?:\d+(?:\.\d+)?|\([^()]{1,30}\))(?:\s*(?:\+|-|\*|/|×|÷|加|减|乘|除以)\s*(?:\d+(?:\.\d+)?|\([^()]{1,30}\)))+%?)"
)
#: 明确时间范围（相对天数/周/月/年、月份、季度、年度等）。
#: 仅出现“最近/近期”而不带具体范围时不算显式时间约束——不得由模型擅自收窄为 30 天。
_EXPLICIT_TIME_RE = re.compile(
    r"(?:(?:近|最近|过去|前)\s*(?:半年|[0-9一二两三四五六七八九十]+\s*(?:个)?\s*(?:天|日|周|星期|月|年))"
    r"|(?:本周|这周|上周|本星期|上星期|本月|这个月|当月|上月|上个月|本季度|上季度|今年|去年|明年|本年度|上年度"
    r"|年初|年中|年底|月初|月中|月底|月末|今天|今日|昨天|昨日|前天|明天|昨日)"
    r"|[0-9]{1,2}\s*月(?:份)?|[0-9]{4}\s*年)"
)
#: 模型可能擅自加上的「相对今天」时间过滤谓词（只用于未显式要求时间范围的 SQL 清洗）。
_REL_DATE_EXPR = (
    r"(?:DATE_SUB\s*\([^;]{0,140}?INTERVAL\s+\d+\s+(?:DAY|WEEK|MONTH|YEAR)\s*\)"
    r"|(?:CURDATE|NOW|CURRENT_DATE|CURRENT_TIMESTAMP)\s*\(\s*\)\s*-\s*INTERVAL\s+\d+\s+(?:DAY|WEEK|MONTH|YEAR))"
)
_TIME_COL = r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:oper_time|create_time|bill_time|update_time)"
_REL_TIME_CONJ_RE = re.compile(
    r"\b(?P<kw>AND|WHERE)\b\s*(?:(?:DATE|DATE_FORMAT)\s*\(\s*)?"
    + _TIME_COL + r"(?:\s*\))?\s*(?:>=|>|<=|<)\s*" + _REL_DATE_EXPR,
    re.IGNORECASE,
)
_REL_TIME_BETWEEN_RE = re.compile(
    r"\b(?P<kw>AND|WHERE)\b\s*(?:(?:DATE|DATE_FORMAT)\s*\(\s*)?"
    + _TIME_COL + r"(?:\s*\))?\s+BETWEEN\s+" + _REL_DATE_EXPR
    + r"\s+AND\s+(?:CURDATE|NOW|CURRENT_DATE|CURRENT_TIMESTAMP)\s*\(\s*\)",
    re.IGNORECASE,
)


def _to_float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


class RequestFrame(object):
    def __init__(self, text="", now=None, dates=None, bill_nos=None, numbers=None,
                 expressions=None, audit_direction="", top=None, min_stock=None, depot="",
                 time_scoped=None):
        self.text = str(text or "")
        self.now = now if isinstance(now, _dt.datetime) else _dt.datetime.now()
        self.dates = list(dates or [])
        self.bill_nos = list(bill_nos or [])
        self.numbers = list(numbers or [])
        self.expressions = list(expressions or [])
        self.audit_direction = str(audit_direction or "")
        self.top = top
        self.min_stock = min_stock
        self.depot = str(depot or "")
        self.time_scoped = (bool(dates) or bool(_EXPLICIT_TIME_RE.search(self.text))) if time_scoped is None else bool(time_scoped)

    @classmethod
    def empty(cls):
        return cls("", now=_dt.datetime.now())

    @classmethod
    def from_text(cls, text, now=None):
        raw = str(text or "")
        today = kernel.today(now)
        dates = []
        # 1) 日期（绝对 + 相对）；先提取再掩码，避免把日期数字误当单号/数量
        masked = raw
        for m in _DATE_RE.finditer(raw):
            d = kernel.parse_ymd(m.group(0))
            if d:
                iso = d.isoformat()
                if iso not in dates:
                    dates.append(iso)
        masked = _DATE_RE.sub(" ", masked)
        for word, off in _REL_DAYS.items():
            if word in masked:
                iso = (today + _dt.timedelta(days=off)).isoformat()
                if iso not in dates:
                    dates.append(iso)
                masked = masked.replace(word, " ")
        # 2) 单号（关键词锚定或 8-20 位字母数字串）
        bill_nos = []
        for m in _BILL_NO_RE.finditer(masked):
            val = m.group(1)
            if re.fullmatch(r"(?:19|20)\d{6}", val):
                continue
            if val not in bill_nos:
                bill_nos.append(val)
        # 3) 安全算式（如 "1+1"、"0.3+0.6"）
        expressions = []
        for m in _EXPR_RE.finditer(masked):
            cand = m.group(1).strip()
            if not any(op in cand for op in ("+", "-", "*", "/", "×", "÷", "加", "减", "乘")):
                continue
            res = kernel.safe_eval_arithmetic(cand)
            if res:
                expressions.append(res)
            if len(expressions) >= 8:
                break
        # 4) 显式负数（-5 / 负5 / −5），仅与数量/金额语义绑定
        numbers = []
        for m in _NEG_RE.finditer(masked):
            val = _to_float(m.group(4))
            if val is None:
                continue
            end = m.end()
            tail = masked[end:end + 10]
            role = "quantity" if re.match(r"\s*(?:个|瓶|箱|件|卷|包|袋|盒|张|本|支|条|套|根|吨|kg|公斤|克|升|L|ml|杯|桶|提|打|双|台|把|只)", tail) else "other"
            if re.search(r"(?:单价|价格|金额|元|块)\s*$", masked[max(0, m.start() - 6):m.start()]):
                role = "amount"
            numbers.append({"raw": m.group(0), "value": -abs(val), "abs": abs(val), "sign": -1, "role": role})
        # 5) 阈值 / top / 仓库提示（仅用于补缺参，不改非空值）
        top = None
        mt = _TOP_RE.search(raw)
        if mt:
            top = max(1, min(50, int(mt.group(1))))
        min_stock = None
        ms = _MIN_STOCK_RE.search(raw)
        if ms:
            min_stock = _to_float(ms.group(1))
        depot = ""
        md = _DEPOT_RE.search(raw)
        if md:
            depot = md.group(1).strip()
            if not depot or depot == "仓":
                depot = ""
        audit_direction = ""
        if "反审核" in raw or "取消审核" in raw:
            audit_direction = "0"
        elif "审核" in raw and "未审核" not in raw:
            audit_direction = "1"
        return cls(text=raw, now=now or _dt.datetime.now(), dates=dates, bill_nos=bill_nos,
                   numbers=numbers, expressions=expressions, audit_direction=audit_direction,
                   top=top, min_stock=min_stock, depot=depot)

    def extract_party(self):
        """从用户原话提取高置信往来单位名（给/为/从/向/卖给/...的 对账单/欠款/库存等）。"""
        txt = str(self.text or "")
        for pat in (
            r"(?:给我看一下|给我看|查一下|查看|查询|看看|看一下|看|查|核对|生成|拉取)?\s*([^\s，,。；;：:]{2,20}?)\s*的?\s*(?:对账单|对账|欠款|应收|应付)",
            r"(?:卖给|售给|销售给)\s*([^\s，,。；;：:\d]+)",
            r"(?:卖[^，,。；;：:]{0,12}?给)\s*([^\s，,。；;：:\d]+)",
            r"(?:给|为)\s*([^\s，,。；;：:\d]+?)\s*(?:开|下|做|建|来|发|送|出)",
            r"(?:向|从)\s*([^\s，,。；;：:\d]+?)\s*(?:申请采购|申请|采购|购买|进货|进了|进|买)",
            r"(?:退给|退回给|退还给|还给)\s*([^\s，,。；;：:\d]+)",
            r"([^\s，,。；;：:]{2,20}?)\s*(?:早上|上午|中午|下午|晚上|今天|昨天|刚才)?\s*(?:送过来|送来了|送来|送货过来|送货|发来|拉来)",
            r"(?:供应商|客户|往来单位)\s*[:：]?\s*([^\s，,。；;：:]+)",
        ):
            m = re.search(pat, txt)
            if m:
                party = m.group(1).strip()
                for _ in range(5):
                    party = re.sub(r"^(?:先|再|然后|请|帮我|帮忙)?(?:给我看一下|给我看|看一下|查一下|查看|查询|看看|查|看|核对|生成|拉取|的|一下)+", "", party).strip()
                if party and party not in ("我", "你", "我们", "这个", "那个"):
                    return party
        return ""

    def workflow_changes_from_text(self):
        """从自然语言抽取未审核单据可改的表头字段（如备注）。"""
        txt = str(self.text or "")
        out = {}
        m = re.search(
            r"(?:备注|说明|备注信息|remark)\s*(?:改成|改为|修改为|更新为|设为|设置为|填成|写成|为|成)\s*[:：]?\s*([^，,。；;\n]+)",
            txt, re.I,
        )
        if m:
            val = m.group(1).strip().strip("\"“”'‘’")
            if val:
                out["remark"] = val
        return out

    def _transfer_from_text(self, unit_re):
        """从原话通用解析调拨单的调出仓/调入仓/商品/数量。"""
        txt = str(self.text or "")
        srcs = re.findall(r"(?:从|把|将)\s*(" + _DEPOT_NAME + r")", txt)
        dsts = re.findall(r"(?:到|至|往|入)\s*(" + _DEPOT_NAME + r")", txt)
        depot = srcs[0] if srcs else (self.depot or "")
        to_depot = dsts[-1] if dsts else ""
        if self.depot and not depot:
            depot = self.depot
        if depot and to_depot and depot == to_depot and len(srcs) > 1:
            depot = srcs[-1]
        mu = re.search(r"(?:调|移|转)(?:拨|库)?\s*(\d+(?:\.\d+)?)\s*(" + unit_re + r")", txt)
        if not mu:
            mu = re.search(r"(\d+(?:\.\d+)?)\s*(" + unit_re + r")", txt)
        qty = _to_float(mu.group(1)) if mu else None
        unit = mu.group(2) if mu else ""
        name = txt
        for d in sorted({depot, to_depot, self.depot}, key=len, reverse=True):
            if d:
                name = name.replace(d, " ")
        name = re.sub(r"(?:开一张|新建|起草|一张|调拨单|移库单|调拨|移库)[：:\s]*", " ", name)
        name = re.sub(r"(?:把|将|从|到|至|往|调拨到|调往|调到|移至|转到|调|移|转|的|了|请|帮我|一下)+", " ", name)
        name = re.sub(r"\d+(?:\.\d+)?\s*" + unit_re, " ", name)
        name = re.sub(r"[，,。；;：:、]+", " ", name)
        name = re.sub(r"\s+", " ", name).strip()
        items = []
        if name and qty is not None:
            items.append({"name": name, "qty": qty, "unit": unit})
        return {"depot": depot, "to_depot": to_depot, "items": items}

    def multi_drafts_from_text(self):
        """同一句话里并列的多张单据（两张单/分别/同时采购+销售）→ 逐段确定性解析为 bills。"""
        txt = str(self.text or "")
        if not txt:
            return []
        if not re.search(r"(?:两张|两单|2\s*张|2\s*单|分别|同时.{0,8}(?:采购|销售|卖|买)|各开一?张)", txt):
            return []
        # 「分别给A和B各开一张…」：同一明细复制给两个往来方
        m_resp = re.search(
            r"分别(?:给|向)?\s*([^，,。；;：:]{2,20}?)\s*(?:和|以及|、)\s*([^，,。；;：:]{2,20}?)\s*(?:各|每人|各自)?\s*(?:开|新建|起草|做)",
            txt)
        if m_resp:
            p1, p2 = m_resp.group(1).strip(), m_resp.group(2).strip()
            rest = re.sub(r"^.*?(?:开|新建|起草|做)\s*(?:一?张|一?份)?\s*", "", txt)
            rest = re.sub(r"^\s*(?:销售|采购)?[\u4e00-\u9fa5A-Za-z]*单[：:,，]?", " ", rest).strip()
            sub = RequestFrame.from_text(rest or txt, now=self.now)
            d = sub.draft_from_text("order")
            if d and d.get("items") and not d.get("biz"):
                if "销售" in txt or "卖" in txt:
                    d["biz"] = "sale_out"
                elif "采购" in txt or "进货" in txt or "买" in txt:
                    d["biz"] = "purchase_in"
            if d and d.get("items") and d.get("biz"):
                out = []
                for party in (p1, p2):
                    b = {"biz": d["biz"], "party": party, "items": d.get("items")}
                    if d.get("depot"):
                        b["depot"] = d["depot"]
                    if d.get("oper_time"):
                        b["oper_time"] = d["oper_time"]
                    if d.get("pay_amount") is not None:
                        b["pay_amount"] = d["pay_amount"]
                    out.append(b)
                return out
        parts = re.split(r"[；;]|\s*(?=同时(?:采购|销售|卖|买|给|向|从|开|再))|\s*(?=另外(?:采购|销售|卖|买|给|向|从|开))", txt)
        bills = []
        for part in parts:
            part = str(part or "").strip(" ，,。；;：:")
            part = re.sub(r"^(?:请|帮我|帮忙)?(?:开|新建|起草|做)?\s*(?:两|2)\s*(?:张|单|笔)(?:单)?\s*[：:,，]?\s*", "", part).strip()
            if not part:
                continue
            sub = RequestFrame.from_text(part, now=self.now)
            d = sub.draft_from_text("order")
            if not d or not d.get("items"):
                continue
            biz = d.get("biz")
            if not biz:
                continue
            b = {"biz": biz, "items": d.get("items")}
            if d.get("party"):
                b["party"] = d["party"]
            if d.get("depot"):
                b["depot"] = d["depot"]
            if d.get("oper_time"):
                b["oper_time"] = d["oper_time"]
            if d.get("pay_amount") is not None:
                b["pay_amount"] = d["pay_amount"]
            bills.append(b)
        return bills if len(bills) >= 2 else []

    # ------------------------------------------------------------------
    # 确定性草稿抽取：当模型只给选择器而漏掉用户原话里明确的往来方/商品/数量/单价时，
    # 由服务端从原话通用解析补齐（不是针对测试句子的特判）。
    # ------------------------------------------------------------------
    def draft_from_text(self, kind):
        txt = str(self.text or "").strip()
        if not txt:
            return {}
        raw = txt
        k = str(kind or "")
        # 批量入口必须带结构化 bills，不能从原话猜单张草稿
        if k == "batch":
            return {}
        # 多单并列（两张单/同时采购+销售）必须走结构化 bills/batch，不能把整段话硬塞成一张单
        if k == "order" and (
            re.search(r"(?:开|新建|起草|做)?\s*(?:两|2)\s*(?:张|单|笔)", txt)
            or (("采购" in txt or "进货" in txt or "买" in txt)
                and ("卖给" in txt or "销售" in txt or "卖" in txt))
        ):
            return {}
        biz = None
        if k == "purchase_order":
            biz = "purchase_apply" if "请购" in txt or "申请" in txt else "purchase_order"
        elif k == "sales_order":
            biz = "retail_out" if "零售" in txt else "sale_order"
        elif k == "transfer":
            biz = "allocation_out"
        elif k == "assemble":
            biz = "disassemble" if "拆卸" in txt or "拆" in txt else "assemble"
        elif k == "stocktake":
            biz = "stocktake"
        elif k == "order":
            if "组装" in txt or "拆卸" in txt:
                biz = "disassemble" if "拆卸" in txt else "assemble"
            elif "盘点" in txt:
                biz = "stocktake"
            elif ("调拨" in txt or "移库" in txt
                  or re.search(r"从[^，。]{0,12}仓[^，。]{0,20}(?:调到|调往|移至|转到|调\s*\d)", txt)
                  or re.search(r"调\s*\d+[^，。]{0,8}(?:到|至)[^，。]{0,10}仓", txt)):
                biz = "allocation_out"
            elif "采购退货" in txt:
                biz = "purchase_return"
            elif "销售退货" in txt:
                biz = "sale_return"
            elif "零售退货" in txt:
                biz = "retail_back"
            elif "其他入库" in txt or "其它入库" in txt:
                biz = "other_in"
            elif "其他出库" in txt or "其它出库" in txt:
                biz = "other_out"
            elif "零售" in txt:
                biz = "retail_out"
            elif "采购申请" in txt or "请购" in txt or ("申请" in txt and "采购" in txt):
                biz = "purchase_apply"
            elif ("采购" in txt or "进货" in txt or "入库" in txt or "进了" in txt
                  or re.search(r"(?:送过来|送来了|送来|送货过来|送货|拉来|发来|收货)", txt)
                  or re.search(r"从[^，。]*进", txt)):
                biz = "purchase_in"
            elif ("销售" in txt or "卖" in txt or "出库" in txt or "发给" in txt
                  or "发货" in txt or re.search(r"从[^，。]*出", txt)):
                biz = "sale_out"
        # 往来方（只取高置信自然语言锚点）
        party = self.extract_party()
        # 去除往来方词语与税率短语，避免混入商品名
        scan = txt
        if party:
            scan = scan.replace(party, " ")
        UNIT = r"(?:瓶|箱|卷|件|个|包|袋|盒|桶|张|本|支|条|套|根|吨|公斤|千克|克|升|杯|提|打|双|台|把|只)"
        scan = re.sub(r"\d+(?:\.\d+)?\s*个点(?:专票|普票|发票)?", " ", scan)
        scan = scan.replace("（", "，").replace("）", "，").replace("(", "，").replace(")", "，").replace("实盘", " ")
        # 口语单位换算说明不当作商品行（如「一箱12瓶」）；提取换算因子供价格/数量换算
        unit_factors = {}
        def _cap_factor(m):
            unit_factors[str(m.group(1))] = (int(m.group(2)), str(m.group(3)))
            return " "
        scan = re.sub(r"(?:一|1)\s*(" + UNIT + r")\s*(?:=|等于|是)?\s*(\d+)\s*(" + UNIT + r")", _cap_factor, scan)
        scan = re.sub(r"(?:和|以及|外加|另加)(?=\s*\d+(?:\.\d+)?\s*" + UNIT + r")", "，", scan)
        # 调拨单：先走专用确定性解析（调出/调入仓 + 调拨数量/商品名）
        _transfer = None
        if biz == "allocation_out" or k == "transfer":
            _transfer = self._transfer_from_text(UNIT)
        # 商品明细：支持「商品名 10卷」「5箱 商品名」两种语序
        items = []
        global_price_pat = re.compile(r"单价\s*[:：]?\s*(\d+(?:\.\d+)?)\s*元?")
        per_clause_price_pat = re.compile(
            r"(?:单价\s*[:：]?\s*(\d+(?:\.\d+)?)|每(?:箱|瓶|件|卷|个|包|袋|盒|桶|张|本|支|条|套|根|公斤|千克|克|升|杯|提|打|双|台|把|只)\s*(\d+(?:\.\d+)?)\s*元|(\d+(?:\.\d+)?)\s*元\s*(?:[/每]|一)\s*(?:箱|瓶|件|卷|个|包|袋|盒|桶|张|本|支|条|套|根|公斤|千克|克|升|杯|提|打|双|台|把|只))")
        for clause in re.split(r"[，,。；;\n]", scan):
            clause = clause.strip()
            if not clause:
                continue
            # 纯价格分句（如「单价3元」「每箱24元」）归属上一商品
            mpc = per_clause_price_pat.search(clause)
            has_qty = re.search(r"\d+(?:\.\d+)?\s*" + UNIT, clause)
            if mpc and not has_qty:
                if items:
                    pv = _to_float(mpc.group(1) or mpc.group(2) or mpc.group(3))
                    if pv is not None:
                        items[-1]["price"] = pv
                continue
            def _clean_name(nm):
                nm = str(nm or "").strip()
                for _ in range(5):
                    nm = re.sub(r"^(?:今天|今日|昨天|昨日|明天|早上|上午|中午|下午|晚上|刚才|然后|另外|并且|同时|接着|最后|再|并|送过来|送来了|送来|送货过来|送货|卖给|售给|销售给|从|向|给|为|申请采购|申请|采购|购买|进货|进了|进|买|卖|销售|入库|出库|把|将|的|在|于|新开|新建|开|建|做|下|来|提交|发给|发|送|外加|另加|加|还有|一张|张|个|各|分别|了)+", "", nm).strip()
                    nm = re.sub(r"(?:补货|采购入库单|采购订单|销售出库单|销售订单|入库单|出库单|采购|销售|入库|出库|退货|订单|请购|申请|库存|实盘|盘点|卖给|发给|卖|采购单|销售单|单据|单)+$", "", nm).strip()
                return nm

            def _product_from_text():
                mp = re.search(r"(?:查一下|查查询|查|看看|查询|了解|看一下)?\s*([\u4e00-\u9fa5A-Za-z][^\d，,。；;：:]*(?:\s+(?:\d+[A-Za-z]+|[A-Za-z][A-Za-z0-9.*×\-]*))?)\s*(?:的?库存|还有多少|还剩)", txt)
                if not mp:
                    return ""
                nm = re.sub(r"^(?:查一下|查询|查|看看|看一下|了解)+", "", mp.group(1)).strip()
                return _clean_name(nm)

            def _match_clause(cl):
                m = re.search(r"([\u4e00-\u9fa5A-Za-z][^\d，,。；;：:]*?(?:\s+(?:\d+[A-Za-z]+|[A-Za-z][A-Za-z0-9.*×\-]*))?)\s*(\d+(?:\.\d+)?)\s*(" + UNIT + r")", cl)
                if m:
                    nm = _clean_name(m.group(1))
                    if nm:
                        return nm, m.group(2), m.group(3)
                m2 = re.search(r"(\d+(?:\.\d+)?)\s*(" + UNIT + r")\s*([\u4e00-\u9fa5A-Za-z][^\s，,。；;：:]*(?:\s+(?:\d+[A-Za-z]+|[A-Za-z][A-Za-z0-9.*×\-]*))?)", cl)
                if m2:
                    nm = _clean_name(m2.group(3))
                    if nm:
                        return nm, m2.group(1), m2.group(2)
                return None

            _mm = _match_clause(clause)
            if not _mm:
                mq = re.search(r"(\d+(?:\.\d+)?)\s*(" + UNIT + r")", clause)
                alt = _product_from_text()
                if mq and alt:
                    _mm = (alt, mq.group(1), mq.group(2))
                elif mq and items and re.search(r"再|又|另|外加|加|和", clause):
                    # 同商品追加数量（如「再加3个，单价0.2元」）沿用上一行商品名
                    _mm = (items[-1].get("name") or "", mq.group(1), mq.group(2))
                else:
                    continue
            name, qty, unit = _mm
            if not name or name in ("补货", "进货", "采购", "开单"):
                alt = _product_from_text()
                if alt:
                    name = alt
            _it = {"name": name, "qty": _to_float(qty), "unit": unit}
            if mpc:
                pv = _to_float(mpc.group(1) or mpc.group(2) or mpc.group(3))
                if pv is not None:
                    _it["price"] = pv
            items.append(_it)
        _transfer_depot = _transfer_to_depot = ""
        if _transfer is not None:
            if _transfer.get("items"):
                items = _transfer["items"]
            _transfer_depot = _transfer.get("depot") or ""
            _transfer_to_depot = _transfer.get("to_depot") or ""
        if unit_factors and items:
            for _it in items:
                _u = str(_it.get("unit") or "")
                _fac = unit_factors.get(_u)
                if _fac and _it.get("qty") is not None:
                    _it["qty"] = float(_it["qty"]) * _fac[0]
                    _it["unit"] = _fac[1]
        price_m = global_price_pat.search(txt)
        price = _to_float(price_m.group(1)) if price_m else None
        if items and price is not None and len(items) == 1 and "price" not in items[0]:
            items[0]["price"] = price
        # 税率（如「13个点专票」「税率13%」）
        tr_m = re.search(r"(?:税率\s*[:：]?\s*(\d+(?:\.\d+)?)%?|(\d+(?:\.\d+)?)\s*个点|(\d+(?:\.\d+)?)\s*%\s*(?:专票|普票|发票|税))", txt)
        if tr_m:
            rate = _to_float(tr_m.group(1) or tr_m.group(2) or tr_m.group(3))
            if rate is not None:
                for _it in items:
                    _it.setdefault("tax_rate", rate)
        pay_amount = None
        pm = re.search(r"(?:只付了|实付|付了|已付)\s*(\d+(?:\.\d+)?)\s*元", txt)
        if pm:
            pay_amount = _to_float(pm.group(1))
        fill = {}
        if biz:
            fill["biz"] = biz
        if party:
            fill["party"] = party
        if items:
            fill["items"] = items
        if _transfer_depot:
            fill["depot"] = _transfer_depot
        elif self.depot:
            fill["depot"] = self.depot
        if _transfer_to_depot:
            fill["to_depot"] = _transfer_to_depot
        if len(self.dates) == 1:
            fill["oper_time"] = self.dates[0]
        if biz == "stocktake":
            for _it in items:
                if "actual_qty" not in _it and _it.get("qty") is not None:
                    _it["actual_qty"] = _it.get("qty")
        if pay_amount is None and any(w in txt for w in ("赊账", "挂账", "记账")):
            pay_amount = 0.0
        if pay_amount is not None:
            fill["pay_amount"] = pay_amount
        return fill

    def restock_draft_count(self):
        """识别“给库存最低/缺货的 N 个商品起草补货采购单”类请求，返回 N；不是则 None。"""
        t = str(self.text or "")
        if not t:
            return None
        if not re.search(r"(?:补货|缺货|库存最低|库存最少|低库存)", t):
            return None
        if not re.search(r"(?:起草|开[一]?[张些个]?|生成|新建|做).{0,10}(?:单|采购|补货)", t):
            return None
        m = re.search(r"(?:库存最低|库存最少|缺货|最低|前)\s*(?:的)?\s*(\d+)\s*(?:个|种|款|件)", t)
        if not m:
            m = re.search(r"(\d+)\s*(?:个|种|款)\s*商品", t)
        n = int(m.group(1)) if m else 3
        return max(1, min(10, n))

    def is_stock_intent(self):
        t = str(self.text or "")
        if not t:
            return False
        if re.search(r"流水|追溯|批次|序列号|调拨|组装|拆卸|盘点|预警|货值", t):
            return False
        return bool(re.search(r"库存|还有多少|还剩|有多少|剩多少", t))

    def extract_material_hint(self):
        t = str(self.text or "")
        if not t:
            return ""
        m = re.search(r"有没有\s*([^\s，,。；;：:？?]+?)(?:这个商品|这个货|商品|货)?(?=[？?，,。；;]|$)", t)
        if not m:
            m = re.search(r"(?:查一下|查看|查询|查|看看|看一下|看)?\s*([\u4e00-\u9fa5A-Za-z][^，,。；;：:？?]*?(?:\s+[A-Za-z0-9.*×\-]+)?)\s*(?:还有多少|还剩|剩多少|有多少|库存|的库存)", t)
        if not m:
            m = re.search(
                r"^\s*(?:查一下|查询|查|看看|看一下|看)?\s*"
                r"([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9.*×\-]*(?:\s+[A-Za-z0-9.*×\-]+)?)\s*"
                r"(?:这个月|本月|上个月|上月|今天|昨天|最近|现在|的?库存|还有多少|卖了多少|采购了多少|销量|多少钱)",
                t)
        if not m:
            return ""
        nm = m.group(1).strip()
        for _ in range(3):
            nm = re.sub(r"^(?:查一下|查看|查询|查|看看|看一下|看|有没有|有|的|这个)+", "", nm).strip()
            nm = re.sub(r"(?:这个商品|这个货|商品|货|的库存|库存|的|各|都)+$", "", nm).strip()
        if len(nm) < 2:
            return ""
        if re.match(r"^(?:哪些|什么|哪个|所有|全部|商品|产品|货品|库存|安全|低库存|低于|高于|一下|情况|情况如何|清单|列表)", nm):
            return ""
        if re.search(r"(?:^|\s)(?:和|与|及|、)(?=\s|[\u4e00-\u9fa5A-Za-z0-9])", nm):
            return ""
        if re.search(r"多少|几个|几款|几种|有没有|是否|怎么|如何", nm):
            return ""
        return nm

    def finance_from_text(self):
        txt = str(self.text or "")
        ftype = ""
        if "转账" in txt or "划转" in txt:
            ftype = "giro"
        elif "收预付款" in txt or "预收款" in txt or ("预付" in txt and "收" in txt):
            ftype = "advance_in"
        elif "支出" in txt or "费用" in txt or "水电费" in txt or "房租" in txt:
            ftype = "item_out"
        elif "收入" in txt:
            ftype = "item_in"
        elif "记一笔付款" in txt or "付给" in txt or "付款" in txt or "支付" in txt:
            ftype = "money_out"
        elif "记一笔收款" in txt or "还了" in txt or "收到" in txt or "回款" in txt:
            ftype = "money_in"
        elif "付" in txt:
            ftype = "money_out"
        elif "收款" in txt:
            ftype = "money_in"
        out = {}
        if ftype:
            out["ftype"] = ftype
        am = re.search(r"(\d+(?:\.\d+)?)\s*元", txt)
        if am:
            out["amount"] = _to_float(am.group(1))
        party = ""
        for pat in (
            r"([^\s，,。；;：:]+?)\s*(?:还了|还款|还了款)",
            r"付给\s*([^\s，,。；;：:]+?)(?:货款|\d|元|$|，)",
            r"([^\s，,。；;：:]+?)\s*(?:欠款|货款)",
        ):
            m = re.search(pat, txt)
            if m and m.group(1).strip() not in ("我", "你", "我们", "记一笔"):
                party = m.group(1).strip()
                break
        if party:
            out["party"] = party
        acc = ""
        m = re.search(r"从\s*([^\s，,。；;：:]+?)\s*(?:转账|转|付|出|支)", txt)
        if m:
            acc = m.group(1).strip()
        elif ftype in ("money_in", "item_in", "advance_in"):
            m = re.search(r"(?:收到|转入|存入)\s*([^\s，,。；;：:]+)", txt)
            if m:
                acc = m.group(1).strip()
        if acc:
            out["account"] = acc
        if ftype == "giro":
            m = re.search(r"到\s*([^\s，,。；;：:]+)", txt)
            if m:
                out["to_account"] = m.group(1).strip()
        if ftype in ("item_in", "item_out"):
            m = re.search(r"(?:记一笔)?([^\s，,。；;：:]+?)(?:支出|收入)", txt)
            if m:
                nm = re.sub(r"^(?:记一笔|一笔)", "", m.group(1)).strip()
                if nm:
                    out["in_out_item"] = nm
        return out

    def master_create_from_text(self):
        txt = str(self.text or "")
        ent, forced = "", ""
        for label, e, f in (("客户", "supplier", "客户"), ("供应商", "supplier", "供应商"),
                            ("会员", "supplier", "会员"), ("商品", "material", ""),
                            ("产品", "material", ""), ("仓库", "depot", ""),
                            ("结算账户", "account", ""), ("账户", "account", ""),
                            ("经手人", "person", ""), ("收支项目", "in_out_item", ""),
                            ("计量单位", "unit", ""), ("单位", "unit", ""), ("分类", "category", "")):
            if label in txt:
                ent, forced = e, f
                break
        if not ent:
            return {}
        name = ""
        m = re.search(r"(?:叫|名为|名称是|名称为)\s*([^\s，,。；;：:]+)", txt)
        if m:
            name = m.group(1).strip()
        if not name:
            m = re.search(r"(?:新建|添加|创建|增加)(?:一个|一条)?(?:客户|供应商|会员|商品|产品|仓库|账户|结算账户|经手人|收支项目|计量单位|单位|分类)?\s*[:：]\s*([^，,。；;\n]+)", txt)
            if m:
                name = m.group(1).strip()
        if not name:
            return {}
        if ent == "supplier":
            fields = {"supplier": name, "type": forced or "供应商"}
        else:
            fields = {"name": name}
        if ent == "material":
            mu = re.search(r"单位\s*[:：]?\s*([^\s，,。；;：:]+)", txt)
            if mu:
                fields["unit"] = mu.group(1).strip()
            mp = re.search(r"采购价\s*[:：]?\s*(\d+(?:\.\d+)?)", txt)
            if mp:
                fields["purchaseDecimal"] = _to_float(mp.group(1))
            ms = re.search(r"售价\s*[:：]?\s*(\d+(?:\.\d+)?)", txt)
            if ms:
                fields["commodityDecimal"] = _to_float(ms.group(1))
        return {"entity": ent, "fields": fields}

    def relative_month(self):
        """解析“本月/上个月/上月/YYYY年M月/YYYY-MM”为 YYYY-MM。"""
        txt = str(self.text or "")
        base = self.now.year * 12 + (self.now.month - 1)
        if re.search(r"(?:上个月|上月)", txt):
            base -= 1
        elif re.search(r"(?:本月|这个月|当月)", txt):
            pass
        else:
            m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?", txt)
            if m:
                return "%04d-%02d" % (int(m.group(1)), int(m.group(2)))
            return ""
        y, m0 = divmod(base, 12)
        return "%04d-%02d" % (y, m0 + 1)

    def strip_unrequested_time_window(self, sql):
        """未显式给出时间范围时，去掉模型擅自添加的相对时间过滤谓词。

        原则：用户没说时间范围（如只说“最近有没有大额单据”），查询不得自行收窄到近 N 天；
        若用户明确说了“近 7 天 / 上个月 / 2026-11-01”等，则保留原 SQL 不动。
        """
        q = str(sql or "")
        if not q or self.time_scoped:
            return q
        if not re.search(r"\b(?:CURDATE|NOW|CURRENT_DATE|CURRENT_TIMESTAMP)\b", q, re.I):
            return q

        def _drop(m):
            kw = m.group("kw").upper()
            return " WHERE 1=1" if kw == "WHERE" else ""

        q2 = _REL_TIME_BETWEEN_RE.sub(_drop, q)
        q2 = _REL_TIME_CONJ_RE.sub(_drop, q2)
        q2 = re.sub(r"\bWHERE\s+WHERE\b", "WHERE", q2, flags=re.I)
        q2 = re.sub(r"\s{2,}", " ", q2)
        return q2

    # ------------------------------------------------------------------
    # 工具入参确定性补齐（只填缺失键，不改非空值；返回新 dict）
    # ------------------------------------------------------------------
    def fill_tool_args(self, tool_name, action, args):
        p = dict(args or {})
        tn = str(tool_name or "")
        act = str(action or "")

        def _empty(k):
            return p.get(k) in (None, "")

        if tn == "erp_sql" and act == "query" and isinstance(p.get("sql"), str):
            p["sql"] = self.strip_unrequested_time_window(p["sql"])
        if tn == "erp_report" and act == "month" and _empty("month"):
            _rm = self.relative_month()
            if _rm:
                p["month"] = _rm
        if tn == "erp_finance" and act == "statement" and _empty("party"):
            _party = self.extract_party()
            if _party:
                p["party"] = _party
        if tn == "draft_finance" and act == "create":
            _fin = self.finance_from_text()
            for _k, _v in _fin.items():
                if _empty(_k):
                    p[_k] = _v
        if tn == "draft_master" and act == "create":
            _mc = self.master_create_from_text()
            if _mc:
                if _empty("entity"):
                    p["entity"] = _mc.get("entity")
                if not p.get("fields"):
                    p["fields"] = _mc.get("fields")
        unique_no = self.bill_nos[0] if len(self.bill_nos) == 1 else ""
        if unique_no:
            if tn == "erp_bills" and act == "detail" and _empty("number"):
                p["number"] = unique_no
            elif tn in ("draft_bill_update", "draft_finance_update", "draft_void") and _empty("number"):
                p["number"] = unique_no
            elif tn == "draft_workflow" and act in ("update", "audit", "close") and _empty("number"):
                p["number"] = unique_no
        if tn == "draft_workflow" and act == "audit":
            if _empty("to_status") and self.audit_direction in ("0", "1"):
                p["to_status"] = self.audit_direction
            if "reason" not in p:
                p["reason"] = ("反审核单据" if self.audit_direction == "0" else "审核单据")
        if tn == "draft_workflow" and act == "update":
            if not p.get("changes"):
                _ch = self.workflow_changes_from_text()
                if _ch:
                    p["changes"] = _ch
                elif p.get("item_ops"):
                    p["changes"] = {}
            if "reason" not in p:
                p["reason"] = "按用户要求修改单据"
        if len(self.dates) == 1:
            iso = self.dates[0]
            if tn in ("draft_bill", "draft_order") and act in (
                    "order", "purchase_order", "sales_order", "transfer", "assemble", "stocktake", "batch"):
                if _empty("oper_time"):
                    p["oper_time"] = iso
            elif tn in ("draft_finance",) or (tn == "draft_bill" and act == "create"):
                if _empty("bill_time") and _empty("oper_time"):
                    p["bill_time" if tn == "draft_finance" else "oper_time"] = iso
        if tn == "erp_master" and _empty("entity"):
            try:
                _ent = None
                for _label in sorted(kernel.ENTITY_REGISTRY.keys(), key=len, reverse=True):
                    if _label in self.text:
                        _ent = kernel.ENTITY_REGISTRY[_label].get("key")
                        break
                if _ent:
                    p["entity"] = _ent
            except Exception:
                pass
        if tn == "erp_inventory" and act == "stock":
            if _empty("depot") and self.depot:
                p["depot"] = self.depot
            if (_empty("material") and _empty("material_id") and _empty("depot")
                    and _empty("min_stock") and _empty("top")):
                _mat = self.extract_material_hint()
                if _mat:
                    p["material"] = _mat
            if _empty("top") and self.top is not None:
                p["top"] = self.top
            if _empty("min_stock") and self.min_stock is not None:
                p["min_stock"] = self.min_stock
        return p

    # ------------------------------------------------------------------
    # 动作解析前强制校验（返回 EnforcementResult）
    # ------------------------------------------------------------------
    def enforce_action(self, kind, payload):
        p = dict(payload or {})
        violations = []
        adjustments = {}
        negs = [n for n in (self.numbers or []) if n.get("sign") == -1]
        if negs and kind in ("bill.create", "finance.create"):
            vals = []
            for n in negs:
                vals.append(abs(float(n.get("abs") or n.get("value") or 0)))
            targets = []

            def _collect_qty(obj):
                if isinstance(obj, dict):
                    for k in ("qty", "actual_qty", "amount", "price", "pay_amount", "deposit"):
                        if k in obj and obj.get(k) not in (None, ""):
                            v = _to_float(obj.get(k))
                            if v is not None:
                                targets.append((k, v))
                    for v in obj.values():
                        if isinstance(v, (dict, list)):
                            _collect_qty(v)
                elif isinstance(obj, list):
                    for it in obj:
                        _collect_qty(it)
            _collect_qty(p)
            for field, v in targets:
                if any(abs(abs(v) - nv) < 1e-6 for nv in vals) and abs(v) > 0:
                    bad = (v > 0)
                    violations.append({
                        "field": field,
                        "label": "数量" if field in ("qty", "actual_qty") else "金额",
                        "reason": "explicit_negative_sign_flipped" if bad else "explicit_negative_value",
                        "message": ("用户原话明确是负数（-%s），系统不会擅自把它改写成正数生成草稿；请确认是退货/冲销，或改为正数后再起草。" % (
                            ("%.2f" % min(vals)).rstrip("0").rstrip("."))) if bad else
                            ("用户明确给出负数（-%s）；常规单据不允许负数数量/金额，请确认正数或改开退货单。" % (
                                ("%.2f" % min(vals)).rstrip("0").rstrip("."))),
                    })
                    break
        if len(self.dates) == 1:
            iso = self.dates[0]
            for dk in ("oper_time", "bill_time"):
                cur = str(p.get(dk) or "").strip()
                if cur and kernel.normalize_oper_time(cur) and kernel.normalize_oper_time(cur) != iso:
                    p[dk] = iso
                    adjustments[dk] = iso
                elif cur and cur != iso and not kernel.normalize_oper_time(cur):
                    p[dk] = iso
                    adjustments[dk] = iso
        if len(self.bill_nos) == 1:
            bn = self.bill_nos[0]
            for nk in ("number", "bill_no"):
                cur = str(p.get(nk) or "").strip()
                if cur and cur.lower() != bn.lower() and kind in ("bill.update", "bill.audit", "bill.unaudit", "bill.void", "finance.update", "finance.audit", "finance.unaudit", "finance.void", "order.close"):
                    violations.append({
                        "field": nk, "label": "单号", "reason": "explicit_bill_no_conflict",
                        "message": "用户原话指定单号 %s，与待处理单号 %s 不一致，已停止生成草稿以防改错单据。" % (bn, cur),
                    })
                    break
        return EnforcementResult(payload=p, violations=violations, adjustments=adjustments)

    def context_numbers(self):
        out = set()
        for n in self.numbers or []:
            v = _to_float(n.get("value"))
            if v is not None:
                out.add(round(v, 2))
                out.add(round(abs(v), 2))
        for e in self.expressions or []:
            v = _to_float(e.get("value"))
            if v is not None:
                out.add(round(v, 2))
        for d in self.dates or []:
            try:
                dt = _dt.date.fromisoformat(d)
                out.update({float(dt.year), float(dt.month), float(dt.day)})
            except Exception:
                pass
        return out


class EnforcementResult(object):
    def __init__(self, payload=None, violations=None, adjustments=None):
        self.payload = payload if isinstance(payload, dict) else {}
        self.violations = list(violations or [])
        self.adjustments = dict(adjustments or {})


def current_request_frame():
    return _CURRENT.get() or RequestFrame.empty()


@contextmanager
def request_scope(frame):
    token = _CURRENT.set(frame if isinstance(frame, RequestFrame) else RequestFrame.empty())
    try:
        yield frame
    finally:
        _CURRENT.reset(token)


__all__ = ["RequestFrame", "EnforcementResult", "current_request_frame", "request_scope"]
