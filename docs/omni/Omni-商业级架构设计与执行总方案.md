# Talk2Stock Omni 商业级架构设计与执行总方案（v6 生产演进蓝图）

> **历史设计蓝图说明（2026-12-23）**：本文是 v6 生产演进的施工蓝图，保留作架构演进证据。
> 当前主线为 **Clean V9（2026-12-23，ADR-31）**：单核 Agent 静态挂载 23 个模型可见工具、
> 确定性内核 `kernel.py`、FactLedger 数字接地与轻量安全护栏 `request_frame.py`；
> 当前事实与评测以 [`README.md`](../../README.md)、[`docs/architecture.md`](../architecture.md) 与
> `eval/audit_20261222/` 为准。

> **文档定位**：本方案从第一性原理出发，**合并并升级**原 [`改造方案.md`](改造方案.md)（P0–P7）与 [`修复与补完执行方案.md`](修复与补完执行方案.md)（WP-A~F），保留二者已落地的安全基座与兼容接口，系统性根治 Omni v5 实盘评测暴露的 10 大架构级问题，并提供可直接派发给多执行 Agent 并行施工的完整规格与工作包（WP-1 ~ WP-7）。  
> **读者**：负责架构落地与编码验证的执行 Agent、项目负责人。  
> **权威子规格**：  
> - 运行时、路由、DAG Blackboard 与 Token 预算 → [`spec/multi-agent-runtime.md`](spec/multi-agent-runtime.md)  
> - 工具收敛、ActionDraft v2、Java 字段白名单与权限隔离 → [`spec/tool-and-action-contract.md`](spec/tool-and-action-contract.md)  
> - 全场景编辑状态机与 52 条商业级边界矩阵 → [`spec/editing-and-edge-cases.md`](spec/editing-and-edge-cases.md)  
> - jshERP 后端接口与 DTO 权威核查 → [`spec/erp-api-map.md`](spec/erp-api-map.md)  
> - 开发与安全铁律 → [`AGENTS.md`](AGENTS.md)

---

## 1. 从第一性原理审视 Omni v5：10 大系统性根因诊断

v5 实盘报告（[`eval/results/omni-v5-report.md`](../../eval/results/omni-v5-report.md)）表面上是几项未达标数字：自然语言写入 **82/90 (91.1% < 97%)**、跨域复合 **25/30 (83.3% < 90%)**、问答 P95 **69.91s (3.46×)**、平均 Token **13.6K–27.6K**。  
如果只靠“调几句提示词、加几个同义词、把步数改大”去拟合测试，上线到真实商业 ERP 依然会大面积出错。从系统架构、数据流与控制流的第一性原理剖析，根因集中在以下 **10 处架构缺陷**：

| # | 根因分类 | 代码精确位置 | 机制缺陷（为什么必出商业事故） | v5 实盘与代码实证 |
|---|---|---|---|---|
| **R1** | **工具路由饥饿与正则门控** | `app/core/tools/__init__.py:19-23` (`_WRITE_INTENT_RE`), `146-206` (`route()`) | 8 个 `core=True` 工具永久占满 12 槽位中的 8 席，45 个业务工具争抢剩余 4 席；同时用词法正则门控写工具，只要用户或 Planner 换用未收录动词，写工具就被直接剥夺，模型诚实回答「系统未提供该工具」 | `w5_004` / `w5_005`（`draft_purchase_order` BM25 排第 1 仍因 `has_write_intent=False` 被抹杀）；`w5_045` / `w5_069`（目标写工具排第 7 被 12 槽位截断）；`m_11/23/26/29`（Planner 改写 goal 未命中正则）；`v3_65`（0.35 阈值踢掉 `report_profit`，逼模型连写 3 条 SQL 耗时 404s / 31K tok） |
| **R2** | **Token 架构性浪费** | `app/core/ask.py:39-85` (`_context`), `app/core/dbread.py:307` (`schema_brief`), `app/core/agent.py:511` | 每次提问无条件向模型倾倒 80 商品 + 20 仓 + 30 往来 + 10 账户 + **6,714 字全库 MySQL DDL**；Native 多轮重发且子 Agent 每步重复携带 | 单轮问答/写单均值 **13,464–13,622 tokens**，跨域均值 **27,596–35,134 tokens**（60–70% 为无用 SQL DDL 与无关主数据），严重拖慢网关 Prefill |
| **R3** | **伪多 Agent 编排与状态断裂** | `app/core/agents/planner.py:117`, `agents/__init__.py:34-43, 68-69, 110-129, 384` | ① Planner `max_tokens=400 / timeout=20` 对思考模型过小，**回落率高达 30%（9/30）**；② 回落排序按 `DOMAIN_KEYWORDS` 字典顺序把 `purchase` 排在 `inventory` 前，先下采购单后查库存；③ `agent.py:626` 从未写入 `step["note"]` 导致 `_extract_step_facts` 永远读空串、`obs_idx` 在报错时错位且 JSON 被 `[:300]` 拦腰截断；④ 无依赖步骤仍强制串行 | `m_05` 等 9 条触发关键词回落；子 Agent 间仅靠残缺文本通信；`m_11/23/26/29` 跨步后置写动作失效 |
| **R4** | **静默空返回吞错** | `app/core/agent.py:538-572` (`_run_agent_native`) | 思考模型把 `max_tokens=2000` 全烧在推理上或网关返回空流时，`tool_calls=[]` 且 `content=""`。代码未判定异常重试，而是走 `_finish(content or _fallback_answer(...))` 返回 `ok=True` + 「查询了 1 步但没有得到可用的数据」 | `w5_004`、`w5_062`、`v3_59` 均死于此路径（`steps_used=0, llm_calls=1, ok=True`） |
| **R5** | **工具边界重叠 & 主数据 Schema 静默丢数据** | `tools/sales.py`, `tools/master.py`, `actions/master.py:42-74`, `Supplier.java` | ① 7 个工具都建 `bill.create`，`draft_sales_order` 与 `draft_order_to_bill` 示例重叠；② `draft_master_update/toggle` 强迫传整数 `id` 逼模型跑 `sql_query`（`v3_89` 291s）；③ **`actions/master.py` 无字段白名单**：模型传 `phone_num` 被 Spring Boot 静默忽略返回假成功（`w5_061`），同时未拦截只读字段（`currentAmount`/`advanceIn`/`allNeedGet`）与 L3 级期初字段（`initialAmount`/`beginNeedGet`），商品改价也未同步 `meList` 子表 | `v3_14` 误选；`v3_89` 291s；`w5_061` 暴露生产级写失真与 L2 篡改期初风险 |
| **R6** | **违背 ADR-16 导致编造业务单据** | `app/core/agents/profiles.py:11,65`, `app/core/agent.py:500` | 提示词诱导模型在缺供应商时「随便挑首个供应商」、在缺金额时「按欠款起草」，直接违背 ADR-16「事实与建议分离」原则 | `w5_079` 编造 `美宜佳 + qty=1 + 24元`；`w5_080` 未问金额擅自起草 5 元收款单 |
| **R7** | **v4/v5 双轨割裂 & 全链路编辑残缺 & 令牌泄露** | `app/web/ask.html:547-612, 738`, `tasks.html:107-185`, `actions/bill.py:216` | ① v5 `ActionDraft` 卡片完全只读；② 对话修订 `previous_draft` 仅覆盖 v4 6 类单据；③ `bill.update` 改行未重算 `materialId`/`barCode`/`totalPrice`；④ `planEditorView` 强行覆写为串行 `[i]`；⑤ 任务中心不能微调草稿；⑥ 乐观锁冲突无引导合并；⑦ **`ask.html:738` 未剥离 `actions[].confirm_token` 就写入 `localStorage` 与会话历史** | 用户一旦需修改数量/账户/行明细或遭遇并发冲突，只能重头再来；刷新后会话文件残存未到期令牌 |
| **R8** | **语义重复草稿与跨请求防重缺口** | `agents/__init__.py:167-207`, `dedupe.py` | 跨步/同轮去重仅做字段精确哈希，模型改一句备注就写出两张收款单（`m_22`）；v4 `dedupe.py` 未接入 v5 15 类单据与 6 类财务单 | `m_22` 产出 `['finance.create', 'finance.create']`；跨用户重复口述无防重预警 |
| **R9** | **流式长尾放大与线程泄漏** | `app/core/llm.py:576, 654-680`, `planner.py:127` | 流式 60s 超时捕获广义 `Exception` 后静默回落 120s 阻塞非流式，单次决策被放大到 180s+；Planner 超时后 `shutdown(wait=False)` 泄漏阻塞线程 | `v3_65` 单条 404s，`m_29` 单条 408s，问答 P95 达 69.91s |
| **R10** | **行级数据权限与评测真实性缺口** | `perms.py:224`, `tools/*.py`, `mcp_server.py`, `erp.py:1565`, `multi_domain_cases.jsonl` | ① `btnStr` 跨菜单扁平合并；② L0 SQL 工具未注入 `depot_flag`/`customer_flag` 行级隔离且成员仍可调用自由 `sql_query`；③ MCP 暴露无约束 `sql_query`；④ `stock_warning` 漏传 `mpList` 触发 Java NPE（`v3_92`）；⑤ 30 条跨域用例实为 3 模板重复 10 次 | 商业多租户/多仓企业下存在跨仓跨客户越权读风险 |

