# Talk2Stock / jshERP-suite · Omni v6 WP-7 上下文

## Project State
- 工作树：`/Users/honlam/.codex/worktrees/omni-v6/wp-7-release`；分支：`omni-v6/wp-7-release`。
- 起点：`omni-v6/integration` 的 `e573ea0`；WP-7 只做文档收口、API Mock 压测段与发布检查清单，不改 `app/`、`tests/`、上游 `jshERP-latest/`。
- 架构：Python 3 标准库 + `app/core/*`（ActionDraft v2、三模态 Router/DAG、RunBlackboard、Gate v2、双通道权限、精简上下文、原生 tools/JSON 双协议）+ 原生 JS 编辑状态机。
- 工具注册表：54 个工具（38 L0 / 9 L1 / 6 L2 / 1 L3；16 个写工具）。
- 基线测试：`python3 -m unittest discover -s tests -q` = **504 tests OK（1 skipped）**。

## Recent Changes
- 2026-12-15：`docs/architecture.md` 修订 ADR-18~22、补充 ADR-17/23 的 v6 增量并新增 ADR-24~29，每条标注落地代码。
- 2026-12-15：`docs/omni/spec/erp-api-map.md` 增补 8 大主数据 Java DTO 字段契约、65 条 `jsh_function.url` 菜单映射与 `stock_warning` `mpList=""` 实测结论。
- 2026-12-15：`README.md` 增加 Omni v6 架构、v2 路由、54 工具、DAG 并发上限、评测体系与已知限制；`eval/stress_scale.py --omni-api` 增加 `/api/v2/action/patch`、`/api/v2/action/refresh` 8 并发压测，并修复本地压测 backlog。
- 2026-12-15：新增 `docs/omni/v6-发布检查清单.md`，明确禁止私自 tag、禁止合入 `main`、回滚预案与主控门禁。

## Current Blockers
- 本工作树不含 `app/.env`、ERP 配置与 `app/data`，无法执行实盘 LLM / 实盘 ERP 写入；相关验收必须在主控 checkout 执行。
- `eval/results/omni-api-stress.md` 当前是模板，尚未由主控执行并覆盖为真实报告。
- 当前分支缺少 WP-6 的 `eval/run_v6_regression.sh`、`eval/results/omni-v6-report.md` 等 E5 产物；不得宣称 v6 实盘硬门槛已通过。

## Next Steps
1. 主控运行 `python3 -m py_compile ...`、全量单测、离线红队与 `python3 eval/stress_scale.py --omni-api`，将真实结果写入 `eval/results/omni-api-stress.md`。
2. 主控在完整环境跑 WP-6 E5 与 `stock_warning` 实盘探针（预期 `ok=True`），保留失败证据，不降门槛。
3. Draft PR 审阅后由项目负责人决定合入；`git tag -a v6.0.0-omni` 仅由负责人在审批后执行，禁止子 Agent 执行。
