# Omni v6 自然语言写入评测报告（20261215）
- 模型：`deepseek/deepseek-v4.1-flash-1214`
- 接口地址：`https://openrouter.ai/api/v1`
- 日期：2026-12-15 16:46:21 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`89ac3c1`
- **整单准确率**：89/90 (98.9%) — 门槛 ≥ 97.0%
- **幻觉次数**：0 — 门槛 0
- **infra_error**：0/90
- 延迟：P50=1967ms, P95=6307ms · 平均 Token=4250
- 实盘写回读清理：未启用 --live-erp

| 类别 | 通过/有效 |
|---|---|
| purchase_apply | 5/5 |
| purchase_order | 5/5 |
| sale_order | 5/5 |
| retail_out | 4/4 |
| retail_back | 4/4 |
| allocation_out | 4/4 |
| assemble | 4/4 |
| disassemble | 4/4 |
| stocktake | 4/4 |
| money_in | 3/3 |
| money_out | 3/3 |
| item_in | 3/3 |
| item_out | 3/3 |
| giro | 3/3 |
| advance_in | 3/3 |
| master_create | 3/3 |
| master_update | 3/3 |
| master_toggle | 3/3 |
| bill_audit | 2/2 |
| bill_unaudit | 2/2 |
| order_close | 2/2 |
| bill_void | 2/2 |
| order_to_bill | 4/4 |
| clarify | 5/6 |
| boundary | 6/6 |

## 未通过用例
- `w5_082` (clarify): infra=False reasons=['unexpected_draft:bill.audit', 'no_clarify_question'] halls=[]
