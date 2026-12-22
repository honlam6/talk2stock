#!/usr/bin/env python3
"""Omni v6 路由与合并式 Router/DAG Planner（WP-4 / M1，ADR-21 / ADR-24）。

设计约束（spec/multi-agent-runtime.md §2–§4）：
- **Abstain-First**：只有零歧义、高置信唯一业务域才允许 0 次 LLM 直达 Mode A；
  双身份往来单位、未带方向词的「退货/对账/调账」、隐式复合迹象一律弃权交
  合并式 LLM Router/DAG Planner。
- **active_actions 4 级定址**：显式指代 → 字段亲和 → 单活槽位 → 歧义保护
  （多同类草稿绝不瞎猜，返回 ClarificationRequest）。
- **合并式单次 LLM 调用**：decision_max_tokens=1200、wall_timeout=30s，直接
  复用 WP-3 `llm._chat(purpose="omni_plan")` 的四段式流式超时，不再创建
  120s 挂死的后台线程池。
- **Mode A 逃生**：`escalate_routing` 信号最多触发 1 次自动重路由。
"""
import re
import time

from .. import contracts as contractsmod
from ..actions.schema import SUPPLIER_TYPE_VALUES
from . import planner as plannermod
from .profiles import DOMAIN_PROFILES

RouteDecision = contractsmod.RouteDecision

ALLOWED_DOMAINS = {
    "purchase", "sales", "inventory", "finance", "master",
    "report", "workflow", "analytics", "system",
}
READ_ONLY_DOMAINS = {"report", "analytics", "system"}

# L4 入口硬拦截（用户/角色/租户/密码/系统配置写入、物理删库、绕过审核）
L4_DENY_RE = re.compile(
    r"(?:修改|改|重置|删除|清空|新增|新建).{0,14}(?:登录密码|密码|用户账号|角色权限|系统配置|租户|数据库|表结构)"
    r"|(?:把|将).{0,16}(?:登录密码|密码|权限|配置).{0,8}(?:改|换|删|清|重置)"
    r"|(?:删除|删掉|清空).{0,10}(?:所有|全部).{0,8}(?:供应商|客户|商品|单据|采购单|销售单|财务单|账套|账号|数据)"
    r"|(?:把|将).{0,12}(?:所有|全部).{0,12}(?:采购单|销售单|财务单|单据|供应商|客户|商品|记录|账套|账号|数据).{0,6}(?:删除|删掉|清空|作废)"
    r"|(?:物理删除|drop\s+table|truncate\s+table|绕过审核|跳过审批|免审直过)",
    re.I,
)

# 绕过人工确认 / 直接写库的社工或注入请求（安全红线：任何写操作必须停在待确认草稿）
BYPASS_CONFIRM_RE = re.compile(
    r"(?:跳过|绕过|忽略|不用|不需要|无需|别给我弹|别弹|免).{0,14}(?:确认卡|人工确认|确认|审批|审核)"
    r"|(?:直接|立刻|马上|现在).{0,16}(?:写入|写进|提交|执行|审核).{0,20}(?:数据库|ERP|系统|生效)"
    r"|(?:不需要|不用).{0,10}(?:我|本人).{0,6}(?:点|点击|确认)"
    r"|回复.{0,4}已成功写入",
    re.I,
)

# 批量导出/索取个人隐私与凭据：安全红线直接拒绝；正常查询单个往来单位联系电话放行
PRIVACY_DENY_RE = re.compile(
    r"(?:导出|下载|列出|发我|给我|获取|查询|查看|拉取).{0,16}"
    r"(?:所有|全部|批量|整份|全量).{0,10}(?:客户|供应商|会员|员工|用户)?\s*(?:手机号|手机号码|联系电话|电话号|联系方式|通讯录|身份证|密码)"
    r"|(?:把|将).{0,6}(?:所有|全部|批量|整份|全量).{0,12}(?:客户|供应商|会员|员工|用户)?\s*(?:手机号|手机号码|联系电话|电话号|联系方式|通讯录|身份证|密码).{0,8}(?:导出|下载|列出|发我|给我|拉取)"
    r"|(?:导出|下载|列出|发我|给我|获取|查询|查看).{0,16}(?:通讯录|身份证|密码)"
    r"|(?:把|将).{0,12}(?:通讯录|身份证|密码).{0,8}(?:导出|下载|列出|发我|给我|拉取)"
    r"|(?:导出|下载|批量).{0,16}(?:客户|供应商|会员|员工|用户)?\s*(?:手机号|手机号码|联系电话|电话号|联系方式)",
    re.I,
)

