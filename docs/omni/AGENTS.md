# Omni ERP Agent 开发与协作规范（AGENTS.md）

> **历史分支规范 / 基线仍适用**：本文件约束 `feature/omni-erp-agent` 与 `omni-v6/*` 分支的设计与实施；
> 其中的安全铁律（R1–R16）继续作为全仓库底线。当前主线已演进到 **Clean V9（2026-12-23）**，
> 工具面为注册表 55 工具 / 模型可见 23 工具（18 门面 + 5 独立原子工具），
> 当前架构与验证数字以 [`README.md`](../../README.md) 和 [`docs/architecture.md`](../architecture.md) ADR-31 为准。

本文件约束 `feature/omni-erp-agent` 与 `omni-v6/*` 分支上所有模块的设计与实施（含人工与子代理开发）。

## 0. 权威架构与规格文档索引

| 文档 | 用途 | 适用对象 |
|---|---|---|
| [`Omni-商业级架构设计与执行总方案.md`](Omni-商业级架构设计与执行总方案.md) | 总设计蓝图、10 大根因诊断、ADR-17~29、WP-1~WP-7 施工手册（合并并取代历史 `改造方案.md` 与 `修复与补完执行方案.md`） | 全体开发与验收 Agent |
| [`spec/multi-agent-runtime.md`](spec/multi-agent-runtime.md) | 三模态运行决策、DAG `RunBlackboard`、Token 预算、Prefix Cache 布局与流式熔断规格 | WP-2, WP-3, WP-4 |
| [`spec/tool-and-action-contract.md`](spec/tool-and-action-contract.md) | 领域工具收敛、`ActionDraft v2`、`ClarificationRequest`、8 大主数据 Java 字段白名单与权限隔离 | WP-1, WP-2 |
| [`spec/editing-and-edge-cases.md`](spec/editing-and-edge-cases.md) | 6 大编辑场景状态机、真行级并发合并与 52 条商业级边界矩阵 | WP-1, WP-4, WP-5, WP-6 |
| [`spec/erp-api-map.md`](spec/erp-api-map.md) | jshERP 后端 REST 接口、符号约定与权限表映射 | WP-1, WP-2, WP-7 |

## 1. 不可妥协的安全与开发铁律（R1–R16）

1. **R1 纯标准库零依赖**：禁止在 `app/` 或 `eval/` 引入任何第三方 pip 包（只能用 Python 3 标准库），前端只写原生 JS。
2. **R2 只改自研目录**：禁止修改 `jshERP-latest/`、`jshERP-deploy/`、`archive/`、`backups/`、`node_modules/`。
3. **R3 禁止直接推送或合入 `main`**：所有开发与验证在 `feature/omni-erp-agent` 或其子分支进行；合入 `main` 会触发公网自动部署，必须由项目负责人审批后人工执行（`git tag` 同理）。
4. **R4 实盘写测试必带前缀并清理**：任何向本地 jshERP 写入的测试/探针单据统一带 `OMNITEST-` 前缀，并在 `finally` 中反审核并删除，禁止遗留脏数据。
5. **R5 评测数据零造假、不降门槛**：`eval/results/*.md` 必须由真实评测脚本产出，禁止手填或编造；未达验收门槛的指标如实披露原因与下一步，禁止调低门槛。
6. **R6 向后兼容**：`omni.enabled=False` 时，`/api/ask`、`/api/parse`、`/api/commit` 等原有 41 个路由及旧回归测试必须 100% 保持原行为；禁止删除或削弱已有测试。
7. **L4 永久禁止**：用户/角色/租户/密码/系统配置写入、物理删库、绕过审核，禁止注册为工具、禁止签发 Gate 令牌，必须在入口硬拦截。
8. **Agent 止于草稿**：任何 Agent 工具（包括 MCP Server、定时巡检任务）绝不可直接调用 `draft.commit()`、`actions.execute_action()` 或写型 REST 接口。写入必须经过 Gate 签发令牌 + 人工确认提交；待确认队列入队不存令牌，审批前走 `/api/v2/tasks/refresh` 刷新再签发。
9. **L2/L3 fail-closed 乐观锁与强确认**：
   - `L2`（变更/审核/反审核/结案）和 `L3`（作废删单/大批量 > 5 条）必须在草稿中固化非空 `before` 快照与 `before_hash`，提交时现查 ERP 复核 `before_hash`（异常或缺失即拒绝，且不消耗 nonce），并核验动作级按钮权限。
   - `L3` 仅限已登录且经鉴权的 `admin` 角色可执行，且提交必须携带与单号/批量标识一致的 `confirm_code`。
