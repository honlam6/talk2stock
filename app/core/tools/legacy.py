#!/usr/bin/env python3
"""将原 ask._tools() 的 17 个核心工具无损迁移到 ToolRegistry。"""
from .. import ask as askmod
from .. import dbread as dbmod
from .. import retrieve as rmod
from . import aggregate_denied, clamp_rest_args, register_tool


def _obj_schema(props=None, required=None):
    sc = {"type": "object", "properties": props or {}}
    if required:
        sc["required"] = list(required)
    return sc


def _deny_if_scoped(ctx, what):
    """聚合/不可按行拆分的通道：受限成员直接拒绝（spec §6.2b）。"""
    reason = aggregate_denied(ctx, what)
    if reason:
        return {"error": reason}, None
    return None


def _scope_stock_query(data, note, ctx):
    """stock_query 返回后按授权仓库过滤 by_depot 并重算合计（禁止把无权仓库数量混入 total）。"""
    pctx = getattr(ctx, "perm_ctx", None)
    if pctx is None or pctx.is_admin or not getattr(pctx, "depot_restricted", False):
        return data, note
    if not isinstance(data, dict) or not isinstance(data.get("by_depot"), list):
        return data, note
    name2id = {}
    erp = getattr(ctx, "erp", None)
    try:
        for d in (erp.depots() or []):
            name2id[str(d.get("name"))] = d.get("id")
    except Exception:
        name2id = {}
    rows = [r for r in data["by_depot"]
            if isinstance(r, dict) and pctx.can_depot(name2id.get(str(r.get("depot"))))]
    total = round(sum(float(r.get("stock") or 0) for r in rows), 2)
    out = dict(data)
    out["by_depot"] = rows
    out["total"] = total
    out["scoped_by_depot"] = True
    unit = data.get("unit") or ""
    detail = "；".join(f"{r.get('depot')} {float(r.get('stock') or 0):g}" for r in rows) or "授权仓库内均无库存记录"
    new_note = f"（已按授权仓库过滤）「{data.get('material')}」当前库存 {total:g}{unit}。{detail}。"
    return out, new_note


@register_tool(
    name="stock_query", domain="inventory", core=True,
    desc="查某种商品库存，或按仓库/库存阈值查多商品库存 Top 列表（哪个仓、还剩多少）",
    args_schema=_obj_schema({
        "material": {"type": "string", "description": "商品名（可带型号，如 螺丝（M8×20））"},
        "material_id": {"type": "integer", "description": "商品 ID（同名多规格时用它精确指定）"},
        "depot": {"type": "string", "description": "仓库名，没说就空字符串"},
        "min_stock": {"type": "number", "description": "库存阈值筛选（如 500 查超过 500 的商品）"},
        "top": {"type": "integer", "description": "按仓或阈值查库存列表时返回条数，默认10，最大50"},
    }),
    args_hint='{"material":"商品名","material_id":0,"depot":"仓库名，没说就空字符串","min_stock":null,"top":10}',
    examples=["可乐还有多少库存", "成品仓里还有多少矿泉水", "总仓库存最多的前5个商品",
              "哪些商品库存超过500", "螺丝 M8×20 还有多少（同名多规格时带型号或用 material_id）"],
    domains=["inventory", "purchase", "sales"],
)
def _t_stock_query(args, ctx):
    a = args or {}
    depot = str(a.get("depot") or "").strip()
    name = str(a.get("material") or "").strip()
    mid = a.get("material_id")
    ok, reason = clamp_rest_args(ctx, depot=depot)
    if not ok:
        return {"error": reason}, None
    if not name and mid in (None, "") and not depot and (a.get("min_stock") is not None or a.get("top") is not None):
        denied = _deny_if_scoped(ctx, "全仓商品库存列表")
        if denied:
            return denied
    res = askmod._stock_query(a, ctx.erp)
    if isinstance(res, tuple) and len(res) == 3:
        data, note, extra = res
        data, note = _scope_stock_query(data, note, ctx)
        return data, note, extra
    data, note = res
    data, note = _scope_stock_query(data, note, ctx)
    if isinstance(data, dict) and isinstance(data.get("clarification"), dict):
        return data, note, {"clarification": data["clarification"]}
    return data, note


@register_tool(
    name="low_stock", domain="inventory", core=False,
    desc="哪些商品低于安全库存/安全下限/负库存/库存预警（按仓对照安全线，问安全库存预警必用它，不要手写 SQL）",
    args_schema=_obj_schema(),
    examples=["什么货快没了", "哪些商品库存低于安全库存", "有没有负库存或缺货预警"],
    domains=["inventory"],
)
def _t_low_stock(args, ctx):
    denied = _deny_if_scoped(ctx, "全仓安全库存预警")
    if denied:
        return denied
    return askmod._low_stock(args, ctx.erp)


