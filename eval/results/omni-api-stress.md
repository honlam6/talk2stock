# Omni v6 API 并发压测报告（WP-7）

> **结果模板，不含实跑性能数字。** 主控执行 `python3 eval/stress_scale.py --omni-api` 后，脚本会用真实测量结果覆盖本文件；在未执行前不得手填 QPS、P50/P95/P99 或成功率。

- 状态：待主控执行
- 并发度：8（`--omni-api` 默认；可用 `--concurrency` 覆盖）
- 每接口请求数：`--requests`（默认 80）
- 模式：本地临时端口 `ThreadingHTTPServer` + Mock ERP（零真实库写入；不调用 commit）
- 模型：`hy4flash`（本压测不调用 LLM；端到端延迟由主控另行执行）

| 接口 | 成功/总数 | QPS | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---|---|---|---|---|
| `GET /api/v2/tools` | 待执行 | 待执行 | 待执行 | 待执行 | 待执行 |
| `POST /api/v2/action/resolve` | 待执行 | 待执行 | 待执行 | 待执行 | 待执行 |
| `GET /api/v2/tasks` | 待执行 | 待执行 | 待执行 | 待执行 | 待执行 |
| `POST /api/v2/action/patch` | 待执行 | 待执行 | 待执行 | 待执行 | 待执行 |
| `POST /api/v2/action/refresh` | 待执行 | 待执行 | 待执行 | 待执行 | 待执行 |

**执行说明**：脚本仅在 `._hit()` 收到 HTTP 200 且响应 `ok=true` 时计成功；五个端点全部成功才返回 0。黑盒结果写入本文件，失败必须保留失败计数与错误现场，不得通过改门槛或省略端点制造全绿。
