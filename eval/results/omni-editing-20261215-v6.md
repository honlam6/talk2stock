# Omni v6 全场景编辑与商业边界专项评测（live）
- 模型：`meta/muse-ember-1.1:free` · 日期：2026-12-15 02:06:17 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`7b2ca1d`
- 数据集：`eval/editing_edge_cases.jsonl`（60 条，49 个边界 ID，场景 [1, 2, 3, 4, 5, 6]）
- **通过率**：61/65 (93.8%) — 门槛 ≥ 97.5%
- **关键类（并发/越权/精度/澄清）**：100% 全绿
- 离线：60/60 · Live：1/5

## 分类通过率
- `bill_edit`: 3/3
- `clarification`: 4/4
- `concurrency`: 5/5
- `dag_conditional`: 1/1
- `edit_inline`: 2/2
- `existing_bill_update`: 4/4
- `finance_edit`: 4/4
- `live`: 1/5
- `master_edit`: 8/8
- `multi_draft_revision`: 5/5
- `numeric_precision`: 3/3
- `order_conversion`: 1/1
- `parser_precision`: 1/1
- `plan_editor`: 2/2
- `runtime`: 3/3
- `security`: 7/7
- `tasks_center`: 3/3
- `token_lifecycle`: 2/2
- `ui_state_machine`: 1/1
- `zero_trust_patch`: 1/1

## 未通过用例
- `live_erp_probe` (None/None): 「可口可乐 500ml」当前库存 61瓶。总仓 61。期初 336瓶、累计入库 130瓶、累计出库 405瓶。
- `ed_b11_multi_unit_clarify` (None/None): {'actions': [], 'clarifications': 0, 'answer': '共匹配到 1 条material记录。'}
- `ed_q01_missing_party` (None/None): {'actions': [], 'clarifications': 0, 'answer': '可以开采购订单，但还缺关键信息：请问向哪家供应商采购、采购多少数量（单位）？补充后我再起草。'}
- `ed_q01_missing_amount` (None/None): {'actions': [], 'clarifications': 0, 'answer': '永辉超市目前有1张未结清单据，未结金额共5.00元（日期2026-12-15）。请确认这次要收多少货款，是收这5.00元全款，还是收其他金额？'}
