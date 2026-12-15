# Omni v6 API 并发压测报告（WP-7）

- 日期：2026-12-15 16:55:17 · 并发度：8 · 每接口请求数：80
- 模式：本地临时端口 `ThreadingHTTPServer` + Mock ERP（零真实库写入；不调用 commit）
- 模型：`hy4flash`（本压测不调用 LLM；端到端延迟由主控另行执行）

| 接口 | 成功/总数 | QPS | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---|---|---|---|---|
| `GET /api/v2/tools` | 80/80 | 1060.9 | 4.44 | 34.01 | 35.02 |
| `POST /api/v2/action/resolve` | 80/80 | 1832.5 | 4.24 | 5.38 | 5.93 |
| `GET /api/v2/tasks` | 80/80 | 2654.7 | 2.87 | 4.13 | 4.92 |
| `POST /api/v2/action/patch` | 80/80 | 1576.0 | 4.81 | 6.7 | 7.75 |
| `POST /api/v2/action/refresh` | 80/80 | 1813.5 | 4.29 | 5.89 | 7.15 |