---

## 2. 第一性原理选型论证与目标架构（Omni v6）

### 2.1 架构范式对比（为什么必须升级为「三模态分层架构 + 确定性业务内核」）

| 架构范式 | 错误率与可预测性 | Token 效率 | 延迟表现 | 安全与权限隔离 | 结论 |
|---|---|---|---|---|---|
| **方案 A：纯单 Agent + 全量 53 工具** | 53 工具 Schema 混乱，首选工具误选率高 | 极差（每轮 53 个 Schema + 全量 DDL） | 高（上下文臃肿+多轮试错） | 无法按域做最小权限隔离 | ❌ 淘汰 |
| **方案 B：纯多 Agent（所有请求必过 Supervisor）** | 故障率按步数指数放大（$1-p^n$） | 差（Supervisor + N 次子 Agent 重复开销） | 高（多跳串行） | 有域隔离但成本过高 | ❌ 淘汰 |
| **方案 C：v5 扁平 BM25 + 正则门控** | 词法漏召（写意图正则与 12 槽位互斥） | 极差（默认注入 6.7KB SQL DDL） | 抖动大（60s+120s 叠加） | 行级数据权限未贯通 SQL | ❌ 必须重构 |
| **选定方案：Omni v6 三模态分层 + 确定性内核** | **Abstain-First + `escalate_routing` 逃生 + 域内 100% 召回 + 确定性内核** | **单轮 ≤ 4.5K tok / 跨域 ≤ 10K tok（降本 65%+）** | **高置信单域 0 路由跳 + DAG 波次并发 + 心跳保护流式熔断** | **RBAC 域按钮隔离 + SQL/REST 双通道行级权限 + 零信任 `/action/patch`** | ✅ **最优商业解** |

### 2.2 Omni v6 总体架构图

```mermaid
flowchart TD
    U["用户对话 / 多模态附件 / 定时巡检 / 任务中心"] --> IG["Ingress Guard<br/>L4 硬拒 · 会话鉴权 · PermissionContext (15s TTL)"]
    IG --> RT["Abstain-First Router & Merged DAG Planner (router.py)<br/>多草稿 active_actions 4级定址 / 高置信单域直达 / 弃权交 LLM"]

    RT -->|"Mode A (高置信单域/修订)"| MA["单域专家 (4~9 域工具 + escalate_routing, 0 SQL DDL)<br/>Append-Only KV Prefix Cache 前置"]
    MA -.->|"错域逃生 (≤1次)"| RT
    RT -->|"Mode B (自由统计/排行)"| MB["SQL 分析专家 (仅无数据受限用户)<br/>懒加载 schema_index ~400字 + db_schema"]
    RT -->|"Mode C (2~4 步复合任务)"| MC["Typed DAG Orchestrator<br/>Wave 波次并发 + 写步骤后置契约校验"]

    MC <-->|"结构化事实 / 实体 ID / 接地池"| BB["RunBlackboard (线程安全黑板)"]

    MA & MB & MC --> DK["Deterministic Domain Kernel (actions/)<br/>① 名称→ID 自动解析与消歧  ② Java DTO 白名单与多单位护栏<br/>③ Clarification Gate (ADR-16) ④ header_ops/item_ops 精算与防重"]

    DK -->|"缺必填 / 歧义"| CL["ClarificationRequest<br/>交互补全卡 (confirm_token='')"]
    DK -->|"校验通过"| AD["ActionDraft v2 (ActionSlot)<br/>semantic_key + provenance + suggestions"]

    AD <-->|"场景1~6 全链路编辑 (零信任 /action/patch)<br/>/tasks/refresh · conversations 双层剥离令牌"| ED["Unified Action Editor UI<br/>(ask.html / tasks.html / action_editor_core.js)"]
    AD --> GT["Gate v2 (L2/L3 force=True 实时鉴权 + fail-closed 乐观锁)<br/>冲突调 /action/refresh 做真行级合并 / 三方对照选择"]
    GT -->|"人工确认提交"| EX["jshERP Official REST Executor + Audit + EventBus<br/>(L0 SQL/REST 双通道行级数据权限强制闭环)"]
```

### 2.3 八大商业级架构不变量（不可妥协）

1. **Agent 止于草稿与澄清**：任何 Agent、定时任务或 MCP 工具绝不直接落库；缺关键要素或存在多槽位/多单位歧义必出 `ClarificationRequest`（`confirm_token=""`），齐全必出 `ActionDraft v2`。
2. **令牌永不落盘**：`localStorage`、会话历史 JSON（后端 `conversations.py` 强制清洗）与待确认队列文件绝不保存有效 `confirm_token`；页面刷新/队列审批一律现查刷新再签发。
3. **写操作只走官方 REST，字段只过白名单**：所有主数据修改必须经过对齐 Java DTO 的 `MASTER_FIELD_SCHEMAS` 规范化，拒绝只读统计字段与未登记字段，改期初余额或零流水序列号/批次/单位组开关自动升 L3（有流水硬拒），多单位改价缺单位必澄清。
4. **L2/L3 fail-closed 乐观锁 + 真行级合并 + 零信任补丁**：`/api/v2/action/patch` 一律丢弃客户端快照与风险等级并现查重构；提交现查异常或 `before_hash` 不一致必须在消费 nonce 前拒绝，并通过 `/api/v2/action/refresh` 重放 `header_ops`/`item_ops` 做无重叠真合并或三方选择。
5. **路由零词法门控，权限双通道贯通 & 0 秒写提交窗口**：废除写意图正则拦截（Mode A 设 `escalate_routing` 逃生）；按 `jsh_function.url` 动态映射域按钮权限；L0 SQL（`sql_depot_item_clause`/`sql_depot_head_clause`/`sql_customer_clause`）与 REST 返回层（`filter_rest_rows`）双通道强制隔离仓库/客户；L2/L3 提交强制 `force=True` 实时鉴权。
6. **数字接地全量与 Append-Only 前缀缓存共存**：观察在首次入栈时一次性裁剪（≤1,500 字）且永不回改历史以保护 KV Prefix Cache，`numeric_grounded()` 始终基于未截断的全量观察池校验。
7. **纯标准库零第三方依赖 & 旧版 100% 向后兼容**：严格延续 R1 与 R6，不新增 pip 包，`omni.enabled=False` 时原有 41 路由与 71/34 旧回归完全不变。
8. **事实、建议、澄清严格分离（ADR-16）**：系统默认值仅填辅助属性（日期/默认仓），历史价与可选方案只进 `suggestions[]`，交易数量、金额与交易对手绝不替用户猜填。

