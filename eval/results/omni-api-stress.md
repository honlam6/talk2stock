# Omni v6 API 并发压测报告（WP-7）

- 日期：2026-12-15 00:33:51 · 并发度：8 · 每接口请求数：80
- 模式：本地临时端口 `ThreadingHTTPServer` + Mock ERP（零真实库写入；不调用 commit）
- 模型：`hy4flash`（本压测不调用 LLM；端到端延迟由主控另行执行）

| 接口 | 成功/总数 | QPS | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---|---|---|---|---|
| `GET /api/v2/tools` | 80/80 | 1086.1 | 4.33 | 29.7 | 31.09 |
| `POST /api/v2/action/resolve` | 80/80 | 1939.4 | 4.1 | 5.0 | 7.09 |
| `GET /api/v2/tasks` | 80/80 | 2794.5 | 2.75 | 3.58 | 3.98 |
| `POST /api/v2/action/patch` | 80/80 | 1699.1 | 4.58 | 6.27 | 7.11 |
| `POST /api/v2/action/refresh` | 80/80 | 1940.5 | 4.1 | 5.12 | 5.77 |