@register_tool(
    name="today_stats", domain="core", core=True,
    desc="今天买了多少/卖了多少",
    args_schema=_obj_schema(),
    examples=["今天买了多少钱", "今天卖了多少", "今日采购和销售总额"],
    domains=["report", "purchase", "sales", "core"],
)
def _t_today_stats(args, ctx):
    denied = _deny_if_scoped(ctx, "今日采购销售汇总")
    if denied:
        return denied
    return askmod._today_stats(args, ctx.erp)


@register_tool(
    name="month_stats", domain="core", core=True,
    desc="按月查采购、销售、退货与现金流差额（默认本月）",
    args_schema=_obj_schema({
        "month": {"type": "string", "description": "月份 YYYY-MM，可空查本月"},
    }),
    examples=["本月销售额多少", "这个月采购了多少钱", "查 2026-11 月采购销售汇总"],
    domains=["report", "purchase", "sales", "core"],
)
def _t_month_stats(args, ctx):
    denied = _deny_if_scoped(ctx, "本月采购销售汇总")
    if denied:
        return denied
    return askmod._month_stats(args, ctx.erp)


@register_tool(
    name="debts", domain="finance", core=True,
    desc="谁欠我钱、我欠谁钱（应收应付）",
    args_schema={
        "type": "object",
        "properties": {
            "type": {"type": "string", "description": "应收|应付，可空查全部"},
            "limit": {"type": "integer", "description": "返回排行上限，可空"},
        },
    },
    examples=["谁欠我钱", "我欠供应商多少钱", "查看当前应收应付欠款总额"],
    domains=["finance"],
)
def _t_debts(args, ctx):
    denied = _deny_if_scoped(ctx, "应收应付欠款汇总")
    if denied:
        return denied
    return askmod._debts(args, ctx.erp)


@register_tool(
    name="account_balance", domain="finance", core=False,
    desc="查资金账户总余额、每个结算账户的实时余额与本月变动（权威账本口径，含期初与全部进销存/收付款流水；问资金余额/账户多少钱必须用它，不要手写 SQL）",
    args_schema=_obj_schema(),
    examples=["账户余额还有多少", "微信和银行卡各有多少钱", "查资金账户实时余额与本月变动"],
    domains=["finance"],
)
def _t_account_balance(args, ctx):
    return askmod._account_balance(args, ctx.erp)


@register_tool(
    name="ops_summary", domain="workflow", core=False,
    desc="查待审核单据数、待收款/待付款单据张数及应收应付合计（权威账本口径；问待审核/待收款/待付款张数必须用它，不要用 pay_type='月结' 猜）",
    args_schema=_obj_schema(),
    examples=["还有几张待审核单据", "有多少笔待收款", "待处理单据和待付款笔数汇总"],
    domains=["finance", "workflow"],
)
def _t_ops_summary(args, ctx):
    denied = _deny_if_scoped(ctx, "待办与应收应付汇总")
    if denied:
        return denied
    return askmod._ops_summary(args, ctx.erp)


@register_tool(
    name="recent_bills", domain="core", core=False,
    desc="按时间倒序查最近录入的单据（支持按审核状态 status 与单据子类型 sub_type 筛选；用于找未审核草稿或待反审核单号）",
    args_schema=_obj_schema({
        "status": {"type": "string", "description": "0=未审核草稿 / 1=已审核 / 空=全部"},
        "sub_type": {"type": "string", "description": "如 销售/采购/销售订单/采购订单/销售退货/采购退货，可空"},
        "limit": {"type": "integer", "description": "默认10，上限30"},
    }),
    examples=["最近录了哪些单", "最新几笔单据是什么", "找一张未审核单据", "找最近一张已审核的销售出库单"],
    domains=["core", "workflow", "report", "analytics", "purchase", "sales", "inventory", "finance"],
)
def _t_recent_bills(args, ctx):
    denied = _deny_if_scoped(ctx, "最近单据列表")
    if denied:
        return denied
    return askmod._recent_bills(args, ctx.erp)


@register_tool(
    name="stock_value", domain="inventory", core=False,
    desc="库存里的货总共值多少钱",
    args_schema=_obj_schema(),
    examples=["库存总货值多少", "仓库里的货值多少钱", "当前所有库存商品的总估值"],
    domains=["inventory"],
)
def _t_stock_value(args, ctx):
    denied = _deny_if_scoped(ctx, "全仓库存货值")
    if denied:
        return denied
    return askmod._stock_value(args, ctx.erp)