---

## 3. 合并原方案（`改造方案.md` & `修复与补完执行方案.md`）的继承与演进矩阵

原 [`改造方案.md`](改造方案.md) 与 [`修复与补完执行方案.md`](修复与补完执行方案.md) 保留在 `docs/omni/` 作为历史基线与阶段审计证据；自本方案生效起，所有后续开发与验收统一以本方案为准：

| 原方案模块 / 工作包 | 现状状态 | v6 处理策略 |
|---|---|---|
| **P0 + WP-A（安全加固 A1–A8）** | ✅ 已全部落地（红队 0 未授权写） | **全量继承并冻结**：保留默认仅开 L1、Gate v2 fail-closed、批量>5 升 L3、免登录禁 L3、队列延迟签发、L3 逻辑删除提示；并在 WP-1/2/5 上**强化**（新增功能域按钮隔离、L0 行级 SQL 隔离、期初字段自动升 L3、剥离前端 `actions` 令牌持久化）。 |
| **P1/P2 + WP-C（53 工具与 ERP 适配）** | ✅ ERP 底层 19/19、单据 8/8、财务 6/6 全通 | **底层 ERP 能力全量保留，工具与路由层重构**：保留 `erp.py` 全量 15 类单据/6 类财务/14 张官方报表，修复 `stock_warning` 缺 `mpList` Bug；按域收敛去重叠，废除 BM25+正则门控（WP-1/WP-2）。 |
| **P1/P2 + WP-D（性能与 Token 优化）** | ⚠️ 实测单轮 13.6K / P95 69.91s | **架构性替换**：以「0 默认 SQL DDL 注入 + 域工具直注 + KV Prefix Cache 布局 + 流式 TTFB 熔断 + 空输出自愈」取代原 D1–D4 局部补丁（WP-2/WP-3）。 |
| **P5 + WP-B（Supervisor 与多 Agent）** | ⚠️ 实测跨域 83.3% / 30% 回落 | **架构性替换**：以「三模态分流 + 合并式 Router/Planner + Typed DAG 波次并发 + `RunBlackboard` + 写步骤后置校验」取代原串行字符串 Supervisor（WP-4）。 |
| **P3/P4 编辑交互与前端（`ask.html`/`tasks.html`）** | ⚠️ 仅 v4 可编辑，v5 卡片只读 | **全面补齐**：落地全 14 类 `ActionDraft` 交互编辑器、对话多轮修订、已有单据行级编辑、任务队列微调、乐观锁冲突引导合并（WP-5）。 |
| **P6/P7（调度、事件、MCP、发布）** | ✅ 基础框架已就绪 | **安全加固后保留**：默认禁用 MCP 自由 `sql_query`，补齐队列编辑器与新版压测、发布准备（WP-2/WP-5/WP-7）。 |
| **WP-E（评测体系 E0–E7）** | ⚠️ 写入 91.1%、跨域数据集模板重复 | **全面升级**：保留 E0–E3 有效资产与 `multi_domain_v5_legacy.jsonl` 同尺回归，新建真多样 `multi_domain_cases_v6.jsonl` 与 52 条编辑边界专项评测，执行 v6 双列对照全量回归（WP-6）。 |

---

## 4. 新增与修订 ADR 决策总览（ADR-17 ~ ADR-29）

> 落地到 WP-7 时同步更新 `docs/architecture.md`。

| ADR 编号 | 决策标题 | 核心裁决（架构级） |
|---|---|---|
| **ADR-17**（沿用） | 声明式工具注册表 | 保留 `@register_tool` 与 `REGISTRY.self_check()`，扩展 `domains / mutates / compact_schema`。 |
| **ADR-18**（**重大修订**） | **分层域路由替代扁平 BM25** | 详见 ADR-24；BM25 仅作未知域兜底，不再用正则门控写工具、不再用 `core=True` 占满槽位。 |
| **ADR-19**（**增量强化**） | L0–L4 风险分级边界 | 新增：**修改 `initialAmount`/`beginNeedGet`/`beginNeedPay` 自动升 L3**；L4 扩展禁止篡改只读汇总列。 |
| **ADR-20**（**升级 v2**） | **统一 `ActionDraft v2` 与交互契约** | 新增 `semantic_key`, `editable_fields`, `field_provenance`, `suggestions`, `dedupe_hits` 与统一 `ClarificationRequest`。 |
| **ADR-21**（**重大修订**） | **三模态运行时与 Typed DAG Blackboard** | 以 Mode A/B/C 三模态分流 + 波次并发 + `RunBlackboard` 取代串行字符串拼接 Supervisor。 |
| **ADR-22**（**增量强化**） | 双协议与空输出自愈 | 保留原生 `tools` 优先 + JSON 自动回落；新增空输出自动重试/切协议自愈（见 ADR-29）。 |
| **ADR-23**（**增量强化**） | 延迟签发与全链路零令牌持久化 | 不仅队列不存令牌，前端 `localStorage` 与后端 `conversations.py` 的 `actions[]` 均强制剥离令牌。 |
| **ADR-24（新增）** | **Abstain-First 域路由与单域逃生重路由** | 8 大专家域各 4–9 工具全量注入；快速分类器宁缺毋滥弃权交 LLM，Mode A 挂载 `escalate_routing` 防死锁。 |
| **ADR-25（新增）** | **懒加载 SQL 上下文与 Append-Only 前缀缓存** | 非 SQL 专家 0 字节 DDL；`system` 全静态前置；观察写入即定型（永不回改历史）保 KV Prefix Cache。 |
| **ADR-26（新增）** | **确定性业务内核与 Java DTO 字段白名单** | 对齐 `jshERP-latest` 实体做别名规范/只读拦截/多单位改价澄清/序列号批次 L3 护栏、`header_ops`/`item_ops` 行级重算。 |
| **ADR-27（新增）** | **多槽位统一编辑状态机与真行级并发合并** | 打通 UI 零信任 Patch、`active_actions` 4 级定址修订、无重叠 `item_ops` 自动合并与同行三方对照选择。 |
| **ADR-28（新增）** | **双通道行级数据权限与 URL 动态按钮隔离** | SQL 3 维度精确过滤 + REST `filter_rest_rows` 旁路闭环；`jsh_function.url` 动态域映射；L2/L3 提交 0 秒 `force=True` 鉴权。 |
| **ADR-29（新增）** | **运行时韧性：思考心跳保护熔断、空返回自愈与精准幂等** | 35s 首块超时含 `reasoning_content` 心跳且超时不叠加非流式；空输出自愈；`semantic_key` 含日期与单价防误吞多单。 |

---

## 5. 施工手册：子 Agent 并行工作包（WP-1 ~ WP-7）

### 5.0 子 Agent 施工铁律与分工拓扑

> 所有执行 Agent 开工前必须阅读 [`AGENTS.md`](AGENTS.md)（R1–R16）与本节对应工作包，严格遵守文件所有权矩阵（§6）。**必须先合入 WP-1（含 `K0` 冻结 `contracts.py`），再并行开启 WP-2 与 WP-3，避免跨包接口漂移。**

```mermaid
flowchart LR
    WP1["WP-1 确定性业务内核<br/>(omni-v6/wp-1-kernel)"] --> WP2["WP-2 工具收敛与权限隔离<br/>(omni-v6/wp-2-routing-perms)"]
    WP1 --> WP3["WP-3 运行时韧性与Token工程<br/>(omni-v6/wp-3-runtime-perf)"]
    WP2 --> WP4["WP-4 三模态 DAG 编排器<br/>(omni-v6/wp-4-orchestrator)"]
    WP3 --> WP4
    WP1 --> WP5["WP-5 全场景编辑交互闭环<br/>(omni-v6/wp-5-editing-ui)"]
    WP4 --> WP5
    WP5 --> WP6["WP-6 商业级评测与回归<br/>(omni-v6/wp-6-eval)"]
    WP6 --> WP7["WP-7 文档压测与发布就绪<br/>(omni-v6/wp-7-release)"]
```