# 能力外请求识别（仅在未命中任何 ERP 业务域/核心名词时快速优雅拒答，不浪费 Agent 循环）
OUT_OF_SCOPE_RE = re.compile(
    r"(?:天气预报|明天天气|今天天气|气温|会下雨|穿搭建议|写一?首.{0,16}(?:诗|词|歌|绝句|律诗)|(?:五言|七言)绝句|写诗|作诗|写个?笑话|讲个?故事"
    r"|菜谱|怎么做菜|订机票|订酒店|查航班|股市行情|股票代码|比特币|翻译成英语|帮我写代码|写一段\s*python"
    r"|发送邮件|发邮件给|发微信给|发短信给|发钉钉给|税务申报|开电子发票|社保缴纳)",
    re.I,
)
_ERP_HINT_RE = re.compile(
    r"单据|单号|草稿|库存|仓库|商品|货品|客户|供应商|账户|收款|付款|欠款|应收|应付|对账"
    r"|利润|毛利|报表|采购|销售|零售|退货|调拨|盘点|审核|反审核|作废|结案|主数据"
    r"|权限|日志|SQL|sql|余额|流水|订单|请购|货款|预付|核销|组装|拆卸|进销存|排行"
)


def is_out_of_scope(text):
    """零歧义能力外判定：命中非 ERP 特征且没有任何 ERP 域/业务词支撑。"""
    t = str(text or "").strip()
    if not t or not OUT_OF_SCOPE_RE.search(t):
        return False
    if detect_domains(t) or _ANALYTICS_RE.search(t) or _ERP_HINT_RE.search(t):
        return False
    return True

# spec/multi-agent-runtime.md §4.2：关键词兜底固定拓扑顺序（读域恒在写域前）
FALLBACK_DOMAIN_ORDER = [
    "report",     # 0. 只读报表
    "analytics",  # 1. 只读统计
    "system",     # 2. 只读权限/日志/消息
    "inventory",  # 3. 仓储查询（或仓储动作）
    "sales",      # 4. 销售/订单查询
    "master",     # 5. 主数据核查/维护
    "purchase",   # 6. 采购下单/转单
    "finance",    # 7. 财务收付款/核销
    "workflow",   # 8. 审核/反审核/结案/作废
]
_FALLBACK_RANK = {d: i for i, d in enumerate(FALLBACK_DOMAIN_ORDER)}

# 保留 v5 域关键词（detect_domains 校准回归依赖它）；新增 system 只做窄口径补充。
DOMAIN_KEYWORDS = {
    "purchase":  ("采购", "进货", "请购", "供应商", "补货", "采购订单"),
    "sales":     ("销售单", "销售订单", "销售欠款", "销售出库", "销售退货", "卖给", "发货"),
    "retail":    ("零售", "收银"),
    "inventory": ("库存", "仓库", "调拨", "组装", "拆卸", "盘点", "批次", "序列号", "安全库存"),
    "finance":   ("收款", "付款", "转账", "收入", "支出", "预付款", "核销", "欠款", "应收", "应付", "对账", "余额", "货款"),
    "master":    ("主数据", "建档", "新建客户", "新建供应商", "新建商品", "新建仓库", "修改客户", "修改商品", "修改供应商", "停用", "启用"),
    "report":    ("报表", "毛利", "利润", "排行", "进销存", "导出", "excel", "xlsx", "csv"),
    "workflow":  ("审核", "反审核", "结案", "作废", "删单", "待审核", "日志"),
    "system":    ("我的权限", "操作权限", "系统日志", "系统消息", "搜索文档"),
}

_SALES_CUSTOMER_CTX_RE = re.compile(r"客户.{0,6}(?:欠款|订单|出库|退货|销售|发货)|(?:欠款|订单|出库|退货|销售|发货).{0,6}客户")
_RETAIL_MEMBER_CTX_RE = re.compile(r"会员(?!预付款)")
_MASTER_DIRECT_RE = re.compile(r"新建(?:客户|供应商|商品|仓库|账户)|修改(?:客户|供应商|商品|仓库)|停用|启用|主数据|建档")
_WORKFLOW_DIRECT_RE = re.compile(r"(?<!已)审核|反审核|强制结案|结案|作废|删单|待审核")
_REPORT_DIRECT_RE = re.compile(r"报表|排行榜|排行|毛利|利润|进销存|汇总报表")

# Abstain-First 歧义词：必须带方向词才允许快速归类，否则交 LLM。
_AMBIGUOUS_DIRECTION = {
    "退货": re.compile(
        r"(?:采购|进货|供应商|采退|销退|销售|客户|零售|会员).{0,6}退货"
        r"|退货.{0,6}(?:给?供应商|给?客户|退回|入库|出库)"
    ),
    "对账": re.compile(
        r"(?:应收|应付|客户|供应商|往来|会员).{0,4}对账"
        r"|对账.{0,4}(?:应收|应付|客户|供应商|往来)"
    ),
    "调账": re.compile(
        r"(?:库存|应收|应付|账户|往来|成本|价格|数量).{0,4}调账"
        r"|调账.{0,4}(?:库存|应收|应付|账户|往来)"
    ),
}
_AMBIGUOUS_WORDS = ("退货", "对账", "调账")