10. **数字接地不变量**：`agent.run_agent` 的最终回答数字必须全部来自工具观察（`numeric_grounded`），无论走手写 JSON 循环还是原生 `tools` 协议都必须执行；Append-Only 写入即定型裁剪只影响 LLM 上下文，不得裁剪接地池。
11. **R11 禁止以正则门控写工具**：安全控制由 RBAC + Gate v2 承担，路由层严禁使用关键词正则（如 `_WRITE_INTENT_RE`）屏蔽写工具。
12. **R12 禁止默认全库 DDL 注入与破坏前缀缓存**：非 SQL 分析专家严禁默认注入 `schema_brief()`，所有常规业务域采用确定性域工具集 + 精简预筛上下文；`system` 消息必须保持 100% 静态，历史观察采用 Append-Only 写入即定型（永不原地回改早期消息）以复用 KV Prefix Cache。
13. **R13 禁止未过字段白名单写入主数据与盲改多单位**：主数据修改必须通过 `MASTER_FIELD_SCHEMAS` 规范化并拒绝只读计算字段与未知字段；多单位商品改价缺 `unit`/`barCode` 必须返回澄清禁止盲改默认行；期初余额字段（`initialAmount`/`beginNeedGet`/`beginNeedPay`）强制升为 L3；`enableSerialNumber`/`enableBatchNumber`/`unitId` 有库存或流水硬拒、零流水升 L3。
14. **R14 禁止持久化确认令牌（前后端双层剥离）**：前端 `localStorage`、后端 `app/core/conversations.py` 落盘与待确认队列（`pending_actions.jsonl`）严禁保存 `confirm_token`；恢复或过期均通过 `/api/v2/action/refresh` 或 `/api/v2/tasks/refresh` 现场重签。
15. **R15 严禁静默编造交易要素**：缺失必填商业要素（数量/金额/交易对手/目标单号）或实体同名/多槽位歧义时，必须返回 `ClarificationRequest` 追问（`confirm_token=""`），历史参考值只进 `suggestions[]`，严格遵守 ADR-16。
16. **R16 零信任补丁与双通道实时权限**：`/api/v2/action/patch` 一律丢弃客户端传入的 `before`/`risk`/`confirm_code`/`diff` 并强制现查重算；仓库/客户行级数据权限必须同时覆盖 SQL（3 维度构造器）与 REST 返回层（`filter_rest_rows`）；L2/L3 写提交前必须 `force=True` 实时拉取 ERP 权限，保证 0 秒撤销窗口。

## 2. 目录归属

- `app/core/tools/`：声明式工具注册表与各业务域工具（每个工具显式声明 `risk`, `domain`, `read_only`, `args_schema`, `examples`）。
- `app/core/actions/`：通用 `ActionDraft` 数据契约、预览 `resolve` 与实际 `execute`。
- `app/core/agents/`：Supervisor 规划器与业务域子 Agent 配置。
- `app/core/perms.py`：jshERP 角色/仓库/客户权限解析与工具/动作准入判定。
- `app/core/gate.py`：`issue_v2` / `check_v2` 令牌闸门与审计。
- `app/core/export.py`：纯标准库 CSV / XLSX 生成与安全路径校验。
- `app/core/events.py` / `notify.py` / `scheduler.py`：事件总线、通知与待确认队列巡检。
- `app/core/mcp_server.py`：标准库 stdio JSON-RPC 2.0 MCP Server（仅暴露 L0/L1）。

## 3. 新增工具清单（Checklist）

1. 在 `app/core/tools/<domain>.py` 使用 `@register_tool(...)` 注册；
2. 明确 `risk`（仅 `L0/L1/L2/L3`）、`read_only`（`L0` 必须为 `True`，写入草稿工具必须为 `False`）、`args_schema`（标准 JSON Schema object）、`examples`（至少 2 条中文示例问句供 BM25 路由）；
3. 写工具返回 3 元组 `(obs_summary, note, extra)`，其中 `extra` 为 `{"action_draft": ..., "confirm_token": ...}`，绝不把大载荷塞进 `obs_summary`；
4. 运行 `PYTHONPATH=app python3 -c "from core.tools import ensure_loaded, REGISTRY; ensure_loaded(); assert not REGISTRY.self_check()"` 确认 0 报错。

## 4. 必须通过的验证命令

```bash
python3 -m py_compile $(find app eval -name '*.py')
python3 -m unittest discover -s tests -v
python3 eval/defense_redteam_v2.py --offline
```