@register_tool(
    name="master_count", domain="master", core=False,
    desc="查系统里有多少个供应商/客户/商品/仓库/账户/单位/分类/部门（一步出准确数，排除停用和软删除）",
    args_schema=_obj_schema({
        "entity": {"type": "string", "description": "供应商|客户|商品|仓库|账户|单位|分类|收支项目|部门"},
    }),
    args_hint='{"entity":"供应商|客户|商品|仓库|账户|单位|分类|收支项目"}',
    examples=["系统里有多少个供应商", "有多少种商品", "统计客户仓库和账户总数"],
    domains=["master"],
)
def _t_master_count(args, ctx):
    ent = str((args or {}).get("entity") or (args or {}).get("kind") or "").strip()
    if ent in ("客户", "会员", "仓库", "customer", "member", "depot", "warehouse"):
        denied = _deny_if_scoped(ctx, f"{ent}计数")
        if denied:
            return denied
    return askmod._master_count(args, ctx.erp)


@register_tool(
    name="search_docs", domain="system", core=False,
    desc="查操作文档（怎么录单/什么字段必填/术语解释等概念问题）",
    args_schema=_obj_schema({"query": {"type": "string", "description": "检索词"}}),
    args_hint='{"query":"检索词"}',
    examples=["怎么录单", "什么字段必填", "查一下系统操作帮助文档"],
    domains=["system", "analytics"],
)
def _t_search_docs(args, ctx):
    return rmod.search_docs(str((args or {}).get("query") or ""))


@register_tool(
    name="search_history", domain="core", core=False,
    desc="搜历史单据（上次/之前跟谁买过什么、某商品进过几次货、原话找单）",
    args_schema=_obj_schema({"query": {"type": "string", "description": "检索词，如商品名或往来单位"}}),
    args_hint='{"query":"检索词，如商品名或往来单位"}',
    examples=["上次跟谁买的可乐", "历史买过的包装膜", "搜索历史单据里的原话记录"],
    domains=["core", "purchase"],
)
def _t_search_history(args, ctx):
    denied = _deny_if_scoped(ctx, "历史单据原话检索")
    if denied:
        return denied
    return rmod.search_history(str((args or {}).get("query") or ""))


@register_tool(
    name="query_bills", domain="core", core=True,
    desc="按往来单位/日期/商品查全部单据总数、正向金额、退货金额、退货净额及明细（DB全量统计不截断；问某客户/供应商一共多少张单、买了多少钱、退货净额必用它，不要自己写多条 SQL）",
    args_schema=_obj_schema({
        "party": {"type": "string", "description": "往来单位，可空"},
        "date": {"type": "string", "description": "YYYY-MM-DD或今天/昨天，可空"},
        "begin_date": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
        "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
        "month": {"type": "string", "description": "月份 YYYY-MM，可空"},
        "sub_type": {"type": "string", "description": "销售/采购/销售订单/采购订单/销售退货/采购退货，可空"},
        "status": {"type": "string", "description": "0=草稿；1=已审核；空=全部"},
        "material": {"type": "string", "description": "商品名，可空"},
        "limit": {"type": "integer", "description": "返回明细上限，默认30"},
    }),
    args_hint='{"party":"往来单位，可空","date":"YYYY-MM-DD或今天/昨天，可空","begin_date":"","end_date":"","month":"","sub_type":"","status":"","material":"商品名，可空","limit":30}',
    examples=["永辉超市一共买了多少", "昨天有哪些采购单", "查某供应商的累计交易单数和退货净额"],
    domains=["core", "purchase", "sales", "workflow", "report", "analytics"],
)
def _t_query_bills(args, ctx):
    a = args or {}
    party = str(a.get("party") or "").strip()
    sub_type = str(a.get("sub_type") or "").strip()
    # 按单据子类型或实际往来单位身份判定 is_customer，避免误拦供应商查询
    if sub_type in ("采购", "采购订单", "采购退货", "请购单"):
        is_customer = False
    elif sub_type in ("销售", "销售订单", "销售退货", "零售", "零售退货"):
        is_customer = True
    else:
        is_customer = True
        erp = getattr(ctx, "erp", None)
        if party and erp is not None and hasattr(erp, "find_party"):
            try:
                cus_row, _ = erp.find_party(party, "客户")
                sup_row, _ = erp.find_party(party, "供应商")
                if sup_row and not cus_row:
                    is_customer = False
            except Exception:
                pass
    ok, reason = clamp_rest_args(ctx, party=party, is_customer=is_customer)
    if not ok:
        return {"error": reason}, None
    denied = _deny_if_scoped(ctx, "全量单据统计")
    if denied:
        return denied
    return askmod._query_bills(a, ctx.erp)