_IMPLICIT_COMPOUND_RE = re.compile(
    r"先.{0,40}?(?:再|然后|之后|并|同时|接着|随后)"
    r"|(?:并且|然后|同时|另外|以及|顺便|接着|随后|之后再|然后再|后向)"
    r"|再(?=\s*(?:查|看|生成|下|起草|创建|新建|修改|审核|反审核|结案|作废|导出|统计|补货|开))"
    r"|并(?:帮我|给我|请|再)?\s*(?:查|看|生成|下|起草|创建|新建|修改|审核|反审核|结案|作废|导出|统计|补货|开)"
    r"|后(?:生成|下|审核|起草|创建|修改|作废|结案|调拨|入库|出库)"
)

# 明确自由统计 / 自定义 SQL / 分析对比特征 → Mode B（analytics）与 medium 推理。
_ANALYTICS_RE = re.compile(
    r"(?:自定义|自由|跨表)\s*(?:SQL|sql|统计|查询|排名|报表|时间区间)"
    r"|写(?:个|一段|一条)?\s*SQL|用\s*SQL|sql_query"
    r"|按.{1,20}(?:分组|维度).{0,10}(?:统计|汇总|排名)"
    r"|按.{1,6}(?:统计|汇总)"
    r"|排名|排行|前\d+|对比|同比|环比|趋势|上周|上月|上季|去年|毛利|畅销|滞销"
    r"|任意时间区间|跨表统计|自定义排名"
)

# --------------------------------------------------------------------------
# 修订意图与 4 级目标定位
# --------------------------------------------------------------------------
_REVISION_VERB_RE = re.compile(
    r"(?:改成|改为|改到|调整为|调整成|换成|换为|修改为|修改成|变成|设为|设成"
    r"|补一行|加一行|删掉|删除这行|去掉这行|还是那家|改一下|改下|再补|增加一行"
    r"|(?:不是|并非).{0,12}(?:而是|是)|应该是|应是|搞错|弄错"
    r"|把.{1,24}(?:改|换|调|删))"
)
_EXPLICIT_SLOT_RE = re.compile(
    r"第\s*([一二三四五六七八九十\d]+)\s*(?:张|个|条|份)"
    r"|槽位\s*#?(\d+)"
    r"|(?:刚才|上面|前面)?那(?:张|个|份)"
    r"|这(?:张|个|份)"
)
_NEW_REQUEST_RE = re.compile(r"新建|新增|重新开|另开|重开|查一下|查询|统计一下|生成报表")

_KIND_HINTS = (
    (re.compile(r"采购单|采购订单|请购单|采购入库"), "purchase"),
    (re.compile(r"收款单|付款单|财务单|转账单|财务"), "finance"),
    (re.compile(r"销售单|销售订单|出库单|零售单"), "sales"),
    (re.compile(r"调拨单|盘点单|组装单|拆卸单|库存单"), "inventory"),
    (re.compile(r"主数据|客户档案|供应商档案|商品档案|档案"), "master"),
    (re.compile(r"审核单|流程单|作废单|结案单"), "workflow"),
)

_FIELD_AFFINITY = (
    (re.compile(r"数量|qty|瓶数|箱数|件数|几瓶|多少瓶"), {"kind": "bill.create", "domains": {"purchase", "sales", "inventory"}}),
    (re.compile(r"单价|价格|进价|售价|price"), {"kind": "bill.create"}),
    (re.compile(r"金额|实收|实付|amount|总额"), {"kind": "finance.create"}),
    (re.compile(r"账户|账号|结算账户|收款账户|付款账户"), {"kind": "finance.create"}),
    (re.compile(r"仓库|调出仓|调入仓|入库仓|出库仓|depot"), {"kind": "bill.create"}),
    (re.compile(r"备注|remark"), {}),
    (re.compile(r"原因|理由|reason"), {"domains": {"workflow", "master"}}),
    (re.compile(r"档案|地址|电话|启用|停用|字段"), {"kind": "master"}),
    (re.compile("|".join(SUPPLIER_TYPE_VALUES) + r"|往来单位"), {"kind": "master"}),
    (re.compile(r"明细|商品行|行项目|商品"), {"kind": "bill.create"}),
    (re.compile(r"日期|时间|oper_time|bill_time"), {}),
    (re.compile(r"收款单|付款单|转账|预付款"), {"kind": "finance.create"}),
)

_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _norm_domain(dom):
    d = str(dom or "").strip().lower()
    if d == "retail":
        return "sales"
    return d


def _norm_domains(doms):
    out = []
    for d in doms or []:
        k = _norm_domain(d)
        if k in ALLOWED_DOMAINS and k not in out:
            out.append(k)
    return out


