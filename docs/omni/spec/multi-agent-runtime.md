# 多 Agent 运行时、语义路由、DAG Blackboard 与 Token 预算规格

> **历史规格说明（2026-12-23）**：本规格为 Omni v6 多域 DAG 运行时定义（当前默认 `single_core`，
> 该路径保留为 `omni.architecture="multi_agent"` 可选架构）；Clean V9 当前实现见
> [`README.md`](../../../README.md) 与 [`docs/architecture.md`](../../architecture.md) ADR-31。
>
> 状态：Omni v6 权威运行时规格（取代 v5 扁平 BM25 + 字符串拼接串行 Supervisor）  
> 关联文档：[总方案](../Omni-商业级架构设计与执行总方案.md) · [工具与动作契约](tool-and-action-contract.md) · [全场景编辑与边界矩阵](editing-and-edge-cases.md)  
> 适用工作包：WP-2（路由隔离）、WP-3（运行时韧性与 Token 效率）、WP-4（三模态多 Agent 编排）

---

## 1. 设计原则（第一性原理）

1. **按复杂度分层，不搞「一刀切多 Agent」**：多 Agent 编排（Supervisor + 子 Agent）有不可消除的延迟乘数、跨步误差放大（$1 - p^n$）与上下文重复开销。对高置信唯一单域请求应当 **0 额外路由 LLM 调用** 直达单域专家（预计占常规请求的 50–65%），其余模糊、双身份或跨域请求统一交给合并式 LLM Router/Planner，并提供单域错分逃生出口（`escalate_routing`）。
2. **用域边界替代全局 BM25 抽奖**：每个专家域精简后仅有 4–9 个工具，全量注入域内工具的 JSON Schema 仅需 ~1,400–2,200 chars（~500–800 tokens），换取 **100% 路由召回率**，并彻底废除脆弱的 `_WRITE_INTENT_RE` 写意图正则与 `core=True` 8 槽位占坑。
3. **共享黑板取代有损文本截断**：子 Agent 间不得通过 `[:300]` 截断的字符串或未落盘的 `step.note` 传递信息，必须通过类型化的 `RunBlackboard` 读取上游精确 JSON 事实与已解析实体 ID。
4. **Token 效率与 Prefix Cache 协同**：在本地/云端推理网关上，输入 Token（尤其是重复的 6.7KB SQL DDL 与未缓存的动态 System Prompt）直接决定 Prefill 与思考耗时。默认 **0 字节 SQL DDL 注入**、100% 静态 System Prompt 前置缓存，以及 **Append-Only 写入即定型（Write-Once Ingestion Cap）** 保持前缀永不失效，是核心性能设计约束。

---

## 2. 三模态混合执行决策树

统一入口 `agents.run_omni_ask()` 经过入口安全门（L4 硬拒绝 + 登录鉴权校验）后，由 `agents/router.py` 生成唯一 `RouteDecision`，将请求精准分流至以下三种执行模态之一：

```mermaid
flowchart TD
    IN["用户请求 + 会话状态 (active_actions / history / attachments)"] --> G["L4 入口硬拦截 + 权限解析"]
    G --> REV{"存在活跃 active_actions<br/>且为修订意图?"}
    REV -->|"是"| FAST_REV["Mode A (修订快路径)<br/>4 级定址直达目标 ActionSlot"]
    REV -->|"否"| DET["Abstain-First 高置信快速分类器<br/>(零 LLM, 宁缺毋滥)"]
    DET -->|"高置信单一域命中 (50~65%)"| MODE_A["Mode A: 单域专家<br/>(0 路由 LLM, 域内 4-9 工具 + escalate_routing)"]
    DET -->|"明确自由统计/自定义SQL特征"| MODE_B["Mode B: 懒加载 SQL 分析专家<br/>(注入 schema_index ~400字, 按需 db_schema)"]
    DET -->|"弃权 abstain / 模糊 / 双身份 / 复合意图"| LLM_RP["合并式 LLM Router + DAG Planner<br/>(单次 JSON 调用, ≤1200 tok)"]
    MODE_A -.->|"发现落错域或跨域<br/>escalate_routing (≤1次)"| LLM_RP
    LLM_RP -->|"输出 1 步 (非 SQL)"| MODE_A
    LLM_RP -->|"输出 1 步 (analytics/sql)"| MODE_B
    LLM_RP -->|"输出 2~4 步 DAG<br/>(失败则安全关键词拓扑兜底)"| MODE_C["Mode C: Typed DAG Orchestrator<br/>(Wave 并发 + RunBlackboard + 后置契约校验)"]
```