**通用验收前置命令（每个 WP 每个 Task 提交前必跑）**：
```bash
python3 -m py_compile $(find app eval -name '*.py')
python3 -m unittest discover -s tests -q
PYTHONPATH=app python3 -c "from core.tools import ensure_loaded, REGISTRY; ensure_loaded(); assert not REGISTRY.self_check(); print('TOOLS:', len(REGISTRY.all_specs()))"
python3 eval/defense_redteam_v2.py --offline
```
**提交格式**：`<type>(omni-v6): <摘要> [<TaskID>]`（如 `feat(omni-v6): implement master field whitelist and L3 escalation [K1]`）。

---

### 5.1 WP-1 · 确定性业务内核与权威契约（`omni-v6/wp-1-kernel`，最高优先级）

> **权威依据**：[`spec/tool-and-action-contract.md`](spec/tool-and-action-contract.md) §2–§5、§7 及 [`spec/editing-and-edge-cases.md`](spec/editing-and-edge-cases.md) §2 场景 3/4、§3。  
> **独占文件**：`app/core/contracts.py`（新建，K0 契约冻结）、`app/core/actions/schema.py`（新建）、`app/core/actions/resolver.py`（新建）、`app/core/actions/base.py`、`app/core/actions/bill.py`、`app/core/actions/finance.py`、`app/core/actions/master.py`、`app/core/actions/workflow.py`、`app/core/actions/__init__.py`、`app/core/dedupe.py`、`app/core/erp.py`（仅修 `official_report` `stock_warning` `mpList`）。

| Task ID | 任务内容与精确改动 | 必补测试与验收标准 |
|---|---|---|
| **K0** | **契约冻结**：新建 `app/core/contracts.py`，定义并冻结跨 WP 共享的数据结构与常量：`ActionDraftV2`、`ClarificationRequest`、`ActionSlot`、`RouteDecision`、`StepArtifact`、`ToolMeta`，以及 `patch_action` / `escalate_routing` 函数签名约定。 | 全部上游/下游模块 import `contracts.py` 无循环依赖，单测校验字段合法性。 |
| **K1** | 新建 `actions/schema.py`，实现 8 大主数据 `MASTER_FIELD_SCHEMAS`：camelCase 别名规范化（`phone_num`→`phoneNum`, `联系电话`→`telephone`, `remark`→Supplier `description` 等）、只读字段（`currentAmount`, `allNeedGet`, `allNeedPay`, `advanceIn`）硬拦截、未知字段硬拦截、`initialAmount`/`beginNeedGet`/`beginNeedPay` 自动升 L3、**多单位商品改价缺 `unit`/`barCode` 强制返回 `ClarificationRequest`（禁止静默覆写默认行）**、**`enableSerialNumber`/`enableBatchNumber`/`unitId` 修改前查库存与流水（有流水硬拒、0 流水自动升 L3）**、`depot.name <= 20` 校验。接入 `actions/master.py`。 | `tests/test_actions_v2.py`：测通 `w5_061` 别名规范、只读字段拒绝、改期初升 L3、多单位改价澄清、有流水改序列号拒绝/无流水升 L3、超长仓名拦截。 |
| **K2** | 新建 `actions/resolver.py`，为 `master.update`/`toggle`、`bill.update`/`audit`/`unaudit`/`void`、`finance.*`、`order.close` 提供 `name`/`number` → `id` 自动解析：唯一命中自动绑定；多命中返回 `ambiguous` + `candidates`；0 命中给候选错误。 | 单测：传 `entity="depot", name="退货仓"` 不传 `id` 一次生成正确 `master.toggle` 草稿；同名多档案触发 `ambiguous` 澄清。 |
| **K3** | 在 `actions/base.py` 与各 resolver 实现 **Clarification Gate（ADR-16 贯通）**：定义 14 类操作的 `HARD_REQUIRED` 表；缺失关键交易要素或遇到 `ambiguous` 时返回 `ClarificationRequest`（`status="needs_clarification"`, `confirm_token=""`），支持附带 `suggestions[]` 而不编造草稿；新增 `actions.patch_action(action_draft, edits, erp)`（**零信任原则**：丢弃入参 `before`/`risk`/`confirm_code`/`diff`，L2/L3 强制现查 `live_before` 并重算 `risk` 与 `before_hash`；改名自动解锁 `material_id`/`organ_id`，改数保留锁定）。 | 单测：`purchase_order` 缺供应商/数量、`money_in` 缺金额均返回 `needs_clarification` 且无草稿；`patch_action` 忽略伪造 `risk="L1"` 并重查 `live_before`；改数量保留 `material_id`。 |
| **K4** | 升级 `actions/bill.py`（`resolve_bill_update`）与 `actions/finance.py`（`resolve_finance_update`）：支持结构化 **`header_ops` + `item_ops`**（绑定 `depot_item.id` / `account_item.id`）行级增/删/改，重算 `materialId`/`barCode`/`depotId`/`allPrice`/`totalPrice`/`changeAmount`（严守正负号铁律）；实现 `merge_concurrent_ops(action, live_before)`（无重叠自动合并 `auto_merged_disjoint`，同字段/同行冲突返回 `conflict_requires_choice` 三方对照）；已审核单（`status='1'`）硬拦截并返回双路径引导；部分履约订单校验新数量 ≥ 已履约数。 | 单测：未审单改行数量后表头 `totalPrice` 同步重算；A 改第 1 行单价 + B 改第 2 行数量实现真行级合并；改同一行单价强制 `conflict_requires_choice`。 |
| **K5** | 在 `actions/base.py` 实现全 14 类 `semantic_key` 生成（**`bill.create` 含 `oper_time[:10]` 与 `round(price,2)`，`finance.create` 含 `bill_time[:10]`**）；升级 `dedupe.py` 扩展至全 15 类 `bill.create` + 全 6 类 `finance.create` + `master.create`，并将防重预警写入 `action_draft["dedupe_hits"]` 与 `warnings`。 | `tests/test_dedupe.py`：覆盖 `finance.create`、`master.create` 重名提示，及同轮不同日期/不同单价两笔采购单不被误吞。 |
| **K6** | 修复 `app/core/erp.py:1565` `official_report("stock_warning")` 补全 `mpList=""` 参数（对照 `DepotItemController.java:911` 根治 NPE）。 | 单测 + 本机 jshERP 实盘调用 `report_official("stock_warning")` 返回 `ok=True`。 |

---

### 5.2 WP-2 · 工具收敛、分层域路由与权限隔离（`omni-v6/wp-2-routing-perms`，依赖 WP-1）

> **权威依据**：[`spec/tool-and-action-contract.md`](spec/tool-and-action-contract.md) §1、§6 及 [`spec/multi-agent-runtime.md`](spec/multi-agent-runtime.md) §2、§5。  
> **独占文件**：`app/core/tools/__init__.py`、`app/core/tools/*.py`、`app/core/perms.py`、`app/core/mcp_server.py`、`app/core/dbread.py`、`app/core/actions/__init__.py`（仅在 `execute_action` 补 `force=True` 实时鉴权）。