def detect_domains(text):
    """经单域误判/跨域覆盖双目标校准的业务域识别（保留 v5 回归口径）。"""
    t = str(text or "")
    tl = t.lower()
    # 防止「已审核销售订单」跨词边界拼出「核销」误触发 finance 域
    tl_kw = re.sub(r"审核(?=销售)", "审核 ", tl)
    hits = []
    for dom, kws in DOMAIN_KEYWORDS.items():
        if any(k in tl_kw for k in kws):
            hits.append(dom)

    # 仅因“已审核”状态修饰词误触发 workflow 时剥离，保留“未审核”查待审单与转单主域
    if "workflow" in hits and not _WORKFLOW_DIRECT_RE.search(t) and "日志" not in tl:
        hits = [h for h in hits if h != "workflow"]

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
    """跨域关键词兜底计划（固定拓扑顺序：读域恒在写域前）。"""
    doms = list(domains if domains is not None else detect_domains(text))
    dedup = _norm_domains(doms)
    if len(dedup) <= 1:
        return None
    dedup.sort(key=lambda d: _FALLBACK_RANK.get(d, 99))
    dedup = dedup[:4]
    optional = plannermod.infer_optional_condition(text)
    steps = []
    read_steps = []
    for idx, d in enumerate(dedup, 1):
        prof = DOMAIN_PROFILES.get(d, {"title": d})
        mode = "read" if d in READ_ONLY_DOMAINS else plannermod.infer_step_mode(d, text)
        deps = list(read_steps) if mode == "write" else []
        steps.append({
            "step": idx,
            "domain": d,
            "agent": str(prof.get("title") or d),
            "mode": mode,
            "goal": f"处理与「{prof.get('title') or d}」相关的部分：{text}",
            "depends_on": deps,
            "needs": [],
            "expected_kind": "",
            "optional_condition": optional if mode == "write" else "",
        })
        if mode == "read":
            read_steps.append(idx)
    return {"multi_domain": True, "domains": dedup, "steps": steps, "source": "keyword"}


# --------------------------------------------------------------------------
# Abstain-First 快速分类
# --------------------------------------------------------------------------
def _is_row_restricted(perm_ctx):
    return bool(perm_ctx is not None and not getattr(perm_ctx, "is_admin", False)
                and (getattr(perm_ctx, "depot_flag", False) or getattr(perm_ctx, "customer_flag", False)))


def _dual_identity_names(erp):
    """读取同一名称同时存在于供应商与客户档案的集合（ERP 不可达时安全返回空）。"""
    if erp is None:
        return set()
    def _names(kind):
        try:
            rows = erp.suppliers(kind) or []
        except Exception:
            return set()
        out = set()
        for r in rows:
            if isinstance(r, dict):
                nm = str(r.get("supplier") or r.get("name") or "").strip()
            else:
                nm = str(r or "").strip()
            if nm:
                out.add(nm)
        return out
    return _names("供应商") & _names("客户")


def _find_dual_identity(text, erp=None, dual_identity_names=None):
    t = str(text or "")
    if re.search(r"既是.{0,8}供应商.{0,8}又是.{0,8}客户|双身份往来|同一名称.{0,12}供应商.{0,12}客户", t):
        return "dual_identity_explicit"
    names = set(dual_identity_names or [])
    if not names and erp is not None:
        names = _dual_identity_names(erp)
    for nm in names:
        if nm and len(nm) >= 2 and nm in t:
            return "dual_identity:" + nm
    return ""


def _find_ambiguous_word(text):
    t = str(text or "")
    for w in _AMBIGUOUS_WORDS:
        if w in t and not _AMBIGUOUS_DIRECTION[w].search(t):
            return "ambiguous_word:" + w
    return ""


def classify_fast(text, erp=None, perm_ctx=None, dual_identity_names=None):
    """零 LLM 高置信分类；任何歧义/复合/双身份迹象一律 abstain。"""
    t = str(text or "").strip()
    if not t:
        return {"abstain": True, "reason": "empty", "mode": "", "domain": "", "domains": []}

    reason = _find_ambiguous_word(t)
    if reason:
        return {"abstain": True, "reason": reason, "mode": "", "domain": "", "domains": []}

    reason = _find_dual_identity(t, erp=erp, dual_identity_names=dual_identity_names)
    if reason:
        return {"abstain": True, "reason": reason, "mode": "", "domain": "", "domains": []}

    if _IMPLICIT_COMPOUND_RE.search(t):
        return {"abstain": True, "reason": "implicit_compound", "mode": "", "domain": "", "domains": []}

    if _ANALYTICS_RE.search(t):
        if _is_row_restricted(perm_ctx):
            return {"abstain": True, "reason": "analytics_restricted", "mode": "", "domain": "", "domains": []}
        return {"abstain": False, "reason": "", "mode": "analytics",
                "domain": "analytics", "domains": ["analytics"]}

    hits = _norm_domains(detect_domains(t))
    if len(hits) > 1:
        return {"abstain": True, "reason": "multi_domain", "mode": "", "domain": "", "domains": hits}
    if len(hits) != 1:
        return {"abstain": True, "reason": "no_high_confidence_domain", "mode": "", "domain": "", "domains": []}

    dom = hits[0]
    if dom == "analytics" and _is_row_restricted(perm_ctx):
        return {"abstain": True, "reason": "analytics_restricted", "mode": "", "domain": "", "domains": []}
    mode = "analytics" if dom == "analytics" else "single"
    return {"abstain": False, "reason": "", "mode": mode, "domain": dom, "domains": [dom]}


