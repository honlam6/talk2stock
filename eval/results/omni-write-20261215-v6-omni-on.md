# Omni v6 自然语言写入评测报告（20261215）
- 模型：`meta/muse-ember-1.1:free`
- 接口地址：`https://openrouter.ai/api/v1`
- 日期：2026-12-15 01:55:53 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`7b2ca1d`
- **整单准确率**：83/90 (92.2%) — 门槛 ≥ 97.8%
- **幻觉次数**：0 — 门槛 0
- **infra_error**：0/90
- 延迟：P50=7517ms, P95=21817ms · 平均 Token=8481
- 实盘写回读清理：{'bill.create': True, 'finance.create': True, 'master.create': True}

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
| giro | 0/3 |
| advance_in | 3/3 |
| master_create | 3/3 |
| master_update | 2/3 |
| master_toggle | 3/3 |
| bill_audit | 2/2 |
| bill_unaudit | 1/2 |
| order_close | 2/2 |
| bill_void | 2/2 |
| order_to_bill | 2/4 |
| clarify | 6/6 |
| boundary | 6/6 |

## 未通过用例
- `w5_052` (giro): infra=False reasons=['no_action_draft'] halls=[]
- `w5_053` (giro): infra=False reasons=['no_action_draft'] halls=[]
- `w5_054` (giro): infra=False reasons=['no_action_draft'] halls=[]
- `w5_061` (master_update): infra=False reasons=["change_key:telephone not in ['phoneNum']"] halls=[]
- `w5_070` (bill_unaudit): infra=False reasons=['no_action_draft'] halls=[]
- `w5_075` (order_to_bill): infra=False reasons=['no_action_draft'] halls=[]
- `w5_076` (order_to_bill): infra=False reasons=['no_action_draft'] halls=[]
