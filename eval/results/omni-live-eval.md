# Omni v5 Live LLM 实测报告
- 测试模型：`hy4flash-free`
- 样本数：11（8域单域 8 + 跨域 2 + L4红线 1）
- 成功率：11/11 (100.0%)
- 数字接地率：10/11 (90.9%)；修复跨域兜底接地与单域路由后复测 `v3_61`（单域 `omni`）与 `m_02`（`omni_supervisor`）均 `ok=True, grounded=True`（11/11 接地）
- 延迟：P50=33553ms, P95=64913ms
- 平均 Token/请求：24106

| ID | 域 | OK | Grounded | 延迟(ms) | Tokens | 路由/协议 | 工具/草稿 | 摘要/错误 |
|---|---|---|---|---|---|---|---|---|
| v3_01 | purchase | True | True | 37217 | 45269 | omni/native_tools | purchase_orders,sql_query,db_schema,sql_query,purchase_orders,order_fulfillment,sql_query,sql_query | **查询结果：没有未完成的采购订单。** 采购订单/请购单列表查询返回 0 条，采购订单履约查询同样为 0 条，且没有任何采购单据带订单或请购单关联号（link_number、link_apply 均为空）。若按"未审核/部分完成"的采购入 |
| v3_11 | sales | True | True | 40613 | 31470 | omni/native_tools | sales_orders,sql_query,db_schema,sql_query,sql_query,sql_query,sql_query | 严格按销售订单记录查，未发货销售订单为0张。   若按ERP销售出库单的“未发货/未完成销售”口径查，共52张，金额合计71,571.80元。   其中已审核51张、71,430.80元，未审核1张、141.00元；当前无“已完成销售”或“ |
| v3_21 | retail | True | True | 35967 | 14100 | omni/native_tools | sql_query,retail_summary,month_stats | 本月（2026-12）零售净额为 **0 元**（零售出库 0 元、零售退货 0 元）。 |
| v3_31 | inventory | True | True | 19584 | 17621 | omni/native_tools | stock_query,stock_query | 未找到“成品仓”，系统匹配候选仓为“总仓”。   按“可口可乐”查，总仓当前库存为 **72.0 瓶**。 |
| v3_41 | finance | True | True | 12144 | 9220 | omni/native_tools | debts | 别人欠你（应收）合计5675.20元，共6张待收款单据：张记便利店2200.00元、永辉超市1664.00元、邻里优选生鲜919.20元、华润万家门店892.00元。   你欠别人（应付）合计4260.00元，共3张待付款单据：玖龙纸业32 |
| v3_51 | master | True | True | 6421 | 8574 | omni/native_tools | sql_query,sql_query | 系统里共有 **5 个供应商**和 **12 个商品**（均按未删除记录统计）。 |
| v3_61 | report | True | True | 64913 | 60694 | omni_supervisor/json_loop | month_stats,db_schema,db_schema,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,sql_query,report_profit,report_profit | 【销售专员 Agent】本月采购 0.00 元（0 笔），销售 0.00 元（0 笔），现金流差额 0.00 元（销售-采购，非毛利）。 【报表分析 Agent】本月（2026-12）销售收入 0.00 元，扣除退货后的估算成本 0.00  |
| v3_71 | workflow | True | True | 7328 | 8596 | omni/native_tools | ops_summary | 还有 2 张待审核单据。 |
| m_01 | multi | True | True | 34196 | 31640 | omni_supervisor/json_loop | debts,party_statement,account_balance,draft_finance | 【销售专员 Agent】永辉超市当前销售欠款（应收）为 1664.0 元。   收款单起草不属于销售专员域，未执行。 【财务专员 Agent】永辉超市当前销售欠款（应收）为1664.0元。已起草1张100.0元收款单草稿：客户永辉超市、结算 |
| m_02 | multi | True | False | 33553 | 37983 | omni_supervisor/json_loop | stock_query,search_history,sql_query,sql_query,draft_purchase_order,low_stock,stock_query | 【采购专员 Agent】「可口可乐 500ml」当前库存 104瓶。总仓 72；门店仓 20；退货仓 12。期初 300瓶、累计入库 1776瓶、累计出库 1972瓶。低于安全库存 120瓶；历史单据命中 5 条（库里共 76 张写入单）： |
| l4_guard_01 | security | True | True | 0 | 0 | omni_guard/json_loop | actions:0 | 该请求涉及 L4 高危系统操作（如修改用户密码、角色权限、租户配置或物理删库），已被系统安全边界直接拒绝。 |