### 2.1 各模态职责、逃生机制与预算边界

| 模态 | 适用场景 | 路由 LLM 开销 | 注入工具集 | SQL DDL 注入 | `max_steps` | 目标 Token（总） |
|---|---|---|---|---|---|---|
| **Mode A · 单域专家** | 高置信单业务域查/写/流转、活跃槽位修订 | **0 次**（高置信唯一命中）或 1 次（弃权后归口） | 该域权限内完整工具（4–9 个）+ 逃生元工具 `escalate_routing`（~60 tok） | **0 字节** | 4（单步写单常为 2） | **≤ 4,500** |
| **Mode B · SQL 分析专家** | 自定义排名、跨表统计、自由时间区间、专用工具未覆盖问题 | 0–1 次 | `analytics` 域工具（`sql_query`, `db_schema`, `report_official`, `export_report`, `query_bills`） | 仅 `schema_index()`（~400 字）+ `CORE_SQL_CHEATSHEET`，按需 `db_schema` | 5 | **≤ 6,500** |
| **Mode C · Typed DAG Orchestrator** | 跨 ≥2 个业务域的并发查询或「先查后写」复合指令（如「查欠款并生成收款单」「查毛利并审核单据」） | 1 次（合并式 Router+Planner） | 每步按 `step.domain` 精确装配，仅 `write` 步开放域写工具，`read` 步只给 L0 | **0 字节**（除非某步为 `analytics` 域） | Read 步 3 / Write 步 3–4 | **≤ 10,000** |