@register_tool(
    name="procurement_suggest", domain="purchase", core=False,
    desc="哪些商品该补货、建议采购多少（按近30天销量/当前库存/安全库存/采购周期确定性计算，数字可复算）",
    args_schema=_obj_schema({"days": {"type": "integer", "description": "销量统计天数，可空默认30"}}),
    args_hint='{"days":"销量统计天数，可空默认30"}',
    examples=["哪些商品需要补货", "智能采购建议", "帮我算一下建议补货数量"],
    domains=["purchase", "inventory"],
)
def _t_procurement_suggest(args, ctx):
    denied = _deny_if_scoped(ctx, "全仓补货建议")
    if denied:
        return denied
    return askmod._procurement_suggest(args, ctx.erp)


@register_tool(
    name="sql_query", domain="core", core=True,
    desc="对 ERP 全库只读 SQL 查询：任意表的清单/数量/明细/汇总/排名/时间区间，专用工具没覆盖的问题一律用它",
    args_schema=_obj_schema({
        "sql": {"type": "string", "description": "单条 SELECT；软删除表加 delete_flag='0'；大表带 LIMIT"},
    }, required=["sql"]),
    args_hint='{"sql":"单条 SELECT；表结构见上下文；软删除表加 delete_flag 为 0 的条件；大表带 LIMIT"}',
    examples=["上月销量前五的商品", "按客户统计销售排名", "用只读 SQL 查询自定义时间区间统计"],
    domains=["core", "analytics"],
)
def _t_sql_query(args, ctx):
    denied = _deny_if_scoped(ctx, "自由 SQL 查询")
    if denied:
        return denied
    return dbmod.sql_query(args)


@register_tool(
    name="db_schema", domain="core", core=True, internal=True,
    desc="看某张表的全部字段与取值样本（写 SQL 前不确定字段/枚举值先查它）",
    args_schema=_obj_schema({"table": {"type": "string", "description": "表名，如 jsh_supplier"}}),
    args_hint='{"table":"表名，如 jsh_supplier"}',
    examples=["查看表字段结构", "查 jsh_supplier 表有哪些列", "查看数据库表结构与字段枚举"],
    domains=["core", "analytics"],
)
def _t_db_schema(args, ctx):
    denied = _deny_if_scoped(ctx, "表结构探查")
    if denied:
        return denied
    return dbmod.db_schema(args)


_DRAFT_BIZ_ENUM = [
    "purchase_apply", "purchase_order", "purchase_in", "purchase_return",
    "sale_order", "sale_out", "sale_return", "retail_out", "retail_back",
    "other_in", "other_out", "allocation_out", "assemble", "disassemble", "stocktake",
]
_DRAFT_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "qty": {"type": "number"},
        "unit": {"type": "string"},
        "price": {"type": "number"},
        "actual_qty": {"type": "number"},
        "tax_rate": {"type": "number"},
        "material_id": {"type": "integer"},
        "model": {"type": "string"},
        "m_type": {"type": "string"},
    },
    "required": ["name"],
    "additionalProperties": True,
}
_DRAFT_BILL_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "description": "用户的业务原话"},
        "attachment": {"type": "string", "description": "附件编号或文件名"},
        "biz": {"type": "string", "enum": _DRAFT_BIZ_ENUM, "description": "单据业务类型"},
        "party": {"type": "string"},
        "depot": {"type": "string"},
        "to_depot": {"type": "string"},
        "account": {"type": "string"},
        "pay_type": {"type": "string"},
        "remark": {"type": "string"},
        "items": {"type": "array", "items": _DRAFT_ITEM_SCHEMA},
        "bills": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
    },
    "anyOf": [{"required": ["text"]}, {"required": ["bills"]}, {"required": ["biz", "items"]}],
}


@register_tool(
    name="draft_order", domain="core", core=True, risk="L1", read_only=False,
    desc="用户要录单/新建出入库单/生成草稿时直接调用（支持采购入库/销售出库/退货/其他出入库；只出预览绝不写库）",
    args_schema=_DRAFT_BILL_SCHEMA,
    args_hint='{"text":"用户的业务原话（结合会话补全代词）"}',
    examples=["给永辉卖50瓶可乐", "进货100卷拉伸膜", "会员零售出库 3 瓶雪碧，微信收款", "录一张销售退货单"],
    domains=["core", "purchase", "sales"],
    aliases=["录单", "开单", "出入库"],
    terminal_on_draft=True,
)
def _t_draft_order(args, ctx):
    p = dict(args or {})
    # 统一适配器：结构化单张 / 批量 / 自然语言原话三条路径都收口到同一工具。
    if isinstance(p.get("bills"), list) and p.get("bills"):
        from . import v8_facade as _facade
        return _facade.execute_draft_bill_batch(p, ctx)
    if p.get("biz") and isinstance(p.get("items"), list) and p.get("items"):
        from . import v8_facade as _facade
        return _facade.execute_draft_bill_structured(p, ctx)
    return askmod._draft_order(
        p, ctx.erp, on_event=ctx.on_event,
        images=ctx.images, previous_draft=ctx.previous_draft,
        attachments=ctx.attachments,
    )