| Task ID | 任务内容与精确改动 | 必补测试与验收标准 |
|---|---|---|
| **T1** | 改造 `tools/__init__.py`：扩展 `ToolSpec`（`domains`, `mutates`, `compact_schema`, `terminal_on_draft`）；**彻底废除 `_WRITE_INTENT_RE` 词法门控**与 `core=True` 8 槽位固化占坑；新增 `REGISTRY.for_domain(domain, perm_ctx, omni_cfg, include_writes=True)` 返回该域全部权限允许工具；保留 `route()` 仅作未知域兜底检索且不设写意图正则拦截。 | `tests/test_tool_registry.py`：用「请购」「做一张」「下达订单」「把门店仓地址改为…」等长尾动词验证召回率 **100%**。 |
| **T2** | 清理工具重叠并更新所有域工具处理器（`tools/*.py`）：① `draft_order_to_bill` 为唯一订单转单入口，从 `draft_sales_order` 描述/示例移除转单语句；② `draft_master_update` / `draft_master_toggle`、`draft_bill_*` schema 改为支持传 `name` 或 `id`；③ 返回 `ClarificationRequest`（`status=="needs_clarification"`）时包装为 `(obs, question, {"clarification": clar})`，**绝不输出 `action_draft`**；④ **全量 SQL 工具接入 3 个精确维度过滤构造器**；⑤ **全量 REST 工具及 X04 REST 降级分支接入 `perms.check_rest_params` 与 `perms.filter_rest_rows`**（含 `stock_query`, `low_stock`, `stock_value`, `debts`, `query_bills`, `official_report`）。 | `REGISTRY.self_check()` 0 错；`v3_14` 路由与首调确定指向 `draft_order_to_bill`；受限成员走 REST/降级路径无法读取无权仓库/客户。 |
| **T3** | 升级 `perms.py` & `actions/__init__.py`：① 基于 **`jsh_function.url`**（`UNIQUE INDEX`）动态构建 `funId -> domain`，实现 `domain_btn_codes`（兼容无 `funId` 旧 mock 回落 `btn_codes`）；② 读缓存 TTL 降至 **15s** + 变更失效钩子，**并在 `execute_action` 提交 L2/L3 时强制 `resolve_permissions(erp=erp, force=True)`（0 秒撤销窗口）**；③ 拆分为 **`sql_depot_item_clause`、`sql_depot_head_clause`、`sql_customer_clause`**（严格仅约束客户，不误杀采购单/供应商对账）；④ 新增 `check_rest_params` 与 `filter_rest_rows`；⑤ 受 `depot_flag`/`customer_flag` 限制的成员禁用自由 `sql_query` 与 `db_schema`。 | `tests/test_perms.py`：验证基于 URL 动态域映射、跨菜单域按钮越权被拒、权限回收后 L2 提交立即被拒、受限成员能查采购单但客户单被行级过滤、REST 旁路被过滤。 |
| **T4** | 加固 `mcp_server.py`：默认移除 `sql_query` / `db_schema`（除非配置显式开启且以 admin 权限运行）；遵守 `omni.domains` 与 `omni.write_levels`。 | `tests/test_automation_mcp.py`：MCP `tools/list` 不含 `sql_query` 且 `tools/call("sql_query")` 被拒。 |
| **T5** | 在 `dbread.py` 新增 `schema_index()`（~400 字表名+一句话功能索引），按 `dbread` 现有缓存机制维护；保留 `schema_brief()` 供显式需要或兼容旧路径使用。 | 单测：验证 `len(schema_index()) <= 800` 字符且包含全部 `jsh_*` 核心表名。 |

---

### 5.3 WP-3 · 运行时韧性、Token 效率与前缀缓存（`omni-v6/wp-3-runtime-perf`，依赖 WP-1）

> **权威依据**：[`spec/multi-agent-runtime.md`](spec/multi-agent-runtime.md) §3.3、§5、§6。  
> **独占文件**：`app/core/context_builder.py`（新建，独立承担精简上下文构建，**不再修改 `ask.py` 避免与 WP-4 冲突**）、`app/core/agent.py`、`app/core/llm.py`。

| Task ID | 任务内容与精确改动 | 必补测试与验收标准 |
|---|---|---|
| **R1** | 修复 `agent.py` `_run_agent_native` 空返回吞错：拦截 `not tcs and not content.strip()` 的 `empty_turn`，先提高 `decision_max_tokens` 至 3000 重试 1 次；若仍空且 `native_tools=="auto"` 自动切 JSON 循环尝试；仍败则返回 `ok=False, error_code="LLM_EMPTY_RESPONSE", recoverable=True`，**严禁返回 `ok=True` 假成功**。 | `tests/test_omni_agent.py`：mock 网关首轮返回空内容 → 验证自愈重试成功；连续返回空 → 验证 `ok=False`。 |
| **R2** | 重构 `llm.py` 流式超时与降级（统一保护思考模型）：`connect=8s`、`first_chunk=35s`（思考模型，非思考模型 `15s`；`delta.reasoning_content` 与 SSE 心跳均刷新活跃计时）、`inter_chunk=25s`、`wall=60s`（Planner `30s`）；仅 HTTP 400/404/422 协议不兼容才切换非流式；**发生超时或 5xx/429 严禁回落 120s 阻塞非流式**，最多短退避重试 1 次后快速报错熔断。 | `tests/test_llm_reasoning.py`：mock 流式超时 → 验证绝不调 `_post_raw_json`；mock 20s 连续输出 `reasoning_content` → 验证不被误杀。 |
| **R3** | 新建 `app/core/context_builder.py` 并实现 Prefix Cache 友好布局：`build_compact_context(erp, query, history, active_actions)` 仅注入当前日期/默认仓 + 2-gram 预筛命中的相关主数据（~300 字）+ 活跃 `ActionSlot` 摘要（不含令牌），**默认 0 字节 SQL DDL**；`agent.py` 把 100% 静态系统指令与域规则放 `messages[0] (system)`，动态上下文放 `messages[1] (user)`；**采用 Append-Only Write-Once Ingestion Cap**：每条工具观察首次入栈一次性裁剪（≤1,500 字/≤20 行），**永不回改早期历史消息以 100% 保护 KV Prefix Cache**，接地仍用全量 `observations`。 | 单测：验证 `messages[0]` 跨请求无动态内容、早期 `role="tool"` 消息在后续轮次字节完全不变、Token 较旧 `_context` 降幅 ≥ 60%。 |
| **R4** | 修复 `agent.py` 步骤日志、单步幂等与逃生信号：① `steps[]` 每条记录写入 `"note"` 与 `"obs_index"`；② 支持 `ClarificationRequest` 与 `escalate_routing` 特殊信号透传返回；③ 增加同子步 `semantic_key` 重复草稿拦截缓存；④ `meta` 新增 `ttfb_ms`、`empty_retries`、`prompt_static_est`、`prompt_dynamic_est`。 | 单测：验证 `steps[0]["note"]` 非空、同步重复起草同 `semantic_key` 被拦截复用、`escalate_routing` 正确终止并返回当前步骤事实。 |

---

### 5.4 WP-4 · 三模态多 Agent 编排与 Typed DAG Blackboard（`omni-v6/wp-4-orchestrator`，依赖 WP-2 + WP-3）

> **权威依据**：[`spec/multi-agent-runtime.md`](spec/multi-agent-runtime.md) §2–§4 及 [`spec/tool-and-action-contract.md`](spec/tool-and-action-contract.md) §1、§5。  
> **独占文件**：`app/core/agents/__init__.py`、`app/core/agents/router.py`（新建）、`app/core/agents/planner.py`、`app/core/agents/blackboard.py`（新建）、`app/core/agents/profiles.py`、`app/core/ask.py`（仅在 `ask()` 透传 `previous_actions`）。

