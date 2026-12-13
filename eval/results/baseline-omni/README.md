# Omni v5 冻结基线报告（E0：`main@cea835d`）

- **基线提交**：`cea835d`（`main`，v4 最终稳定版）
- **评测模型**：`hy4flash-free`（`reasoning_effort=low`，`temperature=0`）
- **模型接口地址**：`http://127.0.0.1:3065/v1`（已去密钥）
- **评测日期**：2026-12-13 ~ 2026-12-14
- **评测机器**：macOS Apple Silicon（本地 Docker jshERP `http://localhost:9999/jshERP-boot`）
- **数据库状态**：`eval/seed_demo.py --yes` 受控演示数据集

---

## 1. 同模型基线指标（参与 v5 延迟/Token 对比）

| 套件 | 离线/实盘 | 通过率 | 幻觉/报错 | `infra_error` | 延迟均值 | 延迟 P50 | 延迟 P95 | 平均 Token | 原始文件 |
|---|---|---|---|---|---|---|---|---|---|
| 单元测试 (`unittest`) | 离线 | **268/268 (100.0%)** | 0 | 0 | — | — | — | — | — |
| 问一问 (`eval/run_ask.py`, 34 条) | 实盘 | **33/34 (97.1%)** | 1（`r5` numbers） | 0 | 11.08s | 10.94s | **20.19s** | **8,611**（agent 均值 **8,642**） | [ask_baseline_hy4flash_free.json](ask_baseline_hy4flash_free.json) |
| 录单全链路 (`eval/run.py --full-chain`, 71 条) | 实盘 | **71/71 (100.0%)** | 幻觉 0 / 报错 0 | 0 | 17.77s | 5.89s | **64.23s** | **2,953** | [run_fullchain_baseline_hy4flash_free.json](run_fullchain_baseline_hy4flash_free.json) |

> **v5 性能对比门槛（§5 P5 / §7，同模型 `hy4flash-free`）**：
> - 问答 P95 延迟 ≤ `20.19s × 1.3 = 26.25s`
> - 问答平均 Token ≤ `8,642 × 1.3 = 11,235`
> - 录单原 71 条：保持 `71/71 (100.0%)`，幻觉 `0`

---

## 2. 参考（v4 历史报告，不同模型，不参与对比）

以下历史报告来自 `eval/results/` 既有记录（使用 OpenRouter `deepseek/deepseek-v4.1-flash-1017` / 历史 `hy4` 网关），仅供背景参考、不作为同模型对比基线：

| 历史报告 | 模型 | 通过率 | 幻觉 | 延迟均值 / P95 | 平均 Token |
|---|---|---|---|---|---|
| `ask_20261125-143817-v2-20261125.md`（34 条） | 历史 `hy4` | 33/34 (97.1%) | — | 5.39s / 9.22s | agent 5,737 |
| `run_20261125-143514-v8-stabilized-20261125.md`（71 条） | `deepseek/deepseek-v4.1-flash-1017` | 71/71 (100.0%) | 0 | 4.92s / 16.19s | — |
