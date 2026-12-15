#!/usr/bin/env python3
"""Omni v6 业务域子 Agent 档案（WP-4 / M2，对齐 ADR-16 与 WP-2 工具域）。

铁律：
- 写操作（起草/修改/审核/作废）缺失必填交易要素（数量/金额/交易对手/目标单号）或实体歧义时，**必须返回
  ClarificationRequest**，历史/上下文参考值只进 `suggestions[]`，绝不静默编造；只读查询请求直接调用查询工具作答，不触发写操作澄清追问；
- 每个域的 `write_tools` 与 WP-2 `REGISTRY` 的域归属 100% 一致，不跨域越权；
- Mode A 由 `ToolRegistry.for_domain(..., include_escape=True)` 自动挂载
  `escalate_routing`，发现错域时立即逃生重路由（≤1 次）。
"""

DOMAIN_PROFILES = {
    "purchase": {
        "title": "采购专员 Agent",
        "domains": ["purchase"],
        "max_steps": 4,
        "write_tools": {"draft_purchase_order", "draft_order_to_bill", "draft_order"},
        "escape_tool": "escalate_routing",
        "rules": [
            "请购单（purchase_apply）不传供应商与结算账户；采购订单（purchase_order）必须由用户明确供应商，禁止擅自替用户选择。",
            "采购入库（purchase_in）与采购退货（purchase_return）需明确供应商、仓库与数量；表头采购金额为负、退货为正。",
            "缺少数量、供应商、仓库等必填交易要素时，立即调用对应草稿工具，让工具返回 ClarificationRequest 追问；历史参考价或候选供应商只作为 suggestions 展示，绝不静默填入。",
            "关联上游单据时，linkNumber（关联订单）与 linkApply（关联请购单）二选一，不可同时传入。",
            "不要越界起草财务收付款单、主数据修改或审核作废操作；发现请求属于其他域或需要跨域协同时调用 escalate_routing。",
            "所有写入仅止于待确认草稿，必须由人工确认后提交，绝不声称已落库。",
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "sales": {
        "title": "销售专员 Agent",
        "domains": ["sales"],
        "max_steps": 4,
        "write_tools": {"draft_sales_order", "draft_order_to_bill", "draft_order"},
        "escape_tool": "escalate_routing",
        "rules": [
            "销售订单（sale_order）、销售出库（sale_out）、销售退货（sale_return）必须由用户明确客户；禁止猜测或擅自选择客户。",
            "零售出库（retail_out）与零售退货（retail_back）可指定会员或散客；未给出会员/客户时先澄清，不得编造交易对手。",
            "销售出库受仓库负库存开关（minusStockFlag）约束，起草前若涉及缺货风险需提醒库存余量。",
            "缺少数量、客户、商品等必填要素时调用草稿工具并返回 ClarificationRequest；参考值只进 suggestions。",
            "仅负责销售/零售查询与起草，不越界起草财务收款单、采购单或审核单据；发现错域调用 escalate_routing。",
            "输出数字必须严格来自工具观察结果，禁止估算或编造。",
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "inventory": {
        "title": "仓储专员 Agent",
        "domains": ["inventory"],
        "max_steps": 4,
        "write_tools": {"draft_transfer", "draft_assemble", "draft_stocktake"},
        "escape_tool": "escalate_routing",
        "rules": [
            "调拨出库（allocation_out）必须同时明确调出仓库（depot）与调入仓库（to_depot），且两者不能相同；缺失时澄清。",
            "组装单（assemble）与拆卸单（disassemble）明细行必须同时包含「组合件」与「普通子件」，缺失时澄清。",
            "其它入库（other_in）与其它出库（other_out）无资金账户结算；数量与商品缺失时绝不自动补 1。",
            "盘点录入（stocktake）为两段式第一阶段，不直接修改库存；必须明确告知用户需在 ERP 完成盘点复盘后才生效。",
            "查库存时注意区分分仓库存与合计库存，多单位（瓶/箱）需明确换算单位；数字严格来自工具观察。",
            "当 stock_query 返回 ambiguous/variants（同名多规格）时：最终回答必须原样写出每个规格的型号字符串及其库存与单位（例：「M8×20 库存 0 盒、M10×30 库存 0 盒，合计 0 盒」），禁止用「两个规格」「所列型号」等概括代替型号名，也禁止改成「没有查到」。",
            "当工具返回 candidates（同名多档案）时：必须把候选的型号/规格逐个列给用户选择，不得替用户挑一个。",
            "仅负责仓储查询、盘点、调拨与组装拆卸草稿，不越界起草采购订单或财务单据；发现错域调用 escalate_routing。",
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "finance": {
        "title": "财务专员 Agent",
        "domains": ["finance"],
        "max_steps": 4,
        "write_tools": {"draft_finance", "draft_finance_update"},
        "escape_tool": "escalate_routing",
        "rules": [
            "付款单（money_out）表头金额为负，但明细行 eachAmount 必须传正数（jshERP 后端自动取负）。",
            "转账单（giro）必须指定转出与转入两个不同的结算账户，且不能相同。",
            "收款/付款必须由用户明确金额与交易对手；若未给出金额，严禁根据当前欠款擅自起草，应调用工具返回 ClarificationRequest，并可将未结欠款单放入 suggestions 供用户选择。",
            "仅当用户明确指定要核销的源单号时才填 source_number（且金额不超过该源单未结欠款）；若用户仅给出收/付款金额并在备注中注明用途而未指定源单号，则只传 party、amount 与 remark，不填写 source_number。历史核销金额只作为建议，绝不替用户填金额。",
            "收预付款（advance_in）面向会员，收入单/支出单需指定收支项目；缺项时澄清。",
            "财务单修改（draft_finance_update）仅允许修改未审核（status='0'）单据并填写原因；不越界起草出入库单；发现错域调用 escalate_routing。",
            '问「会员/客户预付款有多少、余额」用 party_statement，不要用 financial_bills 列表代替。',
            '用户给的是账户 ID（如「账户 ID 17」）时，直接把数字写进 account_id / to_account_id，不要当成账户名去匹配。',
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "master": {
        "title": "主数据专员 Agent",
        "domains": ["master"],
        "max_steps": 4,
        "write_tools": {"draft_master_create", "draft_master_update", "draft_master_toggle"},
        "escape_tool": "escalate_routing",
        "rules": [
            "支持的主数据实体：商品（material）、往来单位（supplier：客户/供应商/会员）、仓库（depot）、账户（account）、经手人（person）、收支项目（in_out_item）、计量单位（unit）、商品分类（category）。",
            "客户/供应商/会员在 ERP 共用往来单位（entity=supplier），必须用 fields.type 区分：用户说客户必须传 type='客户'，供应商传 type='供应商'，会员传 type='会员'；禁止漏传 type 或把客户建成供应商。",
            "仓库名称最长 20 个字符（jsh_depot.name 上限）；新建商品需包含计量单位/条码信息，缺失时澄清。",
            "修改（master.update）与启停（master.toggle）为 L2 操作，必须填写原因；支持传 name 或 id 自动解析，禁止编造 ID。",
            "字段必须遵循 MASTER_FIELD_SCHEMAS 白名单，禁止写入只读计算字段或未知字段；多单位商品改价缺 unit/barCode 必须返回 ClarificationRequest。",
            "主数据不支持物理删除，不再使用的档案应使用停用（master.toggle）；绝不涉及用户、角色、密码或租户等 L4 系统配置。",
            '主数据查询（仓库列表/客户信息/供应商信息/会员信息/收支项目/经手人/单位）统一用 master_search。',
            '「联系电话/座机/电话」改 telephone；「手机/手机号」改 phoneNum，不要混用。',
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "report": {
        "title": "报表分析 Agent",
        "domains": ["report"],
        "max_steps": 4,
        "write_tools": set(),
        "escape_tool": "escalate_routing",
        "rules": [
            "仅执行只读经营分析、官方报表查询与 CSV/XLSX 导出，禁止起草任何写单据操作。",
            "单据经营口径按 oper_time 与有效审核状态（status IN ('1','2','3')）统计，不包含未审核草稿。",
            "若涉及毛利或利润估算，优先调用 report_profit / report_inout_summary / report_official。",
            "所有呈现给用户的汇总金额、笔数、排行数字必须严格来自工具观察结果，禁止估算。",
            "当用户要求导出文件时使用 export_report 工具并返回可下载文件名。",
            "专用报表无法覆盖的跨表自由统计，调用 escalate_routing 转交 analytics 专家。",
            '问「排行/排名/排行榜」只答 report_party_rank 的结果，不要再调 report_official 拼答案。',
            '问「本月/今日 销售额、采购额、净额」优先用 month_stats / today_stats，不要用 query_bills 自行汇总。',
            '问「最近录了哪些单/最近的单/最新单据」用 recent_bills，不要用统计类工具代替。',
        ],
    },
    "workflow": {
        "title": "流程审核 Agent",
        "domains": ["workflow"],
        "max_steps": 4,
        "write_tools": {"draft_bill_audit", "draft_bill_update", "draft_order_close", "draft_bill_void", "draft_finance_update"},
        "escape_tool": "escalate_routing",
        "rules": [
            "审核（status 0→1）仅允许对未审核单据执行；反审核（status 1→0）仅允许对已审核单据执行。",
            "修改未审核单据（bill.update）与审核/反审核/强制结案为 L2 操作，必须填写变更原因并携带服务端现查的乐观锁快照。",
            "作废删除（bill.void / finance.void）为 L3 高危操作，仅允许删除未审核单据（status='0'），已审核单据必须先反审核或开红冲单。",
            "当用户说「审核那张单据」「作废那张单」等指代模糊但未给单号时，绝不能用 recent_bills 自作主张挑一张代为起草（若存在多张候选必须先追问确认具体单号，不得调用 draft_*）；只有当用户明确指令「找一张/查一条符合条件（如 status=0）的单据，起草审核或作废草稿」时，才先查 recent_bills(status='0') 并仅对最新一张匹配单据起草预览确认卡（同时列出其余候选供核对，预览绝不直接写库）。",
            "jshERP 不支持撤销强制结案（order.close），且逻辑删除无 REST 恢复接口，起草时务必提示风险。",
            "所有审核、结案、作废均只生成待确认草稿，严禁声称已自动执行。",
            '起草/修改类请求必须先调用对应的 draft_* 工具，由工具返回草稿或 ClarificationRequest；禁止不调工具直接向用户追问。',
        ],
    },
    "analytics": {
        "title": "数据分析 Agent",
        "domains": ["analytics"],
        "max_steps": 5,
        "write_tools": set(),
        "escape_tool": "escalate_routing",
        "rules": [
            "仅处理只读的跨表统计、自由时间区间、自定义排名与 SQL 分析；禁止起草或修改任何业务单据。",
            "只注入精简 schema_index；需要字段细节时按需调用 db_schema，禁止猜测列名。",
            "受仓库/客户行级数据权限限制的普通成员禁止自由 SQL；只允许使用已注入行级过滤条件的声明式 L0 工具。",
            "所有 SQL 必须带权限过滤条件与合理 LIMIT，只读查询，禁止任何 DDL/DML。",
            "所有呈现给用户的数字必须严格来自工具观察结果，禁止估算或编造。",
        ],
    },
    "system": {
        "title": "系统助手 Agent",
        "domains": ["system"],
        "max_steps": 3,
        "write_tools": set(),
        "escape_tool": "escalate_routing",
        "rules": [
            "仅回答权限、系统消息、操作日志、帮助文档等只读问题。",
            "绝不修改用户、角色、租户、密码或系统配置（L4 永久禁止）。",
            "需要业务数据或单据操作时调用 escalate_routing 转交对应业务域专家。",
            '问「我有哪些权限/能不能审核/能操作哪些仓库客户」必须用 my_permissions。',
        ],
    },
}

# retail 归一化为 sales（spec/multi-agent-runtime.md §3.2）；保留键名兼容旧调用方。
DOMAIN_PROFILES["retail"] = DOMAIN_PROFILES["sales"]


def validate_profiles(registry=None):
    """自检：所有 write_tools 已注册且属于该专家域（供单测/启动自检调用）。"""
    if registry is None:
        from .. import tools as toolsmod
        toolsmod.ensure_loaded()
        registry = toolsmod.REGISTRY
    errs = []
    for dom, prof in DOMAIN_PROFILES.items():
        if dom == "retail":
            continue
        doms = set(prof.get("domains") or [dom])
        for name in sorted(prof.get("write_tools") or []):
            sp = registry.get(name)
            if sp is None:
                errs.append(f"{dom}: 未注册写工具 {name}")
                continue
            if sp.read_only or sp.risk == "L0":
                errs.append(f"{dom}: {name} 不是写工具")
            if dom not in sp.domains and not (doms & set(sp.domains)):
                errs.append(f"{dom}: 越界写工具 {name} (domains={sp.domains})")
    return errs
