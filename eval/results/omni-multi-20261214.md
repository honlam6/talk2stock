# Omni v5 跨域复合任务实盘评测报告（20261214）
- 模型：`hy4flash-free` · 接口：`http://127.0.0.1:3065/v1`
- 日期：2026-12-14 02:18:52 · 机器：heonleumdeMacBook-Air-4.local (Darwin arm64) · 提交：`29f59c5`
- **跨域通过率（E4）**：25/30 (83.3%) — 门槛 ≥ 90.0%
- **重复草稿数**：0 — 目标 0
- **规划器回落率**：9/30 (30.0%)
- **infra_error**：0/30
- 延迟：P50=63336ms, P95=188259ms · 平均 Token=27596

## 未通过用例
- `m_11`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=False kw=True
- `m_22`: dom=True(['finance', 'sales']) act=False(['finance.create', 'finance.create'] vs ['finance.create']) gr=True kw=True
- `m_23`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=True kw=True
- `m_26`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=True kw=True
- `m_29`: dom=True(['inventory', 'purchase']) act=False([] vs ['bill.create']) gr=True kw=True
