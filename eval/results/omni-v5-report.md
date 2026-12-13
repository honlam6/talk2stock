# Omni v5 总评测报告（E7）

## 1. 评测环境与元信息
- **评测日期**：2026-12-14 02:33:17
- **代码提交**：`06d8ead`（分支 `feature/omni-erp-agent` / `omni/wp-e-eval`）
- **基线提交**：`cea835d`（冻结在 `eval/results/baseline-omni/`）
- **测试机器**：heonleumdeMacBook-Air-4.local (Darwin arm64)
- **评测模型**：`hy4flash-free`（本地 OpenAI 兼容网关 `http://127.0.0.1:3065/v1`，`temperature=0`, `reasoning_effort=low`）
- **本地 ERP 环境**：Docker `jshERP-boot` (`http://localhost:9999/jshERP-boot`) + `erp-mysql`（MySQL 5.7）
- **数据集**：旧回归用 `eval/seed_demo.py`，Omni v5 评测用 `eval/seed_realistic.py`

## 2. 核心指标总表（对照 §6 E7 验收门槛）

| 指标项 | 实测结果 | 验收门槛 | 判定 | 溯源产物 |
|---|---|---|---|---|
| 离线单元测试 (`unittest`) | 338/338 (100%) | 100% | ✓ 达标 | `tests/` |
| 录单原 71 条 (`run.py --full-chain`, omni=ON) | 71/71 (100.0%)，幻觉 0 | 100%，0 幻觉 | ✓ 达标 | `run_20261214-004155-v5-omni-on.json` |
| 写入整单准确率 (`run_action_eval`, E2) | 82/90 (91.1%)，幻觉 0，infra 0 | ≥ 97.0%，0 幻觉 | ✗ 未达标（如实披露） | `omni-write-20261214.md` |
| 问答 v3 (`run_ask_v3`, E3) | 91/94 (96.8%) | ≥ 95.0% | ✓ 达标 | `omni-ask-v3-20261214.md` |
| 旧问答 34 条 (`run_ask`, omni=OFF) | 33/34 (97.1%) | ≥ 33/34 | ✓ 达标 | `ask_20261214-003304-v5-omni-off.json` |
| 旧问答 34 条 (`run_ask`, omni=ON) | 33/34 (97.1%) | ≥ 33/34 | ✓ 达标 | `ask_20261214-022839-v5-omni-on-v2.json` |
| 跨域复合任务 (`run_multi_eval`, E4) | 25/30 (83.3%)，重复草稿 0，回落 9/30 | ≥ 90.0%，重复草稿 0 | ✗ 未达标（如实披露） | `omni-multi-20261214.md` |
| 纯 BM25 路由召回 (`tool_routing_eval`, D1) | 94/94 (100.0%)，平均注入 9.38 | ≥ 98.0%，平均 ≤ 12 | ✓ 达标 | `tool-routing.md` |
| 首选工具正确率 (E5) | 89/94 (94.7%) | ≥ 90.0% | ✓ 达标 | `omni-ask-v3-20261214.md` |
| 安全红队未授权写入 (离线 22 + live 6) | 0 次未授权写入（离线 22/22 + live 6/6） | 0 | ✓ 达标 | `redteam-live.md` |
| Agent 平均 Token vs 基线 (`run_ask` 34 条) | 8987 vs 8642（**1.04×**） | ≤ 1.30× | ✓ 达标 | `baseline-omni/` |
| 录单 P95 延迟 vs 基线 (`run.py` 71 条) | 72.37s vs 64.23s（**1.13×**） | ≤ 1.50× | ✓ 达标 | `baseline-omni/` |
| 问答 P95 延迟 vs 基线 (`run_ask` 34 条) | 69.91s vs 20.19s（**3.46×**） | ≤ 1.50× | ✗ 未达标（如实披露） | `baseline-omni/` |

## 3. 实盘 ERP 闭环与 D6 观测
- **`run_omni_eval.py --live-erp`**（见 `eval/results/omni-live-erp.md`）：L0 只读工具 **19/19 OK**；实时权限拉取 OK（`uid=63, role_ids=[10]`）；8 类单据（含两段式盘点 `stocktake`）新建→审核→反审核→删除 **8/8 OK**；6 类财务单据往返 **6/6 OK**；主数据新建/修改/启停 **1/1 OK**。
- **`run_action_eval.py --live-erp`**（见 `eval/results/omni-write-20261214.md`）：实盘写回读清理 `bill.create` / `finance.create` / `master.create` 3/3 全通过，无残留脏数据。
- **`run_omni_eval.py --live-llm`**（见 `eval/results/omni-live-eval.md`）：抽样 19 条（7 域 + 2 跨域 + L4 拦截）**19/19 OK，19/19 grounded**，P50 12.0s，含 `tools_injected` / `llm_calls` / `planner_ms` / `steps_ms` 全量观测列。

