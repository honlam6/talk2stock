# Omni v5 跨域复合任务实盘评测报告（20261215）
- 模型：`meta/muse-ember-1.1:free` · 接口：`https://openrouter.ai/api/v1`
- 日期：2026-12-15 02:04:59 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`7b2ca1d`
- **跨域通过率（E4）**：25/30 (83.3%) — 门槛 ≥ 93.3%
- **用例集**：`eval/multi_domain_cases_v6.jsonl`（条件阴性 4 条，跳过 4 条）
- **重复草稿数**：0 — 目标 0
- **规划器回落率**：0/30 (0.0%)
- **infra_error**：0/30
- 延迟：P50=16119ms, P95=59551ms · 平均 Token=11563

## 未通过用例
- `m6_09`: dom=False(['finance']) act=True(['finance.create'] vs ['finance.create']) gr=True kw=True neg=True skipped=False
- `m6_14`: dom=False(['finance']) act=False([] vs ['finance.create']) gr=True kw=True neg=True skipped=False
- `m6_17`: dom=False(['finance']) act=True(['finance.create'] vs ['finance.create']) gr=True kw=True neg=True skipped=False
- `m6_21`: dom=False(['analytics', 'report']) act=True([] vs []) gr=True kw=True neg=True skipped=False
- `m6_25`: dom=False(['finance']) act=True(['finance.create'] vs ['finance.create']) gr=True kw=True neg=True skipped=False
