# Omni ERP Agent 开发与协作规范（AGENTS.md）

本文件约束 `feature/omni-erp-agent` 分支上所有模块的设计与实施（含人工与子代理开发）。

## 1. 不可妥协的安全与开发铁律（R1–R6）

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
10. **数字接地不变量**：`agent.run_agent` 的最终回答数字必须全部来自工具观察（`numeric_grounded`），无论走手写 JSON 循环还是原生 `tools` 协议都必须执行。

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