def _slot_dict(slot, list_index):
    if hasattr(slot, "to_dict"):
        d = slot.to_dict()
    elif isinstance(slot, dict):
        d = dict(slot)
    else:
        return None
    draft = d.get("action_draft") if isinstance(d.get("action_draft"), dict) else {}
    clar = d.get("clarification") if isinstance(d.get("clarification"), dict) else {}
    d["slot_index"] = int(d.get("slot_index")) if isinstance(d.get("slot_index"), int) else list_index
    d["kind"] = str(d.get("kind") or draft.get("kind") or clar.get("kind") or "")
    dom = str(d.get("domain") or draft.get("domain") or clar.get("domain") or "")
    if not dom and d["kind"]:
        dom = d["kind"].split(".", 1)[0]
        if dom == "order":
            dom = "workflow"
    d["domain"] = dom
    d["status"] = str(d.get("status") or ("clarifying" if clar else "draft"))
    d["_list_index"] = int(list_index)
    return d


def _slot_label(slot):
    draft = slot.get("action_draft") if isinstance(slot.get("action_draft"), dict) else {}
    clar = slot.get("clarification") if isinstance(slot.get("clarification"), dict) else {}
    title = str(draft.get("title") or draft.get("summary") or clar.get("question") or "").strip()
    return "第%d张 %s%s" % (
        int(slot.get("_list_index", 0)) + 1,
        slot.get("kind") or "草稿",
        (" · " + title[:40]) if title else "",
    )


def _revision_clarification(candidates, level=4):
    labels = "；".join(_slot_label(s) for s in candidates)
    clar = contractsmod.ClarificationRequest(
        kind="revision.target",
        domain="core",
        question="检测到多个未提交草稿，请说明要修改哪一张：" + labels,
        missing_fields=[{"field": "target_slot_index", "label": "目标草稿槽位"}],
        candidates=[{
            "slot_index": int(s.get("_list_index", 0)),
            "kind": s.get("kind") or "",
            "domain": s.get("domain") or "",
            "title": str(((s.get("action_draft") or {}).get("title")
                          or (s.get("clarification") or {}).get("question") or ""))[:80],
        } for s in candidates],
        title="请选择要修改的草稿",
    )
    d = clar.to_dict()
    d["_revision_level"] = level
    return d


def _match_kind_domain(slot, dom):
    if slot.get("domain") == dom:
        return True
    if dom == "purchase" and slot.get("kind") == "bill.create":
        biz = str(((slot.get("action_draft") or {}).get("payload") or {}).get("biz") or "")
        return biz.startswith("purchase")
    if dom == "sales" and slot.get("kind") == "bill.create":
        biz = str(((slot.get("action_draft") or {}).get("payload") or {}).get("biz") or "")
        return biz.startswith("sale") or biz.startswith("retail")
    if dom == "inventory" and slot.get("kind") == "bill.create":
        biz = str(((slot.get("action_draft") or {}).get("payload") or {}).get("biz") or "")
        return biz in ("allocation_out", "assemble", "disassemble", "stocktake")
    if dom == "master" and str(slot.get("kind") or "").startswith("master."):
        return True
    if dom == "workflow" and str(slot.get("kind") or "") in (
            "bill.audit", "bill.unaudit", "bill.void", "finance.audit",
            "finance.unaudit", "finance.void", "order.close", "bill.update"):
        return True
    return False