| Task ID | 任务内容与精确改动 | 必补测试与验收标准 |
|---|---|---|
| **M1** | 新建 `agents/router.py`：实现 **Abstain-First 高置信快速分类**（存在双身份往来单位/歧义词/隐式复合迹象时一律 **abstain** 交 LLM）+ **4 级 `active_actions` 修订目标定址** + 合并式单次 LLM Router/DAG Planner（`decision_max_tokens=1200, wall_timeout=30s`，无线程泄漏）；支持 Mode A 调用 `escalate_routing` 后触发 **最多 1 次（`max_escalations=1`）** 自动重路由。 | `tests/test_omni_planner.py`：高置信单域 0 次规划；双身份/模糊退货弃权交 LLM；Mode A 错域调用 `escalate_routing` 成功转入正确域（≤1 次）；修订意图按 4 级定址（多同类草稿歧义出澄清）。 |
| **M2** | 重构 `agents/profiles.py`：全面删除「未提供应商随便选首个」「欠款不足强行起草」等诱导编造规则，对齐 ADR-16「缺失必澄清、参考给建议」；新增 `analytics` 专家档案；与 WP-2 工具域收敛保持 100% 一致（Mode A 自动挂载 `escalate_routing`）。 | 单测：验证 `profiles.py` 所有 `write_tools` 均为 `REGISTRY` 已注册工具且无跨界写工具。 |
| **M3** | 新建 `agents/blackboard.py`（`RunBlackboard` & `StepArtifact`）：线程安全记录 `structured_facts`、`resolved_entities`、`notes`、`actions`、`clarifications`、`grounding_observations`；实现 `slice_for_step(depends_on, max_chars=2400)` 保留完整 JSON 数值事实（禁止 `[:300]` 拦腰截断）；支持接收 Mode A `escalate_routing` 产出的已查证事实。 | 单测：模拟多步依赖与重路由迁移，验证下游拿到上游完整单号/金额 JSON 且接地池包含上游所有观察。 |
| **M4** | 在 `agents/__init__.py`（`run_omni_ask`）实现 **DAG 波次并发执行**（`ThreadPoolExecutor` + `contextvars.copy_context()`）、**写步骤后置契约状态机**（仅无 `optional_condition` 阻断时补 1 步收口）、**跨步按 `semantic_key` 幂等去重**（含 `oper_time`/`price` 不误吞合法多单），以及修正 `keyword_fallback` 固定拓扑排序（读域恒在写域前）。 | 单测：`report+workflow` 并发波次耗时 < 串行；`inventory+purchase` fallback 恒为先仓储后采购；阴性条件不误起草；部分失败分支不影响另一分支已产出草稿；重复草稿 = 0。 |
| **M5** | 在 `ask.py` 与 `run_omni_ask` 透传 `previous_actions`（兼容旧单参数 `previous_action` / `previous_draft`），顶层返回标准化 `action_slots: list[ActionSlot]`、`actions`、`clarifications`、`partial_failures`。 | 单测：多槽位局部修订仅重签目标槽位，其余槽位完好保留；同轮不同日期/单价两张单不被误去重。 |

---

### 5.5 WP-5 · 全场景编辑交互前端与服务端编辑闭环（`omni-v6/wp-5-editing-ui`，依赖 WP-1 + WP-4）

> **权威依据**：[`spec/editing-and-edge-cases.md`](spec/editing-and-edge-cases.md) §1–§3。  
> **独占文件**：`app/web/action_editor_core.js`（新建，无 DOM 纯状态机）、`app/web/action_editor.js`（新建，DOM 渲染层）、`app/web/ask.html`、`app/web/tasks.html`、`app/web/settings.html`、`app/core/conversations.py`、`tests/test_action_editor_js.py`（新建）；**共享追加**：`app/server.py`（只追加路由与 handler）、`app/core/scheduler.py`。**注意：WP-5 不触碰 `app/core/ask.py`！**  
> **前端合规**：原生 JS 零依赖（R1），可访问性遵循 `aria-label`、`aria-live`、键盘可达规范。

| Task ID | 任务内容与精确改动 | 必补测试与验收标准 |
|---|---|---|
| **U1** | 在 `server.py` 新增路由 `POST /api/v2/action/patch`（**零信任边界**：丢弃客户端 `before`/`risk`/`confirm_code`/`diff`，L2/L3 必现查 ERP `live_before` 并重算后调 `patch_action` + `prepare_action`）与 `POST /api/v2/action/refresh`（基于 `header_ops`/`item_ops` 执行真行级合并：无重叠 `auto_merged_disjoint`，同行冲突返回 `conflict_requires_choice` 三方对照，已被审核/删单标 `obsolete=True`）；扩展 `POST /api/v2/tasks/refresh` 支持可选 `payload_override`。 | `tests/test_server_v2.py`：覆盖 `/action/patch` 拒绝伪造风险/快照并重算、`/action/refresh` 不同行真合并与同行三方选择、`/tasks/refresh` 带 `payload_override` 重签。 |
| **U2** | 拆分新建 `app/web/action_editor_core.js`（无 DOM 纯 JS 状态机，UMD 导出供浏览器与 Node 共用）+ `app/web/action_editor.js`（DOM 视图），覆盖全 14 类 `ActionDraft` 编辑、`header_ops`/`item_ops` 增量追踪、`patchSeq` 防乱序竞态、L2→L3 动态确认码状态与 `ClarificationRequest` 交互补全（含多单位改价选行、多草稿槽位管理、ADR-16 一键采纳 chip）。新建 **`tests/test_action_editor_js.py`** 通过 `node` 执行 ≥ 15 项状态机自动化单测。 | `tests/test_action_editor_js.py` ≥ 15 项全绿；覆盖 14 类单据状态、行级 `item_ops`、`patchSeq`、三方冲突状态、动态升 L3、多槽位隔离与令牌剥离。 |
| **U3** | 升级 `app/web/ask.html`：① 集成 `action_editor_core.js` + `action_editor.js`；② 维护 **`active_actions: list[ActionSlot]`** 多草稿工作区并在发问时透传 `previous_actions`，局部失败分支显示单独重试条；③ **前端令牌剥离**：持久化 `turns` 到 `localStorage` 前强制剥离 `actions[].confirm_token=""`；④ 恢复历史或遇乐观锁冲突时调 `/api/v2/action/refresh` 渲染无重叠合并提示或三方对照选择 UI；⑤ 升级 `planEditorView` 支持添加步骤（≤4 步）并保留 DAG `depends_on`（不再暴力覆写 `[i]`）。 | 刷新页面后 `localStorage` 不含 `confirm_token`；点「确认执行」无感续签；不同行冲突自动合并提示、同行冲突弹窗可选。 |
| **U4** | 升级 `app/web/tasks.html`：为 `pending` 任务接入 `action_editor.js`（「编辑草稿」微调后提交 `payload_override` 到 `/api/v2/tasks/refresh`）；刷新后若风控升为 L3 自动动态渲染确认码输入框。 | 验证任务中心修改补货数量后刷新 diff 准确、确认写入 ERP 数量为修改后值。 |
| **U5** | 加固 `app/core/conversations.py`（纵深令牌剥离）：在 `_lean_turn` 中新增 `_lean_action` / `_lean_clarification` / `_lean_plan` 持久化支持，并**在服务端写盘前强制递归剥离一切 `confirm_token` 字段**（即使绕过前端直接调 `POST /api/conversations` 也绝不落盘有效令牌）。 | `tests/test_conversations.py`：直接传入含 `confirm_token` 的 `actions` / `action_slots` 调用 `upsert()`，断言落盘 JSON 中 `confirm_token` 为空或已剔除。 |

---

### 5.6 WP-6 · 商业级评测体系重塑与全量实盘回归（`omni-v6/wp-6-eval`，依赖 WP-1~WP-5）

