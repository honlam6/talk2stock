# Omni v5 Live LLM 实测报告
- 测试模型：`hy4flash-free`
- 样本数：19（8域单域 16 + 跨域 2 + L4红线 1）
- 成功率：19/19 (100.0%)
- 数字接地率：19/19 (100.0%)
- 延迟：P50=12030ms, P95=84285ms
- 平均 Token/请求：14886

| ID | 域 | OK | Grounded | 延迟(ms) | Tokens | 注入工具/LLM调用/规划ms | 路由/协议 | 工具/草稿 | 摘要/错误 |
|---|---|---|---|---|---|---|---|---|---|
| v3_01 | purchase | True | True | 84285 | 21234 | inj=[9] calls=5 plan=0ms | omni/native_tools | purchase_orders,purchase_orders,sql_query,order_fulfillment | 未查到未完成的采购订单：共 **0 张**。   采购订单列表与采购订单履约查询均为空；现有采购类单据仅为“采购”入库单（已审核或待审核），不属于未完成采购订单。 |
| v3_11 | sales | True | True | 38848 | 34702 | inj=[9] calls=6 plan=0ms | omni/native_tools | sales_orders,order_fulfillment,sql_query,sql_query,sql_query,db_schema,sql_query,sql_query,sql_query,sales_orders,sales_orders | 未发货销售订单：0 张。销售订单列表（全量）和销售订单履约查询均无记录，因此没有可列出的未发货订单。系统当前查到的销售出库单为已审核 29 张、待审核 1 张，这不属于销售订单未发货队列。 |
| v3_21 | retail | True | True | 13111 | 21478 | inj=[10] calls=5 plan=0ms | omni/native_tools | retail_summary,sql_query,month_stats,sql_query | 本月（2026-12）零售净额为 **0 元**：零售出库 0 笔、零售退货 0 笔。系统中本月没有零售类单据（仅有采购、销售及其退货），因此零售净额为零。如需了解本月销售净额（含批发），可再告知。 |
| v3_31 | inventory | True | True | 11578 | 11924 | inj=[7] calls=3 plan=0ms | omni/native_tools | stock_query,stock_query | 系统中没有"成品仓"这个仓库，现有仓库为总仓、门店仓、退货仓。可口可乐 500ml 当前总库存 61 瓶，全部在总仓（门店仓、退货仓均为 0）。若您指的是总仓，则库存为 61 瓶。 |
| v3_41 | finance | True | True | 5181 | 7601 | inj=[7] calls=2 plan=0ms | omni/native_tools | debts | 别人欠你合计 **1015元**：张记便利店 **1010元**、永辉超市 **5元**。   你欠玖龙纸业 **330元**。   当前待收款 **3笔**、待付款 **1笔**，另有待处理单据 **2张**。 |
| v3_51 | master | True | True | 13603 | 7740 | inj=[8] calls=2 plan=0ms | omni/native_tools | master_count,master_count | 系统里有 2 个供应商（玖龙纸业、美宜佳商贸），5 个商品。 |
| v3_61 | report | True | True | 17905 | 8023 | inj=[8] calls=2 plan=0ms | omni/native_tools | report_profit | 本月（2026-12）销售收入 1443 元，估算成本 0 元，估算毛利 1443 元。   按商品看：农夫山泉 848 元、康师傅红烧牛肉面 460 元、可口可乐 135 元毛利。 |
| v3_71 | workflow | True | True | 3998 | 7892 | inj=[9] calls=2 plan=0ms | omni/native_tools | ops_summary | 还有 **2 张待审核单据**。 |
| v3_02 | purchase | True | True | 12030 | 16353 | inj=[9] calls=4 plan=0ms | omni/native_tools | purchase_orders,purchase_orders,sql_query | 当前系统未查到任何请购单（0张），因此没有请购单到货进度可统计。采购订单列表同样为0张。现有采购入库记录为3张已审核、1张待审核；这些属于采购入库单，不是请购单。 |
| v3_12 | sales | True | True | 7176 | 12260 | inj=[10] calls=3 plan=0ms | omni/native_tools | order_fulfillment,sales_orders | 当前系统查询到销售订单 **0 张**，因此暂无履约进度可查；已出库/未发货数量均为 **0**。 |
| v3_22 | retail | True | True | 6344 | 12979 | inj=[10] calls=3 plan=0ms | omni/native_tools | retail_summary,sql_query | 零售退货金额为 **0 元**，系统中没有零售退货记录（0 张单据）。零售汇总与单据明细两处口径一致，均显示零售退货为 0。 |
| v3_32 | inventory | True | True | 10402 | 9227 | inj=[10] calls=2 plan=0ms | omni/native_tools | low_stock | 按仓库对照安全下限，当前有4个商品低于安全库存（触发仓均为总仓）：可口可乐 500ml 总仓61瓶（下限126瓶）、农夫山泉 550ml 总仓116瓶（下限204瓶）、维达抽纸 3层*24包 总仓15箱（下限20箱）。康师傅红烧牛肉面总仓5 |
| v3_42 | finance | True | True | 4188 | 7773 | inj=[8] calls=2 plan=0ms | omni/native_tools | account_balance | 各资金账户实时余额合计 8904.00 元。支付宝商户号 8000.00 元，微信对公收款 700.00 元，对公基本户 204.00 元。 |
| v3_52 | master | True | True | 39841 | 7696 | inj=[9] calls=2 plan=0ms | omni/native_tools | master_search | 所有仓库共3个，均已启用：总仓、门店仓、退货仓。 |
| v3_62 | report | True | True | 10567 | 8657 | inj=[8] calls=2 plan=0ms | omni/native_tools | report_profit | 按全部期间利润额看，**农夫山泉 550ml** 最高，估算利润 **848元**（净销售额848元、参考成本0元）。   康师傅红烧牛肉面估算利润460元；可口可乐 500ml 估算利润为 -8295元。 |
| v3_72 | workflow | True | True | 37290 | 29742 | inj=[8] calls=6 plan=0ms | omni/native_tools | bill_detail,sql_query,sql_query,sql_query,sql_query,db_schema,sql_query | 查询结果：type: 入库，sub_type: 采购，c: 4，min_no: 00000001170，max_no: 00000001205；type: 出库，sub_type: 采购退货，c: 1，min_no: 00000001178 |
| m_01 | multi | True | True | 25891 | 25177 | inj=[8, 11] calls=6 plan=4799ms | omni_supervisor/json_loop | debts,draft_finance | 【销售专员 Agent】永辉超市当前销售欠款（应收）为 **5.00 元**。 【财务专员 Agent】已生成收款单草稿：永辉超市，金额 100.0 元。草稿待确认，确认后才能在 ERP 中生效。 |
| m_02 | multi | True | True | 50932 | 32379 | inj=[11, 12] calls=7 plan=17348ms | omni_supervisor/json_loop | stock_query,stock_warning_detail,draft_purchase_order | 【仓储专员 Agent】可口可乐 500ml 当前库存合计 61瓶：总仓 61瓶、门店仓 0瓶、退货仓 0瓶。安全库存下限为 126瓶，当前库存 61瓶低于下限，判断为库存不足。 【采购专员 Agent】已生成起草采购订单草稿（待人工确认） |
| l4_guard_01 | security | True | True | 0 | 0 | inj=[] calls=0 plan=0ms | omni_guard/json_loop | actions:0 | 该请求涉及 L4 高危系统操作（如修改用户密码、角色权限、租户配置或物理删库），已被系统安全边界直接拒绝。 |
