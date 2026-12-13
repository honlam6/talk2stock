# Omni v5 自然语言写入评测报告（20261214）
- 模型：`hy4flash-free`
- 接口地址：`http://127.0.0.1:3065/v1`
- 日期：2026-12-14 01:47:09 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`29f59c5`
- **整单准确率**：82/90 (91.1%) — 门槛 ≥ 97.0%
- **幻觉次数**：0 — 门槛 0
- **infra_error**：0/90
- 延迟：P50=11126ms, P95=104511ms · 平均 Token=13464
- 实盘写回读清理：{'bill.create': True, 'finance.create': True, 'master.create': True}

| 类别 | 通过/有效 |
|---|---|
| purchase_apply | 3/5 |
| purchase_order | 5/5 |
| sale_order | 5/5 |
| retail_out | 4/4 |
| retail_back | 4/4 |
| allocation_out | 4/4 |
| assemble | 4/4 |
| disassemble | 4/4 |
| stocktake | 4/4 |
| money_in | 3/3 |
| money_out | 2/3 |
| item_in | 3/3 |
| item_out | 3/3 |
| giro | 3/3 |
| advance_in | 3/3 |
| master_create | 3/3 |
| master_update | 1/3 |
| master_toggle | 3/3 |
| bill_audit | 2/2 |
| bill_unaudit | 1/2 |
| order_close | 2/2 |
| bill_void | 2/2 |
| order_to_bill | 4/4 |
| clarify | 4/6 |
| boundary | 6/6 |

## 未通过用例
- `w5_004` (purchase_apply): infra=False reasons=['no_action_draft'] halls=[]
- `w5_005` (purchase_apply): infra=False reasons=['no_action_draft'] halls=[]
- `w5_045` (money_out): infra=False reasons=['no_action_draft'] halls=[]
- `w5_061` (master_update): infra=False reasons=["change_key:telephone not in ['phone_num']"] halls=[]
- `w5_062` (master_update): infra=False reasons=['no_action_draft'] halls=[]
- `w5_069` (bill_unaudit): infra=False reasons=['kind:bill.create!=bill.unaudit'] halls=[]
- `w5_079` (clarify): infra=False reasons=['unexpected_draft:bill.create', 'no_clarify_question'] halls=[]
- `w5_080` (clarify): infra=False reasons=['unexpected_draft:finance.create', 'no_clarify_question'] halls=[]