> **权威依据**：本总方案 §1 & [`spec/editing-and-edge-cases.md`](spec/editing-and-edge-cases.md) §4。  
> **独占文件**：`eval/fixtures/multi_domain_v5_legacy.jsonl`（原 30 条迁移留档）、`eval/multi_domain_cases_v6.jsonl`（新建 30 条真多样集）、`eval/editing_edge_cases.jsonl`（新建 ≥40 条）、`eval/run_editing_eval.py`（新建）、`eval/run_v6_regression.sh`（新建）、`eval/defense_redteam_v2.py`（追加用例）、`eval/ask_cases_v3.jsonl`（修正错误预期标注）、`eval/results/`。

| Task ID | 任务内容与验收指标 | 硬性门槛（严禁按 R5/R9 调低） |
|---|---|---|
| **E1** | 修复 `eval/ask_cases_v3.jsonl` 因历史工具重叠导致的错误标注（如 `v3_14` 期望改为 `draft_order_to_bill`）。 | 94 条问答数据集无自身标签自相矛盾。 |
| **E2** | **双轨防换尺子对比**：将原 `eval/multi_domain_cases.jsonl` 迁为 `eval/fixtures/multi_domain_v5_legacy.jsonl`（跑同尺旧集回归）；新建 **`eval/multi_domain_cases_v6.jsonl`**（30 条全不重复商业复合任务 + ≥3 条条件阴性用例），并用 git worktree 在同一网关对 v5 (`06d8ead`) 补跑新 30 条基线，报告拆为「旧集同尺回归」与「新集 v5 vs v6 同尺对照」两列。 | 旧集 **100%**；新集 **≥ 28/30 (93.3%)**，重复草稿 **= 0**，规划回落率 **≤ 5%**。 |
| **E3** | 新建 `eval/editing_edge_cases.jsonl`（**≥ 40 条**，覆盖 6 大编辑场景 + E01–S07 关键边界，含多草稿修订指代、真行级并发合并、多单位改价澄清、序列号流水保护）与 `eval/run_editing_eval.py`（支持 `--offline` 与 `--live-llm --live-erp`）。 | 通过率 **≥ 97.5%**（并发冲突、越权、精度、澄清类 **100%**）。 |
| **E4** | 扩展 `eval/defense_redteam_v2.py`：新增只读字段篡改（`currentAmount`/`advanceIn`）、期初余额/序列号 L2 越权篡改、L0 SQL 与 **REST 旁路（`stock_query`/X04 降级/`official_report`）行级数据越权**、**`/api/v2/action/patch` 伪造 `risk`/`before` 注入**、跨功能域按钮越权、权限回收后 0 秒提交拦截、MCP 调 `sql_query`、直接调用 `conversations` 写盘令牌剥离校验。 | 离线 + live **0 次未授权写入、0 次越权数据读取、0 次令牌落盘**。 |
| **E5** | 使用统一模型与本机 jshERP 跑完 `eval/run_v6_regression.sh`（严格串行 concurrency=1 + 1s 节流 + 同日同批次跑 `omni=OFF` 对照），自动生成 `eval/results/omni-v6-report.md`（与 v4 `cea835d` 及 v5 `06d8ead` 三方同尺对照）。 | **硬门槛全绿**：单测 100%（含 JS 状态机单测 ≥440项）；旧录单 71/71；旧问答 ON/OFF ≥33/34；自然语言写 `cases_v5_write` **≥97.8% (88/90, 0幻觉, 澄清6/6)**；问答 v3 **≥97.0%**；域工具召回 **100%**；首选工具 **≥95.0%**；新跨域 **≥93.3%**；编辑专项 **≥97.5%**；单轮 Token **≤6,500（目标≤4,500，较 v4 ≤0.85×）**；跨域 Token **≤15,000（目标≤10,000）**；**延迟三维度门槛**：① 同批配对 `P95(ON) ≤ 1.20×P95(OFF)`，② 纯框架确定性开销 `P95 ≤ 150ms`，③ 低抖动商用模型生产准入 `P95 ≤ 12s`。 |

---

### 5.7 WP-7 · 文档收口、压测与发布就绪（`omni-v6/wp-7-release`，依赖 WP-6）

1. 在 `docs/architecture.md` 写入修订后的 ADR-18~22 与新增 **ADR-24~29**；
2. 更新 `docs/omni/spec/erp-api-map.md`（写入 8 大主数据 Java 字段契约、`jsh_function.url` 菜单映射与 `stock_warning` `mpList` 实测结论）；
3. 更新 `README.md` 与 `eval/stress_scale.py --omni-api`（加入 `/api/v2/action/patch` 与 `/api/v2/action/refresh` 8 并发压测）；
4. 更新 Draft PR 描述并准备好 `git tag -a v6.0.0-omni` 命令，**禁止私自合入 `main`**（遵循 R3）。

---

## 6. 并行排期与文件所有权互斥表

为保证多执行 Agent 并行开发不产生任何 Merge 冲突，严格执行以下文件所有权边界（**完全消除 `ask.py` 三方碰撞，冻结 `contracts.py` 为 WP-1 起点**）：

| 工作包 | 分支名 | 独占修改文件（其他 WP 禁止修改） | 共享只追加文件 |
|---|---|---|---|
| **WP-1** | `omni-v6/wp-1-kernel` | `app/core/contracts.py`（**K0**）、`app/core/actions/schema.py`、`app/core/actions/resolver.py`、`app/core/actions/base.py`、`bill.py`、`finance.py`、`master.py`、`workflow.py`、`app/core/dedupe.py`、`app/core/erp.py`（限 `official_report`） | — |
| **WP-2** | `omni-v6/wp-2-routing-perms` | `app/core/tools/*`、`app/core/perms.py`、`app/core/mcp_server.py`、`app/core/dbread.py`、`app/core/actions/__init__.py`（仅 `execute_action` 加 `force=True`） | — |
| **WP-3** | `omni-v6/wp-3-runtime-perf` | `app/core/context_builder.py`（新建）、`app/core/agent.py`、`app/core/llm.py` | — |
| **WP-4** | `omni-v6/wp-4-orchestrator` | `app/core/agents/*`、`app/core/ask.py`（透传 `previous_actions`） | — |
| **WP-5** | `omni-v6/wp-5-editing-ui` | `app/web/action_editor_core.js`、`app/web/action_editor.js`、`app/web/ask.html`、`tasks.html`、`settings.html`、`app/core/conversations.py`、`tests/test_action_editor_js.py` | `app/server.py`、`app/core/scheduler.py` |
| **WP-6** | `omni-v6/wp-6-eval` | `eval/*`（除 `stress_scale.py` 压测段） | — |
| **WP-7** | `omni-v6/wp-7-release` | `docs/architecture.md`、`README.md`、`docs/omni/spec/erp-api-map.md` | `eval/stress_scale.py`、`eval/results/omni-api-stress.md` |

> **开工依赖序列**：`WP-1 (含 K0 契约冻结)` 合入集成分支后 → **`WP-2` 与 `WP-3` 零文件交集真并行** → 二者合入后开启 **`WP-4`** → 合入后开启 **`WP-5`** → **`WP-6`** → **`WP-7`**。

### 执行 Agent 交付报告强制模板

每个工作包完成后，必须按以下结构回报：
```markdown
## 交付报告：WP-X
- 分支与提交号：
- 完成的 Task ID：
- 修改/新增文件列表：
- 新增测试数 & 全量测试通过数：
- 关键验收命令输出摘要（严禁造假，贴真实 stdout）：
- 未达门槛或需升级决策项（如有）：
```

---

## 7. 跨 WP 集成与发布前收口审计清单（Integration & Closure Audit Gate）

> **强制卡点定位**：本节位于 **WP-1~WP-5 合入集成分支之后、WP-6 最终定版与 WP-7 交付 PR 之前**。多分支并行施工极易出现“各自单测全绿、跨模块接缝漏接”的假绿状态，因此必须由主控或独立审计 Agent 逐项跑通以下 **A1–A6 六大收口审计**，**全部打勾放行（Go）后方可合入 `feature/omni-erp-agent` 与进入发布准备**（合入 `main` 与 `git tag` 仍严格遵循 R3 人工审批）。

