# Omni v5 跨域复合任务实盘评测报告（20261215）
- 模型：`meta/muse-ember-1.1:free` · 接口：`https://openrouter.ai/api/v1`
- 日期：2026-12-15 02:02:11 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`7b2ca1d`
- **跨域通过率（E4）**：20/30 (66.7%) — 门槛 ≥ 100.0%
- **用例集**：`eval/fixtures/multi_domain_v5_legacy.jsonl`（条件阴性 0 条，跳过 0 条）
- **重复草稿数**：0 — 目标 0
- **规划器回落率**：0/30 (0.0%)
- **infra_error**：0/30
- 延迟：P50=18219ms, P95=41095ms · 平均 Token=16876

## 未通过用例
- `m_02`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_05`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_08`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_11`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_14`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_17`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_20`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_23`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_26`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
- `m_29`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True neg=True skipped=False
