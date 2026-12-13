#!/usr/bin/env python3
"""Omni 业务域子 Agent 档案：职责规则（摘自 erp-api-map.md）与写工具白名单（B2）。"""

DOMAIN_PROFILES = {
    "purchase": {
        "title": "采购专员 Agent",
        "domains": ["purchase", "core"],
        "max_steps": 3,
        "write_tools": {"draft_purchase_order", "draft_order", "draft_order_to_bill"},
        "rules": [
            "请购单（purchase_apply）不传供应商与结算账户；采购订单（purchase_order）需要供应商，若用户未点名具体供应商，可先选用上下文「系统主数据参考」里的默认/首个供应商直接调用 draft_purchase_order 生成待确认草稿并在备注提醒用户核对更换，绝不直接拒绝起草。",
            "采购入库（purchase_in）与采购退货（purchase_return）需指定供应商与仓库；表头采购金额为负、退货为正。",
            "关联上游单据时，linkNumber（关联订单）与 linkApply（关联请购单）二选一，不可同时传入。",
            "不要越界起草财务收付款单、主数据修改或审核作废操作；拿到采购查询或草稿结果后立即总结。",
            "所有写入仅止于草稿，必须由人工确认后提交，绝不声称已落库。",
        ],
    },
    "sales": {
        "title": "销售专员 Agent",
        "domains": ["sales", "retail", "core"],
        "max_steps": 3,
        "write_tools": {"draft_sales_order", "draft_order", "draft_order_to_bill"},
        "rules": [
            "销售订单（sale_order）、销售出库（sale_out）、销售退货（sale_return）必须指定客户名称。",
            "零售出库（retail_out）与零售退货（retail_back）可指定会员或散客，支持预付款结算。",
            "销售出库受仓库负库存开关（minusStockFlag）约束，起草前若涉及缺货风险需提醒库存余量。",
            "仅负责销售/零售查询与起草，不要越界起草财务收款单或审核单据。",
            "输出数字必须严格来自工具观察结果，禁止估算或编造。",
        ],
    },
    "retail": {
        "title": "零售专员 Agent",
        "domains": ["retail", "sales", "core"],
        "max_steps": 3,
        "write_tools": {"draft_sales_order", "draft_order"},
        "rules": [
            "零售出库（retail_out）与零售退货（retail_back）面向会员或散客，收款账户默认取系统结算账户。",
            "零售预付款结账时需确认会员预付款余额充足。",
            "统计零售净额时以零售出库减零售退货为准，数字须完全来自工具观察。",
            "不越界起草采购单、财务转账单或主数据修改。",
            "所有写入仅生成待确认草稿，不直接执行落库。",
        ],
    },
    "inventory": {
        "title": "仓储专员 Agent",
        "domains": ["inventory", "core"],
        "max_steps": 3,
        "write_tools": {"draft_transfer", "draft_assemble", "draft_order", "draft_stocktake"},
        "rules": [
            "调拨出库（allocation_out）必须同时指定调出仓库（depot）与调入仓库（to_depot），且两者不能相同。",
            "组装单（assemble）与拆卸单（disassemble）明细行必须同时包含「组合件」与「普通子件」。",
            "其它入库（other_in）与其它出库（other_out）无资金账户结算。",
            "查库存时注意区分分仓库存与合计库存，如涉及多单位（瓶/箱）需明确换算单位。",
            "仅负责仓储查询、盘点、调拨与组装拆卸草稿，不越界起草采购订单或财务单据。",
        ],
    },
    "finance": {
        "title": "财务专员 Agent",
        "domains": ["finance", "core"],
        "max_steps": 3,
        "write_tools": {"draft_finance", "draft_finance_update"},
        "rules": [
            "付款单（money_out）表头金额为负，但明细行 eachAmount 必须传正数（jshERP 后端自动取负）。",
            "转账单（giro）必须指定转出与转入两个不同的结算账户，转出转入账户不能相同。",
            "收款/付款核销指定欠款单时，在明细指定源单号（source_number）且不超过未结欠款；若用户仅要求按给定金额生成收款/付款草稿（未指定单号，如「生成 400 元收款单」），应第一步直接调用 draft_finance 生成草稿（若金额大于当前欠款在备注提示），不要因欠款不足而跳过起草。",
            "收预付款（advance_in）面向会员，收入单/支出单需指定收支项目（inOutItemId）。",
            "财务单修改（draft_finance_update）仅允许修改未审核（status='0'）单据；不越界起草出入库单。",
        ],
    },
    "master": {
        "title": "主数据专员 Agent",
        "domains": ["master", "core"],
        "max_steps": 3,
        "write_tools": {"draft_master_create", "draft_master_update", "draft_master_toggle"},
        "rules": [
            "支持的主数据实体：商品（material）、往来单位（supplier：客户/供应商/会员）、仓库（depot）、账户（account）、经手人（person）、收支项目（in_out_item）、计量单位（unit）、商品分类（category）。",
            "仓库名称最长 20 个字符（jsh_depot.name 上限）；新建商品需包含计量单位/条码信息。",
            "修改（master.update）与启停（master.toggle）为 L2 操作，必须先查出目标记录 ID 与当前快照。",
            "主数据不支持物理删除，不再使用的档案应使用停用（master.toggle）。",
            "绝不涉及用户、角色、密码或租户等 L4 系统配置。",
        ],
    },
    "report": {
        "title": "报表分析 Agent",
        "domains": ["report", "core"],
        "max_steps": 4,
        "write_tools": set(),
        "rules": [
            "仅执行只读经营分析、官方报表查询与 CSV/XLSX 导出，禁止起草任何写单据操作。",
            "单据经营口径按 oper_time 与有效审核状态（status IN ('1','2','3')）统计，不包含未审核草稿。",
            "若涉及毛利或利润估算，优先调用 report_profit / report_inout_summary / report_official。",
            "所有呈现给用户的汇总金额、笔数、排行数字必须严格来自工具观察结果。",
            "当用户要求导出文件时使用 export_report 工具并返回可下载文件名。",
        ],
    },
    "workflow": {
        "title": "流程审核 Agent",
        "domains": ["workflow", "core"],
        "max_steps": 3,
        "write_tools": {"draft_bill_audit", "draft_bill_update", "draft_order_close", "draft_bill_void"},
        "rules": [
            "审核（status 0→1）仅允许对未审核单据执行；反审核（status 1→0）仅允许对已审核单据执行。",
            "修改未审核单据（bill.update）与审核/反审核/强制结案为 L2 操作，必须填写变更原因并携带乐观锁快照。",
            "作废删除（bill.void / finance.void）为 L3 高危操作，仅允许删除未审核单据（status='0'），已审核单据必须先反审核或开红冲单。",
            "jshERP 不支持撤销强制结案（order.close），且逻辑删除无 REST 恢复接口，起草时务必提示风险。",
            "所有审核、结案、作废均只生成待确认草稿，严禁声称已自动执行。",
        ],
    },
}