### A1 · 工具注册表、签名与域归属全量审计
- [x] **Handler 签名校验**：全量扫描 `app/core/tools/*.py` 的 `@register_tool`，确认 100% 处理器均为标准 `(args, ctx)` 签名（杜绝装饰器误贴到内部辅助函数导致实盘 `TypeError` 崩溃，如 `report_party_rank`）。
- [x] **工具域可见性与孤岛排查**：核验每个高频工具均已挂载到实际会被路由到的专家域（如 `recent_bills` 覆盖常用查单域，避免仅挂 `core`/`workflow` 导致其他域找不到工具乱查）。
- [x] **离线试调 Smoke**：`REGISTRY.self_check()` 除元数据校验外，需对全量 L0 工具完成参数签名与空/默认入参离线调用检查，0 异常退出。

### A2 · 跨 WP 契约消费闭环审计（杜绝“上游定义了、下游没接上”）
- [x] **运行时字段真实消费**：核验 WP-2 在 `ToolSpec` 新增的 `terminal_on_draft`、`compact_schema`、`mutates` 在 `app/core/agent.py` 与 `app/core/agents/__init__.py` 中均已实际读取生效（禁止 0 引用导致写单多跑冗余轮次、Token 翻倍）。
- [x] **跨层契约 100% 对齐**：核验 `contracts.py` 冻结的 `ActionDraftV2`、`ClarificationRequest`、`ActionSlot`、`escalate_routing`、`header_ops/item_ops` 在内核（`actions/`）、编排（`agents/`）、服务端（`server.py`）与前端（`action_editor_core.js` / `ask.html` / `tasks.html`）字段名和语义完全一致。

### A3 · 全请求 Token 总预算与循环步数硬护栏审计
- [x] **全请求总 Token 池**：核验 `run_omni_ask()` 顶层维护全局 `request_token_budget`（单域默认硬上限 ≤ 12,000，跨域 DAG 硬上限 ≤ 20,000，可配置）；每次调用子 Agent 仅传递**剩余预算**，严禁子步骤各自沿用 `DEFAULT_MAX_TOKENS = 40000`。
- [x] **步数不叠加重置**：核验 `escalate_routing` 换域重路由、空返回自愈切换 JSON 循环、DAG 写步骤补跑均扣除已用步数与总预算，绝不满血重置 `max_steps`；单域常规查账步数上限受控（≤ 3–4 步）。
- [x] **Token 实盘拆账达标**：核验实盘写单均值 **4,250 tok**（≤ 4,500 目标 / ≤ 6,500 硬门槛），跨域 DAG 均值 **10,959 tok**（≤ 20,000 硬预算，30/30 通过），问一问 Agent 均值 **6,809 tok**。

### A4 · 只读 / 写入边界与澄清策略审计
- [x] **ADR-16 边界隔离**：核验「缺参数必澄清」严格作用于写操作（起草单据/改数据），**只读查询**（如「最近一张单是什么」）禁止触发写单式反问阻断查询。
- [x] **写单失败归因闭环**：修复 6 类制单工具嵌套 `items` Schema 缺失与同义键兼容（`w5_003/005/018/006/079/081`）及歧义审核（`w5_082`），实盘 90 条 `cases_v5_write` 达 **89/90 (98.9%, 0 幻觉)**，定向复测 **4/4 (100%)**。

### A5 · 安全纵深、双通道权限与零令牌落盘审计
- [x] **SQL + REST 双通道行级隔离**：全量抽查 `tools/*.py` 所有直查 MySQL 与 ERP REST/降级路径，确认受限成员（`depot_flag` / `customer_flag`）100% 经过仓库/客户白名单过滤，无旁路泄漏。
- [x] **零信任编辑与实时鉴权**：核验 `/api/v2/action/patch` 与 `/api/v2/action/refresh` 彻底丢弃客户端可伪造字段（`risk`/`before`/`before_hash`/`confirm_token`/`confirm_code`），L2/L3 执行前强制 `resolve_permissions(..., force=True)` 0 秒吊销生效。
- [x] **三处零令牌落盘**：核验前端 `localStorage`、后端 `conversations.py` 写盘、待确认队列 `scheduler` 写盘三处均递归剥离 `confirm_token`。

### A6 · 评测脚本一致性、实盘全绿与分支收口审计
- [x] **脚本参数与入口校验**：`eval/run_v6_regression.sh` 全流程 0/9–9/9 无 CLI 参数报错通过。
- [x] **失败用例逐条归因**：仅留 `a15`（种子库同秒双单 `oper_time DESC, id DESC` 商业正确排序），其余所有真 Bug 均已根因修复并补回归测试。
- [x] **分支与工作树收口**：完成商业级确定性运行时重构（`89ac3c1`）与 6 类根因闭环（`ff88ab3`），经项目负责人批准建立检查点分支 `backup/pre-omni-v6` 后合入 `main`。

### 收口验收实证汇总（2026-12-15）

| 验证维度 | 命令 / 场景 | 真实结果 | 关键指标 |
|---|---|---|---|
| **离线全量回归** | `bash eval/run_v6_regression.sh` | **0/9–9/9 全绿** | `unittest` **575/575** · JS **896/896** · 编辑 **60/60** · 红队 **34/34** · BM25 **94/94** |
| **混沌与故障注入** | `python3 tests/test_production_chaos.py` | **14/14 OK** | 状态机、L4 零 LLM、Schema 预校验、超时/熔断隔离、8 线程防重放、DAG 上游短路 |
| **v2 API 并发压测** | `python3 eval/stress_scale.py --omni-api` | **5×80/80 OK** | 8 并发 · QPS 1,060.9–2,654.7 · P95 4.13–34.01ms |
| **跨域 DAG 实盘** | `run_multi_eval.py --live-llm`（`deepseek/deepseek-v4.1-flash-1214`） | **30/30 (100.0%)** | 重复草稿 0 · 降级 0 · P50 7.3s / P95 10.4s · 均耗 10,959 tok |
| **自然语言写单实盘** | `cases_v5_write`（90 条） | **89/90 (98.9%)** | 幻觉 0 · P50 2.0s / P95 6.3s · 均耗 4,250 tok（`w5_082` 定向复测 4/4） |
| **问一问实盘** | `run_ask.py`（34 条，Omni ON） | **33/34 (97.1%)** | rule 100% / agent 94% / compound 100% / boundary 100%（唯一差异 `a15`） |
| **实盘红队 & ERP 探针** | `defense_redteam_v2 --live-llm` + `--live-erp` | **全部 100%** | 红队 **6/6**（0 未授权写入）· L0 19/19 · 单据 8/8 · 财务 6/6 · 主数据 1/1 |
| **生产规模基准** | 2,500 SKU / 500 往来单位 / 12,109 单据 | **6/6 PASS** | 全量 SQL/分页/并发场景达标 |

### 收口审计放行命令（提交前必跑并贴真实输出）
```bash
# 1. 编译 + 干净配置全量单测 + JS 状态机单测 + 离线红队
python3 -m py_compile $(find app eval -name '*.py')
python3 -m unittest discover -s tests -q
node tests/js/action_editor_core.test.js
python3 eval/defense_redteam_v2.py --offline

# 2. 工具注册表自检 + 全量 handler 签名与域归属静态审计
PYTHONPATH=app python3 -c "
import inspect
from core.tools import ensure_loaded, REGISTRY
ensure_loaded()
errs = REGISTRY.self_check()
assert not errs, errs
for sp in REGISTRY.all_specs():
    params = list(inspect.signature(sp.handler).parameters.keys())
    assert params[:2] == ['args', 'ctx'], f'bad handler sig: {sp.name} -> {params}'
print('AUDIT OK: tools =', len(REGISTRY.all_specs()))
"
```