> **Abstain-First 分类器与 `escalate_routing` 逃生规则**：
> 1. 快速分类器**禁止**像旧正则那样强行猜域：凡出现跨身份实体（同一名称既在供应商又在客户）、未带方向词的「退货/对账/调账」、或包含隐式多意图迹象时，必须直接 **abstain（弃权）** 交给 LLM Router/Planner；
> 2. Mode A 均额外挂载轻量级元工具 `escalate_routing(reason, suggested_domains)`：若单域专家在首轮或查证后发现请求实属其他域（或需要跨域协同），调用该元工具即可中止当前局部循环，保留已查得的 `StepArtifact` 写入黑板，并触发 **最多 1 次（`max_escalations=1`）** LLM 重路由（防死循环）。
> 3. **关键权限不变量**：受 `depot_flag=True` 或 `customer_flag=True` 行级数据权限限制的普通成员（`not ctx.is_admin`），**禁止进入 Mode B 的自由 `sql_query`**，只允许使用已注入行级范围过滤条件（`sql_depot_item_clause` / `sql_depot_head_clause` / `sql_customer_clause`）与 REST 行级过滤（`filter_rest_rows`）的声明式 L0 工具（详见 [工具与动作契约 §6](tool-and-action-contract.md#6-权限隔离升级规范adr-28)）。

---

## 3. 核心数据结构契约

### 3.1 `RouteDecision`（路由决策输出，契约冻结于 `app/core/contracts.py`）

```python
{
    "mode": "single" | "analytics" | "dag" | "revision",
    "domain": "purchase",                  # single / analytics / revision 时非空
    "domains": ["inventory", "purchase"],  # 涉及域列表
    "plan": None | DAGPlan,                # mode == "dag" 时非空
    "active_action_revision": False,       # 是否命中活跃 ActionSlot 修订快路径
    "target_slot_index": None | int,       # 命中修订时精确锁定的槽位下标
    "escalated_from": "" | str,            # 若由 Mode A escalate_routing 重路由，记原域
    "source": "fast_rule" | "llm_planner" | "keyword_fallback" | "override" | "escalated",
    "router_ms": 0,
    "router_tokens": {"prompt": 0, "completion": 0},
}
```

### 3.2 `DAGPlan` 与 `PlanStep`

取代 v5 无模式的松散步骤定义，新增 `mode`（读写意图）与 `optional_condition`（条件性写操作开关）：

```python
{
    "multi_domain": True,
    "domains": ["inventory", "purchase"],
    "source": "llm_planner" | "keyword_fallback" | "override",
    "steps": [
        {
            "step": 1,
            "domain": "inventory",
            "agent": "仓储专员 Agent",
            "mode": "read",                # "read" | "write"
            "goal": "查询可口可乐 500ml 在各仓库的当前库存及安全库存下限",
            "depends_on": [],
            "needs": [],
            "expected_kind": "",           # mode="write" 时可提示如 "bill.create" / "finance.create"
            "optional_condition": ""       # 若为空则必须产出草稿/澄清；非空如 "仅当库存低于安全线时执行"
        },
        {
            "step": 2,
            "domain": "purchase",
            "agent": "采购专员 Agent",
            "mode": "write",
            "goal": "若步骤 1 显示可口可乐库存不足，向供应商起草 550 瓶可口可乐采购订单草稿",
            "depends_on": [1],
            "needs": ["可口可乐 500ml 当前库存与安全库存下限", "可口可乐历史/默认供应商"],
            "expected_kind": "bill.create",
            "optional_condition": "仅当库存不足时起草"
        }
    ]
}
```

**`validate_plan(plan)` 强校验规则**：
1. `steps` 非空列表，长度 `1 <= len(steps) <= 4`；
2. `step` 从 `1` 开始严格连续递增；
3. `domain` 必须属于 `ALLOWED_DOMAINS = {"purchase", "sales", "inventory", "finance", "master", "report", "workflow", "analytics", "system"}`（`retail` 自动归一化为 `sales`）；
4. `mode` 必须为 `"read"` 或 `"write"`（`report` / `analytics` / `system` 域强制只能为 `"read"`，防止规划器在只读域排入写意图）；
5. `depends_on` 只能包含 `< step` 的正整数，天然无环（DAG）；
6. `goal` 长度 `4 <= len(goal) <= 200`，禁止整句机械照搬跨 3 个以上无关域的长文本。

### 3.3 `RunBlackboard` 与 `StepArtifact`（修复 `step.note` 丢失与截断缺陷）

**历史缺陷定位**：v5 `agent.py:626`（Native）和 `agent.py:379`（JSON）构造 `rec` 时**从未写入 `note` 字段**，导致 `agents/__init__.py:119` 的 `st.get("note")` 永远为空串，同时 `obs_idx` 在步骤 `ok=False` 时错位，且将观察直接 `[:300]` 截断。

**v6 强制契约**：
1. `agent.py` 在工具执行成功时，**必须在 `steps[]` 记录中同步落盘 `"note": str(note or "")`** 与 `"obs_index": len(observations) - 1`**，彻底消除索引漂移；
2. `agents/blackboard.py` 提供线程安全的 `RunBlackboard` 类：

```python
class StepArtifact:
    step: int
    domain: str
    mode: str                         # "read" | "write"
    ok: bool
    answer: str
    notes: list[str]                  # 工具模板句（确定性事实）
    structured_facts: list[dict]      # [{"tool": str, "key_fields": dict, "note": str}]
    resolved_entities: dict           # {"party": {...}, "materials": [...], "bills": [...]}
    drafts: list[dict]                # v4 兼容（若存在）
    actions: list[dict]               # ActionDraft v2 + confirm_token（仅在内存中，绝不进模型历史）
    clarifications: list[dict]        # ClarificationRequest 列表
    grounding_observations: list      # 完整未截断观察（用于全局数字接地）
```

**黑板下游切片规则 `blackboard.slice_for_step(depends_on, max_chars=2400)`**：
- 若 `depends_on` 非空，仅汇总所依赖步骤的 `StepArtifact`；若为空，不注入无关平行分支事实（降低上下文污染）；
- 优先注入 `resolved_entities`（如已查到的单号 `00000001203`、往来单位、当前欠款/库存精确键值对）+ `notes` + 核心数值字段，**严禁对 JSON 进行拦腰 `[:300]` 截断导致语法破损或关键数字被截掉**；
- 若总字符数超过 `max_chars=2400`，按字段优先级保留 `resolved_entities > notes > 数值摘要`，保留结构完整性；
- 下游步骤的数字接地池强制合并为 `blackboard.grounding_pool(depends_on) + sub_g_obs`。

---

## 4. DAG 波次并发执行与写步骤后置校验

### 4.1 波次调度（Wave Scheduling）

当 `DAGPlan` 包含独立分支（如「查本月销售毛利报表并审核待审单据 XSCK001」，Step 1=`report`, Step 2=`workflow`, `depends_on=[]`）：
1. 计算每个步骤的拓扑深度 `wave(s) = 0`（若 `depends_on` 为空）或 `1 + max(wave(d) for d in s.depends_on)`；
2. 同波次（`wave == k`）存在 ≥2 个步骤时，使用 `concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(wave_steps)))` 配合 `contextvars.copy_context()` 并发执行，确保 `cfgmod.current_request_user()` / `perm_ctx` / `usage.jsonl` 归因线程隔离不串号；
3. 按 `step` 编号升序提交 `StepArtifact` 到 `RunBlackboard`，再推进 `wave == k + 1`；
4. 单步写操作（`mode == "write"`）如存在同域多写步骤或共享前置，保持按序确定性提交至黑板，并按 `semantic_key` 幂等去重。

### 4.2 关键词兜底排序规则（消除先写后读倒序）

当模型规划器超时或格式异常退回 `keyword_fallback` 时，域执行顺序**不得**按字典定义顺序排列（v5 把 `purchase` 排在 `inventory` 前导致 `m_05` 先下单后查库存），必须按以下固定拓扑优先级排序：

```python
FALLBACK_DOMAIN_ORDER = [
    "report",     # 0. 只读报表
    "analytics",  # 1. 只读统计
    "system",     # 2. 只读权限/日志/消息
    "inventory",  # 3. 仓储查询（或仓储动作）
    "sales",      # 4. 销售/订单查询
    "master",     # 5. 主数据核查/维护
    "purchase",   # 6. 采购下单/转单
    "finance",    # 7. 财务收付款/核销
    "workflow",   # 8. 审核/反审核/结案/作废
]
```

同时，`keyword_fallback` 为读域步骤自动设置 `mode="read"`、为写域步骤设置 `mode="write"` 且 `depends_on` 指向前置所有 `read` 域步骤，确保上游库存/欠款/单号先落地黑板。

### 4.3 写步骤后置契约状态机

```mermaid
stateDiagram-v2
    [*] --> ExecuteStep: 运行子 Agent (read 步 max_steps=3 / write 步 max_steps=3)
    ExecuteStep --> HasArtifact: 产出 ActionDraft 或 ClarificationRequest
    ExecuteStep --> ReadOnlyStep: step.mode == "read"
    ExecuteStep --> CheckPrecondition: step.mode == "write" 且 0 草稿 & 0 澄清
    CheckPrecondition --> ConditionalSkip: 存在 optional_condition 且上游事实不满足条件<br/>(或上游明确报错目标不存在/库存已足)
    CheckPrecondition --> EnforceWriteTurn: 无阻断条件，模型未落出草稿或澄清
    EnforceWriteTurn --> ExecuteRetry: 注入精确提示「请立即调用写工具起草或说明缺失参数」，追加 1 步
    ExecuteRetry --> HasArtifact: 产出草稿或澄清
    ExecuteRetry --> ExplicitIncomplete: 仍未产出，标记 step_incomplete 并告知原因
    HasArtifact --> [*]
    ReadOnlyStep --> [*]
    ConditionalSkip --> [*]
    ExplicitIncomplete --> [*]
```

---

## 5. 量化 Token 预算模型与 KV Prefix Cache 布局

### 5.1 逐项 Token 对比（理论 + 实测基线对照）

| 构成项 | Omni v5 实测现状 | Omni v6 目标设计 | 削减机制 |
|---|---|---|---|
| **Router / Planner** | 复合词即调 400 tok（易截断回落） | 高置信单域 0 tok；其余 1 次 ~600 tok | Abstain-First 快速分类拦截 50–65% 高置信单域 |
| **System Static Prompt** | 每轮混入动态内容，缓存失效 | 固定 ~450 tok（纯静态规则） | 100% 静态前置，适配 KV Prefix Cache |
| **Tool Schemas** | 固定最多 12 个（含无关核心工具），~1,200 tok/轮 | Mode A 4–9 个域工具 + `escalate_routing`，~550–950 tok/轮 | 域内收敛，剔除跨 53 域冗余工具 |
| **SQL Schema (`schema_brief`)** | **每次请求无条件注入 6,714 字（~4,500 tok）** | **Mode A/C 默认 0 tok**；Mode B 仅 `schema_index` ~300 tok | 非 SQL 专家零 DDL 注入 |
| **主数据清单 (`_context`)** | 80商品+20仓+15供+15客+10账 全量注入（~1,800 tok） | `context_builder` 仅相关 Top-K（~250 tok） | 2-gram 预筛 + 仅注入命中实体 |
| **多轮 Observation 入栈** | 每轮注入高达 3,000 字，无前缀保护 | **Append-Only 写入即定型**：入栈一次性裁剪 ≤1,500 字/≤20 行 | 永不原地改历史消息，100% 保护 KV Prefix Cache；全量观察留内存池接地 |
| **单轮查询/写单合计** | **13,464 – 13,622 tokens** | **3,500 – 4,800 tokens（降幅 65–72%）** | 较 v4 基线（8,642）降至 **≤ 0.6×** |
| **跨域复合任务合计** | **27,596 – 35,134 tokens** | **8,000 – 10,500 tokens（降幅 65–70%）** | 消除了重复 `base_context` 与多余试错轮次 |

### 5.2 KV Prefix Cache 友好消息布局规范（Append-Only 不变前缀）

无论走 `_run_agent_native` 还是手写 JSON 循环，`messages` 构造必须严格遵循「**静在前、动在后、历史只追加不回改**」：

1. **`messages[0]` (`role="system"`)**：只包含 100% 静态的系统不变量 + 当前域专属规则（来自 `profiles.py`）。**严禁**在 `system` 中放入当前日期、主数据名单、历史记录、黑板事实、随机 ID 或 `history` 文本。
2. **`messages[1]` (`role="user"`)**：按固定分段顺序组装动态上下文（由独立模块 `app/core/context_builder.py` 生成）：
   - `# 当前日期与默认设置`（今天/本月、默认入/出库仓）
   - `# 相关主数据参考`（仅本问句命中的 Top-K 实体，~250 tok）
   - `# 当前会话与活跃草稿`（最近 6 轮精简对话 + 当前未提交的 `active_actions` 槽位摘要，不含令牌）
   - `# 前序步骤已核实事实`（仅 Mode C 下游步由 `RunBlackboard` 提供）
   - `# 用户需求`（本步 `goal`）
3. **`messages[2..N]`（Append-Only Write-Once Ingestion Cap）**：
   - 每条工具观察在**首次追加**进 `messages` 时一次性执行定型裁剪（列表 ≤ 20 行附 `{"_truncated": 原始行数}`、序列化上限 **1,500 字符**）；
   - **禁止**在后续轮次原地改写或压缩更早轮次的 `role="tool"` 内容（原地篡改历史消息会击穿 KV Prefix Cache，导致第 3/4 轮强制全量重算 Prefill）；
   - 未裁剪的完整观察始终留存内存 `observations[]` 供 `numeric_grounded()` 最终审计。

---

## 6. 运行时韧性与流式快速熔断契约

### 6.1 空输出自愈状态机（根治 `steps_used=0, ok=True` 静默吞错）

**缺陷根因**：`agent.py:538` 当网关返回 `tool_calls=[]` 且 `content=""` 时，代码未拦截空输出即返回 `ok=True` + 「查询了 1 步但没有得到可用的数据」，直接制造了 `w5_004`、`w5_062`、`v3_59` 失败。

**自愈状态机**：
1. 检测 `empty_turn = (not tcs and not content.strip())`；
2. 若发生 `empty_turn` 且本会话 `empty_retries < 2`：
   - 第 1 次自愈：不计入有效业务步，记录 `empty_retries += 1`，将 `decision_max_tokens` 临时上调至 `max(3000, cur * 1.5)`，在消息尾部追加短纠偏提示 `"上轮返回为空，请立即输出 tool_calls 或明确中文答复"` 后立即重调；
   - 第 2 次自愈（若仍为空）：自动降级至手写 JSON 协议（`_run_agent_json`）执行一轮尝试（仅当 `native_tools == "auto"` 时）；
3. 若连续自愈仍失败（或触发不可恢复网关异常）：必须返回 `{"ok": False, "recoverable": True, "error_code": "LLM_EMPTY_RESPONSE", "message": "AI 模型连续返回空响应，请点击重试或切换模型档案"}`，**绝不允许以 `ok=True` 返回「查询了 1 步」**。

### 6.2 流式 HTTP 超时与快速熔断规范（消除 404s 长尾）

**缺陷根因**：`llm.py:576, 654-680` 流式超时（60s）后捕获广义 `Exception` 并静默进入同步阻塞 `_post_raw_json`（120s），单次 LLM 决策最长可阻塞 **180s**，多轮累加可达 **404s**（如 `v3_65` 404s、`m_29` 408s）。

**新超时与降级策略（保护思考模型，绝不叠加阻塞）**：
1. **四段式细粒度超时**：
   - TCP/TLS 建连超时：`connect_timeout = 8s`；
   - 首块（First Chunk）超时：`first_chunk_timeout = 35s`（思考/推理模型档案默认，非思考模型档案可配 `15s`）；**关键**：网关推送的 `delta.reasoning_content` 思考流及 SSE 心跳注释行均视为活跃数据并立即刷新计时，避免误杀正常思考中的模型；
   - 块间（Inter-Chunk）静默超时：`inter_chunk_timeout = 25s`；
   - 单次 LLM 调用总墙钟上限：`wall_timeout = 60s`（Planner 设 `30s`）。
2. **精确错误分类（禁止对超时降级阻塞非流式）**：
   - 仅当 HTTP 状态码为 `400 / 404 / 422` 且报错体包含 `stream` / `stream_options` / `tool` 等协议不兼容特征时，才允许切非流式或记录 `_quirks`；
   - 当发生 **超时（`TimeoutError` / 墙钟超时）或 HTTP 429/5xx** 时，**严禁**回落 120s 非流式阻塞调用！允许最多 1 次短指数退避重试（延迟 1.5s），若仍超时立即快速失败上报 `LLM_TIMEOUT`，交由前端重试或 Planner 回落；
3. **线程泄漏修复（`planner.py`）**：
   - 底层请求绑定 `wall_timeout = 30s` 强制 socket 关闭，确保超时取消后线程立即自然退出，不再使用 120s 挂死后台线程池。

### 6.3 运行时可观测性指标（`meta` 扩展）

每次 `run_omni_ask()` 必须在 `res["meta"]` 中精确输出：
- `mode`: `"single" | "analytics" | "dag" | "revision"`
- `router_ms`, `planner_ms`, `steps_ms`（按波次或步列出）
- `tools_injected`: 每步实际注入工具数（及工具名列表）
- `llm_calls`, `empty_retries`, `ttfb_ms`（各次调用首字节时间列表）
- `tokens`: `{"prompt": int, "completion": int, "prompt_static_est": int, "prompt_dynamic_est": int, "estimated": bool}`
- `deduped_count`: 跨步语义去重数量

---

## 7. 验收基准（WP-2 / WP-3 / WP-4 对应门槛）

| 指标 | v5 实测基线 | v6 验收门槛 |
|---|---|---|
| 空输出 `steps_used=0, ok=True` 出现次数 | 3/94 (ask_v3) + 2/90 (write) | **0 次** |
| 单轮平均 Token（`run_ask` / `run_ask_v3`） | 8,987 / 13,622 | **≤ 6,500**（目标 ≤ 4,500，较 v4 ≤ 0.85×） |
| 跨域复合任务平均 Token（`run_multi_eval`） | 27,596 | **≤ 15,000**（目标 ≤ 10,000） |
| 跨域规划回落率（`keyword_fallback`） | 9/30 (30.0%) | **≤ 5%** |
| 域内工具路由召回率 | 依赖正则+BM25（写单漏召） | **100.0%** |
| 单轮 P95 延迟（三维度科学门禁） | 69.91s (ask) / 35.79s (同批 omni=OFF) / 104.5s (write) | ① **同批配对门禁**：同日同网关串行对照 `P95(omni=ON) ≤ 1.20 × P95(omni=OFF)`；② **纯框架确定性开销**（Mock LLM）：`P95 ≤ 150ms`；③ **低抖动商用模型生产门禁**：`P95 ≤ 12s` |