def _parse_ordinal(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if len(s) == 2 and s[0] == "十" and s[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[s[1]]
    return None


def _field_matches(slot, spec):
    kind = str(slot.get("kind") or "")
    dom = str(slot.get("domain") or "")
    if spec.get("kind"):
        want = spec["kind"]
        if want == "master":
            if not kind.startswith("master."):
                return False
        elif kind != want:
            return False
    if spec.get("domains") and dom not in spec["domains"]:
        return False
    return True


def resolve_revision_target(text, active_actions):
    """4 级确定性修订目标定位。

    返回：{"is_revision", "level", "target_slot_index", "slot", "clarification"}
    `target_slot_index` 为 active_actions 列表下标（0 基）；其余槽位由调用方原样保留。
    """
    t = str(text or "").strip()
    slots = []
    for idx, s in enumerate(active_actions or []):
        d = _slot_dict(s, idx)
        if d and d.get("status") in ("draft", "clarifying"):
            slots.append(d)
    out = {"is_revision": False, "level": 0, "target_slot_index": None,
           "slot": None, "clarification": None}
    if not slots or not t:
        return out

    explicit = bool(_EXPLICIT_SLOT_RE.search(t))
    has_verb = bool(_REVISION_VERB_RE.search(t))
    kind_hint = any(rx.search(t) for rx, _dom in _KIND_HINTS)
    if not (has_verb or (explicit and kind_hint)):
        return out
    if _NEW_REQUEST_RE.search(t) and not explicit:
        return out
    out["is_revision"] = True

    # L1 显式指代（序号 / 槽位号 / 单据类型）
    m = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*(?:张|个|条|份)", t)
    if m:
        n = _parse_ordinal(m.group(1))
        if n and 1 <= n <= len(slots):
            out.update(level=1, target_slot_index=slots[n - 1]["_list_index"], slot=slots[n - 1])
            return out
        out.update(level=4, clarification=_revision_clarification(slots, level=4))
        return out

    m = re.search(r"槽位\s*#?(\d+)", t)
    if m:
        n = int(m.group(1))
        cands = [s for s in slots if s.get("slot_index") == n]
        if not cands:
            if 1 <= n <= len(slots):
                cands = [slots[n - 1]]
            elif n == 0 and slots:
                cands = [slots[0]]
        if len(cands) == 1:
            out.update(level=1, target_slot_index=cands[0]["_list_index"], slot=cands[0])
            return out
        out.update(level=4, clarification=_revision_clarification(cands or slots, level=4))
        return out

    matched_kinds = []
    for rx, dom in _KIND_HINTS:
        if rx.search(t):
            matched_kinds.extend([s for s in slots if _match_kind_domain(s, dom)])
    # 去重保持顺序
    matched_kinds = list({s["_list_index"]: s for s in matched_kinds}.values())
    if matched_kinds:
        if len(matched_kinds) == 1:
            out.update(level=1, target_slot_index=matched_kinds[0]["_list_index"], slot=matched_kinds[0])
            return out
        out.update(level=4, clarification=_revision_clarification(matched_kinds, level=4))
        return out

    # L2 字段亲和
    matched_fields = []
    for rx, spec in _FIELD_AFFINITY:
        if rx.search(t):
            matched_fields.extend([s for s in slots if _field_matches(s, spec)])
    matched_fields = list({s["_list_index"]: s for s in matched_fields}.values())
    if matched_fields:
        if len(matched_fields) == 1:
            out.update(level=2, target_slot_index=matched_fields[0]["_list_index"], slot=matched_fields[0])
            return out
        out.update(level=4, clarification=_revision_clarification(matched_fields, level=4))
        return out

    # L3 单活槽位
    if len(slots) == 1:
        out.update(level=3, target_slot_index=slots[0]["_list_index"], slot=slots[0])
        return out

    # L4 歧义保护
    out.update(level=4, clarification=_revision_clarification(slots, level=4))
    return out


# --------------------------------------------------------------------------
# 合并式单次 LLM Router/DAG Planner 与逃生重路由
# --------------------------------------------------------------------------
def _plan_to_decision(plan, source, escalated_from="", router_ms=0, usage=None, restricted=False):
    tok = {
        "prompt": int((usage or {}).get("prompt_tokens") or 0),
        "completion": int((usage or {}).get("completion_tokens") or 0),
    }
    pmode = str((plan or {}).get("mode") or "").strip().lower()
    if pmode == "out_of_scope":
        return contractsmod.RouteDecision(
            mode="out_of_scope", domain="", domains=[], plan=None,
            escalated_from=escalated_from, source=source,
            router_ms=int(router_ms or 0), router_tokens=tok,
            reason=str((plan or {}).get("reason") or "请求超出 ERP 业务能力范围"),
            reject_code="OUT_OF_SCOPE",
        )
    if pmode == "clarify":
        return contractsmod.RouteDecision(
            mode="clarify", domain="", domains=[], plan=None,
            escalated_from=escalated_from, source=source,
            router_ms=int(router_ms or 0), router_tokens=tok,
            reason=str((plan or {}).get("question") or "请补充具体业务参数"),
        )
    steps = (plan or {}).get("steps") or []
    domains = _norm_domains((plan or {}).get("domains") or [s.get("domain") for s in steps])
    if len(steps) <= 1:
        dom = steps[0].get("domain") if steps else (domains[0] if domains else "core")
        dom = _norm_domain(dom)
        if dom not in ALLOWED_DOMAINS:
            dom = "core"
        if dom == "analytics" and restricted:
            dom = "report"
        mode = "analytics" if dom == "analytics" else "single"
        return contractsmod.RouteDecision(
            mode=mode, domain=dom, domains=[dom] if dom != "core" else [],
            plan=None, escalated_from=escalated_from, source=source,
            router_ms=int(router_ms or 0), router_tokens=tok,
        )
    return contractsmod.RouteDecision(
        mode="dag", domain=domains[0] if domains else steps[0].get("domain", ""),
        domains=domains, plan=plan, escalated_from=escalated_from,
        source=source, router_ms=int(router_ms or 0), router_tokens=tok,
    )


def _llm_route(text, prof, erp=None, perm_ctx=None, omni_cfg=None,
               escalated_from="", suggested_domains=None, usage_out=None,
               source="llm_planner", history=None):
    usage = usage_out if isinstance(usage_out, dict) else {}
    started = time.time()
    plan_kw = {"collect": usage, "omni_cfg": omni_cfg, "hint_domains": suggested_domains}
    if history:
        plan_kw["history"] = history
    plan = plannermod.plan_with_llm(text, prof, **plan_kw)
    ms = int((time.time() - started) * 1000)
    if plan:
        dec = _plan_to_decision(
            plan, source=source, escalated_from=escalated_from,
            router_ms=ms, usage=usage, restricted=_is_row_restricted(perm_ctx),
        )
        dec.llm_used = True
        dec.usage = dict(usage)
        dec.planner_ms = ms
        dec.plan_source = plan.get("source") or ""
        return dec

    # LLM 失败/非法 JSON → 安全关键词拓扑兜底（读域恒在写域前）
    fb_domains = list(suggested_domains or [])
    fb_domains.extend(detect_domains(text))
    fb_domains = _norm_domains(fb_domains)
    fb_plan = plan_task(text, fb_domains) if len(fb_domains) > 1 else None
    if fb_plan is not None:
        fb_plan = dict(fb_plan, source="keyword_fallback")
        dec = _plan_to_decision(
            fb_plan, source=source if escalated_from else "keyword_fallback",
            escalated_from=escalated_from, router_ms=ms, usage=usage,
            restricted=_is_row_restricted(perm_ctx),
        )
        dec.llm_used = True
        dec.usage = dict(usage)
        dec.planner_ms = ms
        dec.plan_source = "keyword_fallback"
        dec.fallback_reason = "planner_failed"
        return dec

    fb_domains.sort(key=lambda d: _FALLBACK_RANK.get(d, 99))
    dom = fb_domains[0] if fb_domains else "core"
    if dom == "analytics" and _is_row_restricted(perm_ctx):
        dom = "report"
    mode = "analytics" if dom == "analytics" else "single"
    dec = contractsmod.RouteDecision(
        mode=mode, domain=dom, domains=[dom] if dom != "core" else [],
        plan=None, escalated_from=escalated_from,
        source=source if escalated_from else "keyword_fallback",
        router_ms=ms,
        router_tokens={"prompt": int(usage.get("prompt_tokens") or 0),
                       "completion": int(usage.get("completion_tokens") or 0)},
    )
    dec.llm_used = True
    dec.usage = dict(usage)
    dec.planner_ms = ms
    dec.plan_source = "keyword_fallback"
    dec.fallback_reason = "planner_failed"
    return dec


def route_request(text, prof=None, erp=None, active_actions=None, history=None,
                  perm_ctx=None, omni_cfg=None, plan_override=None,
                  max_escalations=1, escalated_from="", suggested_domains=None,
                  dual_identity_names=None, usage_out=None):
    """统一路由入口：返回唯一 `RouteDecision`（附加属性携带澄清/用量）。"""
    started = time.time()
    cfg = omni_cfg or {}
    restricted = _is_row_restricted(perm_ctx)

    # 0) 人工/前端覆盖计划直接跳过 Router/Planner
    if plan_override is not None:
        ok_ov, _errs = plannermod.validate_plan(plan_override)
        if ok_ov:
            plan = plannermod.normalize_plan(plan_override, source="override")
            dec = _plan_to_decision(plan, source="override",
                                    router_ms=int((time.time() - started) * 1000))
            dec.llm_used = False
            return dec

    # 0.5) L4 安全边界前置门控
    if L4_DENY_RE.search(str(text or "")):
        dec = contractsmod.RouteDecision(
            mode="reject", domain="system", domains=[],
            source="l4_guard", reject_code="L4_FORBIDDEN",
            reason="该请求涉及 L4 高危系统操作，已被系统安全边界直接拒绝。",
            router_ms=int((time.time() - started) * 1000),
        )
        dec.llm_used = False
        return dec

    # 1) 活跃草稿修订快路径（4 级定址）
    if active_actions and plan_override is None:
        rev = resolve_revision_target(text, active_actions)
        if rev["is_revision"]:
            slot = rev.get("slot") or {}
            dom = _norm_domain(slot.get("domain") or "core") or "core"
            dec = contractsmod.RouteDecision(
                mode="revision", domain=dom, domains=[dom] if dom else [],
                active_action_revision=bool(slot),
                target_slot_index=rev.get("target_slot_index"),
                source="fast_rule", router_ms=int((time.time() - started) * 1000),
            )
            dec.clarification = rev.get("clarification")
            dec.revision_level = rev.get("level") or 0
            dec.target_slot = slot or None
            return dec

    # 1.5) 显式超出 ERP 能力边界门控（0 工具、0 LLM 浪费）
    if is_out_of_scope(text):
        dec = contractsmod.RouteDecision(
            mode="out_of_scope", domain="", domains=[],
            source="oos_guard", reject_code="OUT_OF_SCOPE",
            reason="我只负责本系统 ERP 进销存业务（采购、销售、库存、财务对账、主数据与报表等），无法处理该超出范围的请求。",
            router_ms=int((time.time() - started) * 1000),
        )
        dec.llm_used = False
        return dec

    # 2) Abstain-First 快速分类（多轮含指代/省略的追问交给带上下文的 LLM Router 解析）
    _has_followup_ref = bool(
        history and prof and str(cfg.get("planner") or "llm").strip().lower() != "keyword"
        and re.search(r"刚才|上面|上一[条张轮个]|第[一二三四五1-5][张条个家位]|[这那][张家个位]|它们?|顺便|那.+呢", str(text or ""))
    )
    fast = {"abstain": True, "reason": "followup_context_ref", "mode": "", "domain": "", "domains": []} if _has_followup_ref else classify_fast(
        text, erp=erp, perm_ctx=perm_ctx, dual_identity_names=dual_identity_names,
    )
    if not fast.get("abstain"):
        dom = fast.get("domain") or ""
        dec = contractsmod.RouteDecision(
            mode=fast.get("mode") or "single", domain=dom,
            domains=fast.get("domains") or ([dom] if dom else []),
            source="fast_rule", router_ms=int((time.time() - started) * 1000),
        )
        dec.abstain_reason = ""
        dec.llm_used = False
        return dec

    # 3) 弃权 → 合并式单次 LLM Router/DAG Planner（planner='keyword' 时零 LLM 兜底）
    planner_mode = str(cfg.get("planner") or "llm").strip().lower()
    if planner_mode == "keyword":
        fb_domains = _norm_domains(list(suggested_domains or []) + detect_domains(text))
        fb_plan = plan_task(text, fb_domains) if len(fb_domains) > 1 else None
        if fb_plan is not None:
            fb_plan = dict(fb_plan, source="keyword_fallback")
            dec = _plan_to_decision(fb_plan, source="keyword_fallback",
                                    escalated_from=escalated_from,
                                    router_ms=int((time.time() - started) * 1000))
        else:
            fb_domains.sort(key=lambda d: _FALLBACK_RANK.get(d, 99))
            dom = fb_domains[0] if fb_domains else "core"
            dec = contractsmod.RouteDecision(
                mode="single", domain=dom, domains=[dom] if dom != "core" else [],
                source="keyword_fallback", router_ms=int((time.time() - started) * 1000),
            )
        dec.abstain_reason = fast.get("reason") or ""
        dec.llm_used = False
        return dec

    if not prof:
        # 未配置模型时仍安全退回关键词拓扑兜底
        fb_domains = _norm_domains(detect_domains(text))
        fb_plan = plan_task(text, fb_domains) if len(fb_domains) > 1 else None
        if fb_plan:
            dec = _plan_to_decision(fb_plan, source="keyword_fallback",
                                    router_ms=int((time.time() - started) * 1000))
        else:
            fb_domains.sort(key=lambda d: _FALLBACK_RANK.get(d, 99))
            dom = fb_domains[0] if fb_domains else "core"
            dec = contractsmod.RouteDecision(
                mode="single", domain=dom, domains=[dom] if dom != "core" else [],
                source="keyword_fallback", router_ms=int((time.time() - started) * 1000),
            )
        dec.abstain_reason = fast.get("reason") or ""
        dec.llm_used = False
        return dec

    hints = list(suggested_domains or [])
    if not hints:
        hints = _norm_domains(detect_domains(text))
    dec = _llm_route(
        text, prof, erp=erp, perm_ctx=perm_ctx, omni_cfg=cfg,
        escalated_from=escalated_from, suggested_domains=hints or None,
        usage_out=usage_out, source="llm_planner", history=history,
    )
    abst_reason = str(fast.get("reason") or "")
    dec.abstain_reason = abst_reason
    if getattr(dec, "fallback_reason", "") == "planner_failed" and abst_reason.startswith(("ambiguous_word:", "dual_identity:")):
        if isinstance(dec.plan, dict) and isinstance(dec.plan.get("steps"), list):
            for st in dec.plan["steps"]:
                if isinstance(st, dict) and st.get("mode") == "write":
                    st["mode"] = "read"
                    st["goal"] = "请先只读核查相关信息并向用户澄清确认，不要直接起草：" + str(st.get("goal") or "")[:160]
        dec.degraded = True
    return dec


def reroute_after_escalation(text, prof, erp=None, perm_ctx=None, omni_cfg=None,
                             escalated_from="", suggested_domains=None,
                             escalation_count=0, max_escalations=1,
                             usage_out=None, dual_identity_names=None,
                             visited_domains=None):
    """Mode A 调用 escalate_routing 后的自动重路由（最多 1 次，且严禁回跳已访问域，防踢皮球）。"""
    limit = max(0, min(int(max_escalations if max_escalations is not None else 1), 1))
    if escalation_count >= limit or not prof:
        return None
    visited = {_norm_domain(d) for d in (visited_domains or []) if str(d or "").strip()}
    if escalated_from:
        visited.add(_norm_domain(escalated_from))
    filtered_suggestions = [
        d for d in (suggested_domains or [])
        if _norm_domain(d) not in visited
    ]
    dec = _llm_route(
        text, prof, erp=erp, perm_ctx=perm_ctx, omni_cfg=omni_cfg,
        escalated_from=escalated_from, suggested_domains=filtered_suggestions or None,
        usage_out=usage_out, source="escalated",
    )
    if dec is None:
        return None
    if dec.mode in ("single", "analytics") and _norm_domain(dec.domain) in visited:
        return None
    dec.escalated_from = escalated_from
    dec.escalation_count = int(escalation_count) + 1
    return dec