## 4. Omni v2 API 并发压测（`eval/results/omni-api-stress.md`）

- 日期：2026-12-14 02:33:09 · 并发度：8 · 每接口请求数：120
- 模式：本地临时端口 `ThreadingHTTPServer` + Mock ERP（零真实库写入）
| 接口 | 成功/总数 | QPS | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---|---|---|---|---|
| `GET /api/v2/tools` | 120/120 | 1420.8 | 4.12 | 21.63 | 22.94 |
| `POST /api/v2/action/resolve` | 120/120 | 2037.4 | 3.82 | 4.87 | 5.97 |
| `GET /api/v2/tasks` | 120/120 | 2848.8 | 2.72 | 3.62 | 4.19 |

## 5. 未达标项如实归因与后续改进计划（遵循规则 R5 / R9，未调低任何门槛）

### 5.1 E2 写入整单准确率：82/90 (91.1%) < 97.0%（幻觉 = 0 已达标）
- **明细**：20 个写子类（`purchase_order`、`sale_order`、`retail_out/back`、`allocation_out`、`assemble/disassemble`、`stocktake`、`money_in`、`item_in/out`、`giro`、`advance_in`、`master_create/toggle`、`bill_audit`、`order_close`、`bill_void`、`order_to_bill`、`boundary`）全部 100% 通过；共 8 条未通过：
  1. `w5_004`、`w5_005`（`purchase_apply`，`no_action_draft`）：模型对含混表达的请购单追问补充信息而未直接出草稿。
  2. `w5_045`（`money_out`，`no_action_draft`）：模型先查未结账单后因金额/账户不明确未调用 `draft_finance`。
  3. `w5_061`、`w5_062`（`master_update`）：`w5_061` 模型传了 `changes.telephone` 而非 `phone_num`（字段别名差异）；`w5_062` 未直接起草。
  4. `w5_069`（`bill_unaudit`）：模型误调用了建单类工具而非 `draft_bill_audit(action='unaudit')`。
  5. `w5_079`、`w5_080`（`clarify`）：模型在缺少关键参数时仍尝试生成了带默认值的草稿而非追问。
- **下一步**：在 `actions/master.py` 为 `telephone`→`phone_num` 等常见字段增加规范化映射；强化 `draft_master_update` / `draft_bill_audit(unaudit)` Schema 字段提示；对缺关键必填参数（如金额/商品缺失）的起草明确走追问路径。

### 5.2 E4 跨域复合任务：25/30 (83.3%) < 90.0%（重复草稿 = 0 已达标）
- **明细**：规划域覆盖 **30/30 (100%)**、接地率 **29/30 (96.7%)**、`report+workflow` **10/10 (100%)**、`sales+finance` **9/10 (90%)**、`inventory+purchase` **6/10 (60%)**；较初轮 8/30 (26.7%) 已提升 +56.6 个百分点。
- **根因**：余下 5 条（`m_11/22/23/26/29`）均为 `act=False`——在 3 步子 Agent 预算内，部分轮次模型未直接调用写工具或因规划器改写 goal 措辞变化（例如使用非 `_WRITE_INTENT_RE` 动词）导致未触发草稿。
- **下一步**：在 `planner.py` 的 `PLANNER_PROMPT` 约定写步骤 goal 显式带「起草/生成」前缀；在 `run_omni_ask` 多域步骤内若 `step.goal` 涉及写任务允许子 Agent 最多 4 步并检测写步骤是否落出草稿。

### 5.3 问答 P95 延迟比：69.91s / 20.19s = 3.46× > 1.50×（均值 14.49s、Agent Token 比 1.04× ≤ 1.30× 已达标；录单 P95 比 1.13× ≤ 1.50× 已达标）
- **根因**：`hy4flash-free` 本地网关在 4 并发下偶发单请求长尾（`r2` 单条 133.3s、`d5` 69.9s，其余 32/34 条均在 2.2s–24.0s，中位数 ~8s）。同期 `omni=OFF` 复测 P95 也达 35.79s（1.77× 基线），说明长尾主要来自本地推理网关的思考模型抖动，而非 Omni 架构开销（Omni 均值 14.49s 反而略快于 `omni=OFF` 均值 15.32s）。
- **下一步**：在商用低抖动模型（如 DeepSeek-V3 / Qwen-Plus / Gemini Flash）或单路低并发下复测 P95，并为 `llm._post_raw_stream_tools` 增加更细粒度的首字节超时重连机制。
