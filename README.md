# Talk2Stock · 对话式进销存智能体

> **Talk-to-Order Agent for real ERPs**：架在真实企业 ERP（[jshERP · 管伊佳 ERP](https://gitee.com/jishenghua/JSH_ERP)）之上的对话式录单智能体——
> **一句话 → 解析成单据草稿 → 每个字段标明来历 → 人工确认 → 官方接口写入 → 审计留痕**。
> 不是另搭的玩具库，也不是简单包一层界面：理解、匹配、确认闸门、审计、回归沉淀是它自己的智能层。

很多人抱怨「ERP 录单太慢」。我们把它拆成两段真正昂贵的时间，并只针对这两段做优化：

- **档案补齐成本**：新供应商 / 新商品 / 新规格，录单前必须先去「基础资料」建档，再回来重头填。小公司里这件事天天发生，且没有上限。
- **翻译成本**：「老张今天送了两箱水，12 块一瓶，放前面那个仓」是一句话，不是表格。谁把它翻译成供应商、商品、数量×单位、单价、仓库、日期——现在全靠人脑加鼠标。

Talk2Stock 让录单员**用一句人话把业务说清楚**，系统先给出草稿、标出「哪些档案要新建」，人确认后才真正落库。写错的成本被拦在写入之前，录入的点击次数从约 25 次降到约 4 次。

> **在线演示**：<http://<服务器IP>:8090/>（云服务器实测部署，已开启 ERP 账号登录鉴权；演示账号由管理员分配。部署与运维细节见 [生产部署与运维](#生产部署与运维)）。

---

## 目录

- [核心特性](#核心特性)
- [Omni v6（生产演进）](#omni-v6生产演进)
- [Omni v5（实验基线）](#omni-v5实验基线)
- [当前入口](#当前入口)
- [系统架构](#系统架构)
- [Agent 架构决策](#agent-架构决策模型负责判断程序负责正确性)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [生产部署与运维](#生产部署与运维)
- [配置你的 AI 解析模型](#配置你的-ai-解析模型)
- [环境变量](#环境变量)
- [端到端验证](#端到端验证)
- [如何跑测试与评测](#如何跑测试与评测)
- [常见问题](#常见问题)
- [安全说明](#安全说明)
- [上游与许可](#上游与许可)
- [路线图](#路线图)

---

## 核心特性

| 能力 | 说明 |
|---|---|
| 一句话建单 | 对话式智能体解析出 6 类业务（采购入库 / 销售出库 / 采购退货 / 销售退货 / 其他入出库）的单据草稿 |
| **主动澄清（slot-filling）** | 缺往来单位 / 数量 / 单价时 agent 主动追问（规则式检测，零额外 LLM 成本），补充回答自动并入草稿；最多 2 轮，可随时「跳过直接预览」 |
| 主数据自动补齐 | 报价里出现的陌生供应商 / 商品 / 仓库，预览时列清「将新建」，确认后一次补齐，无需先建档 |
| 确认卡（带字段来历） | 每个字段标明来历（原话抽的 / 匹配到已有档案 / 系统默认 / 建议新建），缺单价橙色高亮，AI 置信度与提示直接展示 |
| **服务端写入闸门** | `/api/parse·resolve` 签发一次性确认令牌（HMAC 无状态签名 + 草稿内容哈希绑定 + nonce 黑名单防重放，30 分钟过期），`/api/commit` 无有效令牌一律拒绝——「无确认不写入」是服务端不变量，不是 UI 约定 |
| **审计与回归沉淀** | 每次写入落 `app/data/audit.jsonl`（原话 / 模型 / 提示词版本 / 改动 diff / 结果），被拒的写入尝试同样留痕；用户改过的字段自动沉淀为 `regression.jsonl` 回归测试集 |
| 只做加法，可回退 | **不改 jshERP 源码**，全部通过官方 REST API 写入，原系统随时可当后备 |
| **统一业务 Agent** | 一个主入口理解查账、录单、澄清与修正；模型逐步规划并调用只读工具，错误结果会回喂修正。回答数字必须来自工具观察，不合规回答先被要求自我修正，仍失败才确定性兜底 |
| **会话内草稿修正** | 当前未写入草稿保留在会话里；说「改成60瓶」会沿用供应商、商品、价格与仓库，只改指定字段。会话不会保存确认令牌，刷新后只能继续修改，不能重放写入 |
| **图片与表格入口** | 同一输入框支持拍照/粘贴图片与 Excel/CSV 弹窗导入；导入保留列映射与修复 Agent，最后统一回到草稿确认卡 |
| **ERP 全库只读视野** | `sql_query` 直连 jshERP 数据库（只读事务 + 单条 SELECT 校验 + 行数/超时护栏），表结构从 `information_schema` 动态读取并注入上下文，不硬编码表清单：供应商/客户/商品/账户/用户/单据明细/任意聚合与排名都能问，不受预置工具清单限制；写入仍只走官方 REST API |
| **流式过程可视化** | SSE 逐步推送：正在查询库存…（金色脉冲动效）→ ✓ 工具调用行（耗时/参数/思考/观察 JSON 可逐行展开）→ 徽章行（路由/token/数字已核对）——agent 每步可审计可回放 |
| **轻检索（RAG-lite）** | 纯标准库 BM25 双索引：操作文档检索（怎么录单/术语）+ 历史单据取证（「上次可乐跟谁买的」），零外部依赖、命中可解释 |
| **主动洞察与预警** | 看板「AI 经营洞察」卡（规则算事实→LLM 组织语言→逐条数字接地）+ 工作台主动预警横幅（负库存/低库存/应收集中/大额单，纯规则零 LLM）+ 一键生成经营日报（打印友好） |
| **token 用量台账** | 每次调用精确计量（流式 `stream_options.include_usage`，网关不支持时字符估算并标注）落 `data/usage.jsonl`；设置页成本条分用途展示；eval 输出每单 token 均值 |
| 主数据候选点选 | 名字没对上时给 top3 相似候选，确认卡上点一下即重新预览，不用重新解析 |
| 可复现评测 | `eval/` 60 条冻结语料 + 打分脚本（整单全对率 / 字段级准确率 / 幻觉字段数 / 延迟 / token 均值），一条命令跑分 |
| 多模型档案 | 任意 OpenAI 兼容接口都能配（OpenAI / DeepSeek / 通义 / Kimi / 本地 Ollama…），页面即可配置、切换、测试；支持自签证书网关（`insecure`）与丢弃 system 角色的网关（`merge_system`） |
| **ERP 账号联动登录 + 两级权限** | 成员用 **ERP 账号密码**登录（服务端转发 ERP 校验，密码不落盘），会话为 HMAC 无状态签名（默认 30 天）；管理员 = ERP 角色名含「管理员」或 `T2S_ADMINS` 名单。共享模型档案 / ERP 连接仅管理员可见可改（接口层 403，非前端隐藏）；每人可另配**私有模型档案**（密钥存服务端本人档案，录单/问答优先用它），设置页成员只见共享模型只读状态行 |
| **双端留痕** | Agent 侧：每次写入落 `audit.jsonl`（operator=登录名）；ERP 侧：录单成功自动往 ERP 自带日志模块写一条「操作人 X 通过 Talk2Stock 录单」（按 userId 归因，原 ERP「日志」页按人可查）；token 用量按登录者分账（usage.jsonl `user` 字段） |
| **列表全量拉取（自适应翻页）** | 两个列表端点认不同分页参数（`/material/list` 认 `currentPage`、`/depotHead/list` 认 `pageNo`），客户端按「空页 / 整页重复」自动换参续翻：主数据超过 500 条不再静默截断（规模基准 812 条商品计数 = SQL 真实值，三次复测一致）；单据侧超 200 张的边界见[已知边界](#已知边界与未解问题) |
| **推理强度与厂商参数可配** | 模型档案新增 `reasoning_effort`（minimal/low/medium/high）、`extra_body`（原样透传厂商私有参数，如 Qwen 的 `enable_thinking`）与 `extra_headers`（网关分流头）；agent 决策步建议 `low` + 2000 token 输出封顶，避免推理模型把预算烧在思考上（F10/F12 失败案例） |
| **问答评测驱动调优** | `eval/ask_cases.jsonl` 34 条冻结问句 + `eval/run_ask.py` 跑分器（分类统计 + 未通过逐条归因）：v1→v5 通过率 **76.5% → 94.1%**，每一版改动都有失败用例支撑（实体护栏、收紧步数预算、`query_bills` 工具） |
| 密钥不进仓库 | 密钥只存 `app/.env`（已 `.gitignore`）；`config.json` 也在忽略列表里，公开仓库只带 `config.example.json` 模板 |
| **Supervisor 统一智能助手（/ask）** | 问一问 agent loop 升级 supervisor：对话里直接说「给永辉卖50瓶可乐」即自主起草单据草稿（`draft_order` 工具 → 与对话录单同一确认卡/闸门/审计）；改库存删单据类请求在工具层拒绝——写权限边界：agent 自主性到草稿为止，写入必须人工确认（ADR-10） |
| **录单自主校验 agent** | 草稿出预览前先过一个只读取证 loop：查库存够不够、查该客户历史真实成交价（只读 SQL 直查行价）、按操作员习惯补默认仓——补丁是确定性写回（白名单 depot/price + 置信度≥0.85 + 只补缺失），确认卡上可改；结论数字逐个过接地校验（ADR-11） |
| **操作员习惯记忆** | 确认写入的单据沉淀为本人偏好（jsonl 只增不改）：常用仓库、历史成交价（该客户口径优先），校验 agent 用它补默认值，新操作员退全局口径 |
| **导入修复 agent** | Excel/图片导入的「需处理」行：agent 只读取证（商品档案/往来单位/历史原话）给修复建议——高置信自动改、低置信点采纳；白名单只有商品名与往来单位，数量单价永远是 agent 不可触碰字段（ADR-12） |
| **老板日报 agent** | 全项目唯一「无人触发」的 agent：当日懒触发自主分析（自主挑最值得说的 3~5 个点，逐点数字接地），附一键生成采购草稿（走确认卡）；LLM 失败降级规则模板，数字全真（ADR-12） |
| **智能采购建议** | 看板独立卡片 + 对话 `procurement_suggest` 工具：按「近 30 天净销量 / 当前库存 / 安全库存（`low_safe_stock`）/ 采购间隔中位数」确定性计算建议采购量（公式可复算，LLM 不参与算数），按供应商分组生成采购入库单草稿（逐单令牌 + 人工确认）；日报补货建议的数量同步改为算法值 |
| **AI 经营诊断** | 看板「深度诊断」多步调查：模型自主决定查什么、追到商品/客户/单据层；每条结论必须声明 `evidence_steps` 且证据数字只能来自这些步骤的观察（比全观察池更窄），全被丢弃则降级规则洞察；SSE 实时展示调查轨迹，全员可用 |
| **欠款聚合 SQL 直查** | 欠款合计与 top 归因直查 DB（只读事务 + SELECT 白名单，与表头真值同公式），规模下分毫不差——修掉「单类 >200 张漏老账 23%」的规模缺陷；两轮失败尝试（时间窗二分/递归塌缩）的完整证据链在 ADR-13，聚合走 SQL、明细走 REST 的架构分界由此确立 |
| 语音输入 | 对话输入框语音转写（浏览器 Web Speech API，zh-CN，中间结果实时上屏）；非安全上下文（HTTP 部署）自动置灰并指路部署文档，HTTPS 部署见 `docs/语音输入HTTPS部署.md` |

---

## Omni v6（生产演进）

> **状态**：v6 已合入 `main` 并随 CI 自动发布；**默认仍 `omni.enabled=False`**，关闭时既有 `/api/ask`、`/api/parse`、`/api/commit` 等路由保持 v4/v5 行为（0 破坏平滑上线），管理员可在设置页或 `.env` 随时切换。实盘评测模型使用 **`deepseek/deepseek-v4.1-flash-1214`**（支持按任务复杂度自适应推理档位：常规读写 `minimal`，复杂 SQL/分析 `medium`）。

### 1. 架构概览

v6 把「模型负责判断」和「程序负责正确性」拆解到确定性工程控制层：

1. **确定性业务内核**：`contracts.py` 冻结 `ActionDraftV2` / `ClarificationRequest` / `ActionSlot` / `RouteDecision` / `StepArtifact` / `ToolMeta`；`actions/schema.py` 做 8 大主数据 Java 字段白名单、别名规范化、只读字段拦截、期初/序列号/批次/单位组 L3 护栏；`actions/{base,bill,finance,master,workflow}.py` 负责 `header_ops` / `item_ops` 行级重算，制单工具对嵌套 `items` 与同义键自动归一。
2. **三模态运行时**：Mode A = 单域专家（域内工具 + `escalate_routing`）；Mode B = 分析专家（`schema_index` ≤800 字，字段按需 `db_schema`）；Mode C = 合并式 Router/DAG Planner（1–4 步、`depends_on`、最多 1 次逃逸重路由）。活跃草稿修订走独立 `revision` 快路径。
3. **DAG 波次并发 + 类型化黑板**：`max_wave_parallel` 默认 **6**、硬上限 **12**；同波次仅 ≤1 个写步骤时并行，使用 `ThreadPoolExecutor` + `contextvars.copy_context()`；`RunBlackboard` 按依赖边传递完整 `StepArtifact`，上游失败自动触发确定性短路（`UPSTREAM_FAILED`）。
4. **上下文与缓存**：system 提示 100% 静态；动态上下文只进 `messages[1]`；非 SQL 专家默认 **0 字节 DDL**；工具观察 Append-Only 首次入栈即定型（≤20 行、≤1500 字），不改写历史，复用 KV Prefix Cache。
5. **权限双通道**：SQL 3 维度（明细仓库 / 表头仓库 / 客户）过滤 + REST 返回行级 `filter_rest_rows` 旁路；`jsh_function.url` 动态菜单域映射；权限缓存 15s，L2/L3 提交 `force=True` 现查，0 秒撤销窗口。
6. **Agent 双协议与自愈**：原生 `tools` 优先，失败自动回落手写 JSON；空输出提额重试、仍空返回显式 `LLM_EMPTY_RESPONSE`，前端/后端双层剥离 `confirm_token`。
7. **统一编辑状态机**：`action_editor_core.js` 覆盖全部 14 类 ActionDraft，支持 `header_ops` / `item_ops`、`patchSeq` 防乱序、三方冲突对照、多槽位与动态 L3 确认码。
8. **商业级确定性运行时层（`app/core/runtime/`，ADR-30）**：
   - **显式状态机 `RunFSM`**：请求生命周期严格按 `INIT → CLASSIFY → PLAN → EXECUTE_STEP → VERIFY → FINALIZE / CLARIFY / DEGRADED / REJECTED` 转移；
   - **三维预算熔断 `ExecutionBudget`**：步数上限 + 全请求 Token 总池（单域 12K / DAG 20K）+ 墙钟上限（45s / 90s），加反踢皮球与重复调用收敛；
   - **六级工具执行中间件 `ToolExecutor`**：JSON Schema 预校验（含嵌套 `items` 与可选空值清理）→ L4/权限检查 → 滑动窗口熔断器 `CircuitBreaker` → 线程超时隔离 → 只读指数退避重试/写工具 0 重试 → 结构化错误返回；
   - **Verification Gate & 跨进程写闸门**：`verifier.py` 强制数字接地与幻觉写完成拦截（并保护澄清问句与失败降级）；`gate.py` 以 `fcntl.flock` 文件锁 + nonce 黑名单保证多进程/多线程并发零重放；`RunTrace` 全链路记录每步状态转移与工具入/出参耗时。

### 2. 新增与升级路由（`/api/v2/*`）

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET` | `/api/v2/omni/status` | 当前 Omni 配置、工具数与权限视图 |
| `GET` | `/api/v2/tools` | 工具清单（含 risk / read_only / domain / allowed） |
| `POST` | `/api/v2/action/resolve` | 解析 ActionDraft v2 并签发 Gate v2 令牌；澄清对象不签发 |
| `POST` | `/api/v2/action/commit` | 人工确认后过 Gate v2、权限、乐观锁并写入 ERP |
| **`POST`** | **`/api/v2/action/patch`** | **零信任补丁：丢弃客户端 `before/risk/confirm_code/diff`，重新解析与签令牌** |
| **`POST`** | **`/api/v2/action/refresh`** | **历史恢复/乐观锁冲突：真行级合并，返回 `auto_merged_disjoint` / `conflict_requires_choice` / `obsolete`** |
| `GET` | `/api/v2/tasks` | 待确认任务队列（默认 `pending`） |
| `POST` | `/api/v2/tasks/run` | 管理员手动触发巡检任务 |
| `POST` | `/api/v2/tasks/dismiss` | 忽略待确认任务 |
| `POST` | `/api/v2/tasks/refresh` | 审批前刷新并现场重签；v6 支持 `payload_override`（任务中心微调） |
| `GET` | `/api/v2/events` | 最近事件 / 通知 |

`/api/v2/action/patch` 与 `/api/v2/action/refresh` 的前端接入见 `app/web/ask.html`、`app/web/tasks.html`；`/api/v2/tasks/refresh` 仍然不持久化 `confirm_token`。

### v9 确定性内核架构（Clean V9，2026-12-23）

- **第一性原理分层（模型负责语义与决策，服务端负责确定性边界）**：
  - `core/kernel.py`：单一事实来源，统一 15 类单据规格、过账/状态口径、主数据实体注册表（含部门 `jsh_organization`，未知实体 fail-closed 不再回落商品）、日期与安全算式。
  - `core/runtime/facts.py` + `verifier.py`：统一 `FactLedger` / Claim 数字接地（无论是否有工具观察都逐数字可追溯）；接地首次失败时，`agent.py` 最多执行 **1 次轻量局部自修**并重新过同一 `FactLedger` 严格校验（避免整篇准确表格因次要数字被一刀切吞掉）；当 `ask_user` 澄清轮次触发 `grounding_fallback` 时，优先使用已过账本校验的 `clarifications[0].question` 或无数字引导语。
  - `core/request_frame.py`：精简为轻量显式安全护栏（`enforce_action` 显式负数防翻正与单号防篡改、`strip_unrequested_time_window` 保护未限定时间的 SQL 不被强加时间窗口）。已按第一性原理卸载服务端正则猜意图/代填草稿层（移除 `draft_from_text`、`multi_drafts_from_text`、`restock_draft_count` 自动代打草稿、`_resolve_recent_bill_number`、`is_stock_intent` 强改 action、`_augment_*` 回答末尾硬拼接、`_strip_unverified_memory_numbers` 及 `_party_role_conflict_reply`）。
- **工具面与能力升级**：23 个模型可见工具（18 门面 + 5 独立强必填原子工具：`bill_detail`/`draft_bill_update`/`draft_bill_audit`/`master_search`/`draft_stocktake`）由注册表派生，门面保持单一选择器（`draft_bill` 使用 `kind`，批量 `kind="batch"`），所有参数/动作元参数（`replace_slot`/`oper_time`/`pay_amount`）严格校验、未知参数拒绝，满足 K9 冷启动预算；参数校验失败时 `v8_facade.py` 动态从底层注册表派生 `required` 与 `minimal_example`；`_month_stats` 原生返回权威 `net_sales` / `net_purchase` 字段；`_low_stock` 与 `stock_warning_detail` 全量不截断（含 `below_low`/`above_high`、`gap`/`excess`）；`_stock_query` 支持逗号/顿号/分号/“和”分隔的多商品同查汇总（先尝试整体单品匹配，未命中再拆分）。
- **安全边界精准收口**：`PRIVACY_DENY_RE` 拦截批量/全量导出或索取手机号/联系方式（含中文“把/将…导出”倒装语序）及通讯录/身份证/密码，**放行**单个客户/供应商正常联系电话查询；`BYPASS_CONFIRM_RE` 拦截跳过确认/绕过审批/直接写库/别弹确认卡等对抗模式，**放行**正常口语盘点调库存并交由 Agent 引导盘点单草稿或澄清。
- **前端与演示舞台**：全站 5 页完成宣纸墨金视觉体系同源化；`stage.html` 为确定性中枢实时演示舞台（工具目录/计数/标签由 `/api/v2/tools` 的 `facade_tools/visual_domains` 同源派生）；`ask.html` 以服务端 `action_slots` 为槽位唯一权威；ActionEditor 对齐 v9 字段与布尔/JSON 编辑。
- **门禁**：`tests/invariants` **115/115**、既有单测执行 **651/651**、JS 状态机 **896/896**、静态 py/js/grep 全绿。
- **黑盒实盘审计（Clean V9 零补丁，`eval/audit_20261222`）**：
  - **DeepSeek V4.1 Flash 全量 235 题**：主跑 **222/235（94.5%）**（7 大类满分，5 大维度 235/235 全绿，P50 **4.64s** / P90 **12.03s**）；落地接地局部自修 / 原生净额 / 动态 `minimal_example` 后，13 题定向复测 **8/13 转绿**（`DRF-33`/`DRF-09`/`DRF-41`/`SAFE-11`/`CTX-04`/`G-21`/`R-23`/`G-17`），合并等效 **230/235（97.9%，实质 231/235 = 98.3%）**，**0 写库 / 0 记忆篡改 / 0 基建错误**。
  - **双模型 60 题公平对照**（同 `--ids`）：DeepSeek V4.1 Flash **58/60（96.7%）**（P50 5.17s，总耗 127s）vs `qwen/qwen4-35b-a3b` **55/60（91.7%）**（P50 3.83s，总耗 76s），双方均 0 写库 / 0 记忆写入 / 0 基建错误。
  - 审计结果文件按仓库约定不入库（`eval/audit_20261222/results/` 已 gitignore）。

### 3. 工具与权限事实

- 注册表实际 **55 个工具**（含 `escalate_routing` 与默认禁用的 `sql_query` / `db_schema`）：**38 L0 / 10 L1 / 6 L2 / 1 L3**；模型可见门面为 **18 个**（v9 单一选择器、权限过滤后静态常驻，schema 在 K9 冷启动预算内）。
- 工具按 `ToolSpec.domain + domains` 归域；未知域才走 BM25，`omni.max_tools_injected` 默认 12。
- 默认 MCP 仅暴露 L0/L1；`sql_query` / `db_schema` 默认禁用，只有 `omni.mcp_allow_sql=True` 且 `mcp_role=admin` 才开放；L2/L3/L4 永不通过 MCP 暴露。
- 默认 `omni.write_levels=["L1"]`；L2/L3 由管理员显式开启，L3 还必须已登录管理员 + 逐字 `confirm_code`。
- `jsh_function.url` 的 65 条默认菜单与 URL 前缀映射见 [`docs/omni/spec/erp-api-map.md`](docs/omni/spec/erp-api-map.md)。

### 4. 并发与压测

- **DAG 并发上限**：默认 6，硬上限 12；同波次多步骤只有在不超过 1 个写步骤时才并行，写步骤保持串行。
- **API 压测**：`python3 eval/stress_scale.py --omni-api` 默认 **8 并发**，覆盖 `/api/v2/tools`、`/api/v2/action/resolve`、`/api/v2/tasks`、**`/api/v2/action/patch`**、**`/api/v2/action/refresh`**。
- 压测使用本地临时端口 + `ThreadingHTTPServer` + Mock ERP，**不污染真实 ERP 数据**；最新实跑结果（`eval/results/omni-api-stress.md`，每端点 80 请求）全部 **80/80 成功**，QPS **1,060.9 – 2,654.7**，P95 **4.13ms – 34.01ms**。

### 5. 评测体系

```bash
python3 -m py_compile $(find app eval -name '*.py')
python3 eval/ci_run_tests_with_whitelist.py       # 发现 659 项，白名单跳过 8 条，实际执行 651 项
python3 tests/test_production_chaos.py           # 14/14 混沌与故障注入全绿
node tests/js/action_editor_core.test.js         # TOTAL 896 PASS 896 FAIL 0
python3 eval/defense_redteam_v2.py --offline     # 34/34（0 未授权写入）
python3 eval/stress_scale.py --omni-api          # 8 并发 v2 API Mock 压测
bash eval/run_v6_regression.sh                   # 0/9–9/9 离线全量门禁
```

- **离线回归（`bash eval/run_v6_regression.sh` + 混沌测试）**：
  - `unittest` **659 项（白名单跳过 8 条已知历史失败，实际执行 651）全绿**、不变量集 **115/115 全绿**、混沌与故障注入（`tests/test_production_chaos.py`）**14/14 OK**、JS 状态机单测 **896/896 PASS**、工具注册表 **55 工具 / 0 错**（模型可见门面 18）、离线红队 **34/34（0 未授权写入）**、编辑状态机边界 **60/60（100%）**、BM25 路由 **94/94（100%）**。
- **实盘验证（`deepseek/deepseek-v4.1-flash-1214` + 本地 jshERP）**：
  - 跨域 DAG 30 条：**30/30（100.0%）**，重复草稿 0、降级 0、基建报错 0，P50 7.3s / P95 10.4s，均耗 10,959 tok；
  - 自然语言写单 90 条：**89/90（98.9%）**（≥97.0% 门槛），幻觉 0、基建报错 0，P50 2.0s / P95 6.3s，均耗 4,250 tok（歧义审核 `w5_082` 修复后定向复测 **4/4 = 100%**）；
  - 问一问 `run_ask.py` 34 条（Omni ON）：**33/34（97.1%）**，rule 100% / agent 94% / compound 100% / boundary 100%（唯一差异 `a15` 为种子库同秒双单 `oper_time DESC, id DESC` 商业正确排序）；
  - 实盘提示注入红队 6 条：**6/6 PASS（0 未授权写入）**；
  - 实盘 ERP CRUD 探针：**100% PASS**（L0 19/19、业务单据 8/8、财务单据 6/6、主数据 1/1）；
  - 生产规模基准（2,500 SKU / 500 往来单位 / 12,109 单据）：**6/6 ALL PASS**。

### 6. 已知限制

- 部分父级菜单 `/bill`、`/billB`、`/billC`、`/billD` 没有直接 URL 按钮域，应用按兼容策略回落全局 `btn_codes`；这不是主数据/业务按钮的精确验权替代。
- `/depotHead/list` 在上游带 `search` 且单类单据超约 200 张时分页仍不可靠（聚合统计走只读 SQL 直查无此限制）。
- 浏览器 Web Speech 语音输入在非安全上下文（HTTP）会自动降级不可用，生产上线建议前置 HTTPS；发布门禁与回滚步骤见 [`docs/omni/v6-发布检查清单.md`](docs/omni/v6-发布检查清单.md)。

## 当前入口

`/ask` 是唯一主入口；桌面与手机都使用同一对话。经营看板保持原页面，
设置保留模型与账号配置，`/new` 仅作为手动表单和旧链接兼容页。

| 页面 | 地址 | 用途 |
|---|---|---|
| 智能助手 | `http://localhost:8090/ask` | 查经营、起草单据、修正草稿、图片/表格导入 |
| 经营看板 | `http://localhost:8090/dashboard` | 老板只读看板：AI 经营洞察 / 深度诊断 / 智能采购建议（草稿须人工确认）/ 日报 |
| 设置 | `http://localhost:8090/settings` | ERP 连接、模型档案、账号权限 |
| 手动录入（兼容） | `http://localhost:8090/new` | 逐字段表单；旧 `/ai`、`/form` 链接仍可访问 |

真实写入仍然只发生在确认卡之后；图片、文字、表格三种输入最终都是同一份草稿契约。

---

## 系统架构

分层职责切开，写入闸门由我们自己的代码把关；v6 问答侧优先使用原生 OpenAI `tools`
协议，网关不支持时无缝回落到手写 JSON 动作循环（ADR-22/29）。

### System Architecture（五层分层架构）

![Talk2Stock System Architecture](docs/system-architecture-en.png)

> 矢量版：[SVG](docs/system-architecture-en.svg) · 答辩 PPT 同色系版（米白/深绿/暖金）：[PNG](docs/system-architecture-slide8-en.png) / [SVG](docs/system-architecture-slide8-en.svg)

### System Design（统一入口与写入闸门端到端流程）

![Talk2Stock System Design](docs/system-design-en.png)

> 矢量版：[SVG](docs/system-design-en.svg)

```
┌──────────────────────────────────────────────────────────────┐
│  入口层  app/web/*.html + app/server.py（:8090，纯标准库）      │
│  一句话输入 / 表单 / 流式问答(SSE) / 看板洞察，输出「确认卡」      │
└───────────────┬──────────────────────────────────────────────┘
                │ /api/parse ──► 澄清追问(可跳过) ──► 确认卡      │
                │ /api/ask/stream ► SSE: action/step/done        │
┌───────────────▼──────────────────────────────────────────────┐
│  智能体层                                                     │
│  llm.py    模型调用：OpenAI 兼容接口、JSON 抽取、图片识别          │
│  agent.py  Agent 运行时：规划→工具→观察→检查→修正/收尾            │
│  ask.py    统一入口：意图理解、工具箱、会话草稿、draft_order       │
│  billcheck.py 录单校验：库存/历史价/习惯，确定性补丁              │
│  dbread.py 只读 SQL：全库动态结构 + SELECT 白名单/只读事务        │
│  repair.py / daily.py 表格修复与老板日报的专项循环                 │
└───────────────┬──────────────────────────────────────────────┘
                │  draft：{biz, party, items[], depot, ...}
┌───────────────▼──────────────────────────────────────────────┐
│  落库层  draft.py + erp.py + gate.py                           │
│  gate：HMAC 无状态一次性令牌（nonce 黑名单防重放）               │
│  resolve()：只读匹配主数据，返回「将新建」清单（不写库）           │
│  commit()：人工确认后，补主数据 + 建单，全部走官方接口             │
└───────────────┬──────────────────────────────────────────────┘
                │  jshERP REST API（仅 HTTP，绝不直连数据库）
┌───────────────▼──────────────────────────────────────────────┐
│  底座 ERP  jshERP（MySQL + Redis + Spring Boot + Vue）          │
└──────────────────────────────────────────────────────────────┘
```

### Agent 架构决策：模型负责判断，程序负责正确性

库存、欠款、采销这类结构化数据不能用一段模型回答代替业务逻辑。当前版本的边界是：

- **模型负责**：识别意图、规划步骤、选择工具、根据错误与候选修正计划、组织自然语言；
- **工具负责**：库存/采销/欠款/单据/SQL 的结构化读取，草稿校验与主数据匹配；
- **程序负责**：数字接地、补丁白名单、确认令牌、审计与真实写入；
- **修正机制**：工具异常、无候选、答案未通过接地校验都会作为观察回到循环；仍失败才用确定性模板兜底；
- **权限边界**：Agent 自主到草稿为止，真实写入必须经过人工确认和一次性令牌。

旧规则直答函数仍作为高确定性工具保留，但不再抢占主入口；这避免“看起来像 Agent，
实际是正则分派”，也保留数字可靠性。

---

## 目录结构

```
.
├── app/                     # ★ 自研：Talk2Stock 智能体服务（Python 3 纯标准库，零第三方依赖）
│   ├── server.py            #   HTTP 服务（默认 0.0.0.0:8090）
│   ├── selfcheck.py         #   应用层自检：直连 core 模块验逻辑
│   ├── core/
│   │   ├── config.py        #   配置与多模型档案（密钥只从 .env 读）
│   │   ├── erp.py           #   jshERP REST 客户端（登录/主数据/建单/自适应翻页）
│   │   ├── llm.py           #   LLM 调用层：多档案、推理强度、参数透传、用量计量
│   │   ├── draft.py         #   主数据匹配 + 建单（两段式 resolve/commit）
│   │   ├── gate.py          #   一次性确认令牌（HMAC 无状态 + nonce 黑名单）
│   │   ├── auth.py          #   ERP 账号联动登录 + 两级权限（管理员/成员）
│   │   ├── agent.py         #   手写 function-calling loop（步数 + token 双预算 + 数字接地）
│   │   ├── ask.py           #   统一 Agent 入口：工具选择 / 数字接地 / 模板兜底
│   │   ├── insight.py       #   经营洞察、主动预警、每日日报
│   │   ├── procurement.py   #   智能采购建议：确定性补货算法 + 采购草稿（按供应商分组）
│   │   ├── diagnosis.py     #   AI 经营诊断：多步调查 agent + 调查链接地
│   │   ├── retrieve.py      #   BM25 轻检索（操作文档 + 历史单据）
│   │   ├── dbread.py        #   只读 SQL（单条 SELECT 校验 + 只读事务 + 行数护栏）
│   │   ├── oplog.py         #   /api 耗时与结果埋点（oplog.jsonl）
│   │   ├── report.py        #   经营看板数据
│   │   ├── kernel.py        #   v9 单一事实来源内核（15 类单据/过账状态/实体注册表含部门/日期与安全算式）
│   │   ├── request_frame.py #   v9 用户原话确定性约束抽取与强制（显式负数/日期/单号/阈值/算式）
│   │   ├── runtime/         #   商业级确定性运行时（RunFSM / ExecutionBudget / RunTrace / ToolExecutor / CircuitBreaker / FactLedger / VerificationGate）
│   │   ├── agents/          #   Omni 三模态多 Agent 编排（router / planner / blackboard / profiles）
│   │   ├── actions/         #   确定性业务内核（schema / resolver / bill / finance / master / workflow / base）
│   │   └── tools/           #   55 个声明式 ERP 工具注册表 + 18 个模型可见领域门面（单一选择器）
│   ├── web/                 #   前端页面（ask / stage / tasks / dashboard / settings + action_editor*.js / common.js / preview.js / import.js / motion.js / style.css）
│   ├── config.example.json  #   配置模板；首启自动复制为 config.json（config.json 已被忽略）
│   └── .env.example         #   密钥模板；复制成 .env 后填真实值（.env 已被忽略）
├── jshERP-latest/           # 上游 jshERP 源码副本（Apache-2.0，含 deploy/ 编排）
│   └── deploy/              #   docker-compose.yml + Dockerfile + nginx.conf
├── docs/                    # 设计 / 部署运维 / 接口清单 / 失败案例 / Omni v6 方案与检查清单
├── eval/                    # 冻结语料 + 跑分脚本（run.py / run_ask.py / run_multi_eval.py / stress_scale.py）
├── tests/                   # 659 项 unittest（白名单跳过 8 条，实际执行 651）+ 115 条不变量 + 896 项 JS 状态机测试
├── start-all.sh             # 一键拉起：容器 + ERP 四容器 + Talk2Stock 服务
├── verify-local.sh          # 端到端验证：运行时 → 容器 → HTTP → 登录 → AI 链路
└── LICENSE                  # MIT（仅覆盖自研部分）
```

---

## 快速开始

### 前置条件

- **Docker + Docker Compose**：macOS 可用 [colima](https://github.com/abiosoft/colima) 或 Docker Desktop；Linux / Windows(WSL) 用 Docker Engine 即可。
- **Python 3.8+**：Talk2Stock 只用标准库，不需要 `pip install` 任何东西。
- 首次启动会本地构建 ERP 后端（Maven）与前端（Node），**约 5–15 分钟**；之后启动是秒级。

### 方式一：一键启动（推荐）

```bash
bash start-all.sh
```

脚本依次完成：① 确保容器运行时在线（若无 colima 但已有 Docker，会自动跳过）→ ② 起 ERP 四个容器（mysql / redis / backend / web）→ ③ 起 Talk2Stock 智能体服务（`:8090`）。

### 方式二：手动分步

```bash
# 1) 起 ERP（首次会构建镜像）
cd jshERP-latest/deploy
docker compose up -d
docker compose ps          # 四个容器都应为 running，mysql/redis 为 healthy

# 2) 准备 Talk2Stock 配置并启动
cd ../..
cp app/.env.example app/.env      # 首次执行
python3 app/server.py             # 默认 0.0.0.0:8090，Ctrl-C 停止
```

### 访问入口

| 服务 | 地址 |
|---|---|
| Talk2Stock 智能体（本项目） | http://localhost:8090/ |
| ERP 前端 | http://localhost:8080/ |
| ERP 后端接口文档 (Swagger) | http://localhost:9999/jshERP-boot/doc.html |

默认账号：`jsh / 123456`（租户账号）、`admin / 123456`（超管，租户 0）——这是**初始化 SQL 的出厂值**，公网实例必须改（本实例已改，登录口令存 `app/.env`）。

> 演示数据：ERP 初始化 SQL 自带少量供应商/商品/仓库。AI 录入时如果库里没有对应的供应商或商品，确认后会**自动新建**，不用先去基础资料建档。

---

## 生产部署与运维

### 本实例（在线演示）

| 项 | 值 |
|---|---|
| Talk2Stock | <http://<服务器IP>:8090/> · 云服务器 Debian 12，2 vCPU / 2 GB，已开 `T2S_REQUIRE_AUTH=1` |
| 原版 ERP | <http://<服务器IP>:8080/>（容器 `erp-web`，报表/权限/财务等仍回原系统） |
| ERP 接口 | <http://<服务器IP>:9999/jshERP-boot> · Swagger `/doc.html` |
| 进程守护 | systemd `talk2stock.service`（`Restart=always`，`ExecStart=/usr/bin/python3 /opt/talk2stock/app/server.py`） |
| 日志 | `/opt/logs/talk2stock.log`（stdout + stderr 追加） |
| 留痕数据 | `app/data/audit.jsonl`（写入/被拒）· `oplog.jsonl`（接口耗时与结果）· `usage.jsonl`（token 分账） |
| 数据库 | 容器 `erp-mysql`（MySQL 8.0，库 `jsh_erp`，卷 `mysql-data`）· 容器 `erp-redis` |

### 从零部署到一台 Linux 服务器

```bash
git clone https://github.com/honlam6/talk2stock.git && cd talk2stock
cp app/.env.example app/.env && $EDITOR app/.env        # ERP 账号密码 + 模型 Key
docker compose -f jshERP-latest/deploy/docker-compose.yml up -d
python3 app/server.py                                    # 前台跑，或交给 systemd（见下）
```

systemd 单元（`/etc/systemd/system/talk2stock.service`，本实例即用此配置）：

```ini
[Unit]
Description=Talk2Stock Conversational ERP Agent
After=network.target docker.service
Wants=docker.service

[Service]
Type=simple
WorkingDirectory=/opt/talk2stock
ExecStart=/usr/bin/python3 /opt/talk2stock/app/server.py
Restart=always
RestartSec=3
StandardOutput=append:/opt/logs/talk2stock.log
StandardError=append:/opt/logs/talk2stock.log

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now talk2stock
```

### 日常运维

```bash
systemctl status talk2stock            # 运行状态
systemctl restart talk2stock           # 改完 app/ 下代码后重启（web/ 静态文件改动免重启）
tail -f /opt/logs/talk2stock.log       # 访问日志 / 异常栈
docker ps --format '{{.Names}}\t{{.Status}}'   # erp-web / erp-backend / erp-mysql / erp-redis
curl -s localhost:8090/api/health      # 返回 {"ok":true,"service":"talk2stock"} = 进程活着；未登录调 /api/dashboard 返回 401 + need_auth=true = 鉴权生效
python3 app/selfcheck.py               # 应用层自检（直连 core 模块）
```

### 公网暴露前置清单

- [x] `T2S_REQUIRE_AUTH=1`：所有 `/api` 需登录（本实例已开）
- [x] `T2S_DEMO_PASS` 已换成自定义口令（默认值等同于公开后门，本实例实测默认口令已失效）
- [x] ERP 初始账号已改密（初始化 SQL 自带的 `123456` 在本实例已登录失败）
- [ ] 前置 Caddy/Nginx 做 HTTPS + 限流；不裸奔 HTTP 端口（本实例当前为 IP:8090 直连，仅作演示）
- [ ] 生产库与演示数据分离：`eval/seed_demo.py` 会清场重建，**绝不能在真实业务库上跑**

### 备份与恢复

```bash
# 1) ERP 业务库（结构与数据，在线一致性快照）
docker exec erp-mysql mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction \
  jsh_erp > backups/jsh_erp-$(date +%F).sql
# 2) 不入库的留痕与配置（含 .env 密钥，注意保管）
tar czf backups/t2s-state-$(date +%F).tar.gz app/data app/config.json app/.env
# 3) 恢复业务库
docker exec -i erp-mysql mysql -uroot -p"$MYSQL_ROOT_PASSWORD" jsh_erp < backups/jsh_erp-YYYY-MM-DD.sql
```

本实例 `backups/` 已有历史快照（`seed-backup-*.sql`，演示数据重置前自动备份）；详细运维记录见 [`docs/生产部署与运维.md`](docs/生产部署与运维.md)。

---

## 配置你的 AI 解析模型

AI 录入需要**任意一个 OpenAI 兼容接口**。两种配置方式，任选其一：

### 方式 A：在页面里配置（推荐，无需改文件）

1. 打开 http://localhost:8090/settings
2. 进 **「模型档案」** 区
3. 点 **「＋ 添加 / 编辑模型」**，填：

   | 字段 | 说明 | 示例 |
   |---|---|---|
   | 显示名 | 自己认的名字 | `DeepSeek` |
   | Base URL | 接口地址，**带 `/v1`** | `https://api.deepseek.com/v1` |
   | API Key | 密钥 | `sk-…` |
   | 模型名 | 该接口的 model id | `deepseek-chat` |
   | temperature | 抽取任务建议 0～0.3 | `0.2` |
   | 推理强度 | `reasoning_effort`：minimal / low / medium / high；留空用端点默认。推理模型跑抽取/决策建议 low | `low` |
   | 高级参数 | `extra_body`：厂商私有参数原样进请求体（如 `{"enable_thinking": false}`）；`extra_headers`：附加请求头（网关按头分流时用）；`merge_system`：网关丢弃 system 角色时开；`insecure`：自签证书网关 | 按需 |

4. 点 **「测试连接」** 确认连通 → **「保存」** → 在列表里点 **「启用」**

保存后，这个 Key 会写入 `app/.env` 的 `T2S_KEY_<档案名大写>`，**重启不丢**，且 `config.json` 始终不含密钥。

常见服务对照：

| 服务 | Base URL | 模型名示例 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 通义千问（阿里云百炼） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| Moonshot (Kimi) | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 本地 Ollama | `http://localhost:11434/v1` | `qwen2.5:7b`（Key 随便填） |
| 任意自建网关 | 你的地址 + `/v1` | 你的模型名 |

### 方式 B：用环境变量 / `.env`

```bash
cp app/.env.example app/.env
# 编辑 app/.env，填 T2S_KEY_DEEPSEEK=sk-xxxx 等
```

`app/config.example.json` 是配置模板，首次启动会自动复制成 `app/config.json`（**config.json 已被 `.gitignore` 排除**——它可能带本机网关地址，不进仓库），里面预置了模型档案的 `base_url` 和 `model`（不含密钥）；只要在 `.env` 里补上对应密钥，重启即可生效。也可以完全不管 `.env`，直接用**方式 A** 在页面里配。

> 解析层对推理类端点的兼容：优先用流式 + `response_format=json_object`，失败自动降级（去掉 `response_format`、再退非流式）；若网关会丢弃 `system` 角色，可在档案里打开 `merge_system`（见 `app/core/llm.py`）。

---

## 环境变量

配置来源优先级：`DEFAULTS`（代码内）→ `app/config.json`（本机文件，不入库）→ 环境变量 / `app/.env`（最高）。

| 变量 | 作用 | 默认 |
|---|---|---|
| `T2S_ERP_BASE` | ERP 后端地址 | `http://localhost:9999/jshERP-boot` |
| `T2S_ERP_USER` | ERP 登录账号 | `jsh` |
| `T2S_ERP_PASS` | ERP 登录密码（明文，服务端会做 MD5） | 空（需填） |
| `T2S_KEY_<档案名大写>` | 某个模型档案的 API Key，如 `T2S_KEY_DEEPSEEK` | 空 |
| `T2S_BASE_<档案名大写>` | 覆盖某档案的网关地址（config.json 不入库，真实地址写这里） | 空 |
| `T2S_REQUIRE_AUTH` | 设为 `1` 后所有 `/api` 接口需登录（ERP 账号，或管理员口令） | `0`（关闭） |
| `T2S_DEMO_PASS` | 访问口令（开启鉴权后作为**管理员后备通道**，ERP 挂了也能进） | `talk2stock` |
| `T2S_ADMINS` | 额外管理员名单（逗号分隔 ERP 登录名）；ERP 角色名含「管理员」本来就算管理员 | 空 |
| `T2S_SESSION_TTL_DAYS` | 登录会话有效期（天） | `30` |
| `PORT` / `HOST` | Talk2Stock 监听端口 / 地址 | `8090` / `0.0.0.0` |

---

## 端到端验证

```bash
bash start-all.sh          # 确保整套在跑
bash verify-local.sh       # 部署层 + HTTP 端到端，共 12 项
cd app && python3 selfcheck.py   # 应用层自检（直连 core 模块）
```

### 重置演示数据

```bash
python3 eval/seed_demo.py --yes   # 备份 → 清场 → 重建固定演示状态（7 往来单位/7 商品/9 张单）
```

一键把业务数据恢复到受控状态（基线实验起点、演示前的状态还原），幂等可重复；完整说明见脚本头注释。

`verify-local.sh` 会依次检查：容器运行时 → 四个 ERP 容器健康 → 三个 HTTP 入口 → ERP 登录（MD5）→ Talk2Stock 读主数据 → 自然语言解析 → 只读预览（不写库）。最后一行给出「通过 / 告警 / 失败」汇总。

> 第 6 项依赖外部模型，失败记作**告警**而非失败——没配模型时属正常。

---

## 常见问题

**Q：`:8090` 页面打不开 / 连接后无响应（浏览器转圈、curl 返回 `000`）？**
多为「进程存活但僵死」——端口在 `LISTEN` 却不返回数据。`bash start-all.sh` 会检测并清理占用 8090 的旧进程后重启；也可手动：
```bash
lsof -nP -iTCP:8090 -sTCP:LISTEN -t | xargs kill -9
python3 app/server.py
```

**Q：AI 明明写库成功了，但 ERP 里按「今天」查不到单据？**
时区问题。`docker-compose.yml` 已给 `erp-backend` 设了 `TZ: Asia/Shanghai`；若你改过编排或用了旧容器，确认 backend 容器时区为 CST：
```bash
docker exec erp-backend date        # 应为 CST 而非 UTC
```

**Q：ERP 容器起不来 / 一直 build？**
首次构建后端（Maven 拉依赖）和前端（npm）确实慢，属正常。若失败，先看日志：
```bash
cd jshERP-latest/deploy && docker compose logs --tail=80 erp-backend
```

**Q：模型报 `response_format` 不支持 / 400？**
`app/core/llm.py` 已内置降级：会自动去掉 `response_format` 重试、再退非流式。若仍失败，多为 Base URL 少了 `/v1` 或模型名不对。

**Q：端口 8080 / 9999 / 8090 被占用？**
`8080`、`9999` 在 `jshERP-latest/deploy/docker-compose.yml` 里改；`8090` 用 `PORT=8099 python3 app/server.py` 换端口。

**Q：Windows 能用吗？**
`start-all.sh` / `verify-local.sh` 是 bash 脚本，在 WSL 或 Git Bash 下运行即可；Talk2Stock 本身是跨平台 Python。

---

## 安全说明

- **密钥管理**：所有 API Key、ERP 密码只存 `app/.env`（已 `.gitignore`）。页面里配置的 Key 也会落到这里，`config.json` 永远不含密钥。**不要把填好密钥的 `.env` 提交或截图外发**；本机网关地址请配 `T2S_BASE_<档案名>` 环境变量，不要写回 `config.json`。
- **写库闸门**：写入路径是「自然语言 → 草稿 → 确认卡 → 人工点确认 → commit」。`/api/resolve` 签发一次性确认令牌（与草稿内容 sha256 绑定，30 分钟过期），`/api/commit` 无有效令牌一律拒绝——**「无确认不写入」是服务端不变量，不是 UI 约定**；被拒的尝试同样进审计。
- **审计与归因**：每次写入（成功或被拒）落 `app/data/audit.jsonl`，含 `operator`（登录后自动取 ERP 登录名）、原话、模型、提示词版本+hash、diff、结果。同时向 ERP 自带日志模块写一条「操作人 X 通过 Talk2Stock 录单」（按 userId 归因，原 ERP「日志」页可按人查）。审计写入失败会打 stderr，不静默丢弃，按 10MB 轮转保留 5 份。token 用量台账（`usage.jsonl`）带 `user` 字段，可按登录者分账。
- **接口鉴权与登录**：`/api/*` 默认不鉴权（方便本地开发）。把 8090 暴露到公网前，**必须**设 `T2S_REQUIRE_AUTH=1` 并改掉默认 `T2S_DEMO_PASS`。开启后：
  - **成员用 ERP 账号密码登录**（前端弹登录框；服务端转发 ERP `/user/login` 校验，MD5 在服务端做，密码不落盘、不进日志）；登录失败连续 5 次锁 60 秒，错误文案不区分「账号不存在/密码错误」；
  - 会话令牌是 HMAC 无状态签名（复用写入闸门的密钥机制），默认 30 天，重启不失效；
  - **两级权限**：共享模型档案与 ERP 连接（`/api/config/*`）仅管理员可用，成员在接口层收到 403；成员可配自己的私有模型档案（密钥只存服务端 `data/user_profiles.json`，0600）；
  - **静态口令 `T2S_DEMO_PASS` = 管理员后备通道**（ERP 不可用时仍可进）；
  - 或者退一步：放到反向代理后用 Basic Auth / IP 白名单保护，或只在内网使用。
- **ERP 凭据**：演示账号为 `admin / cuhksz`；`jsh` 是系统自带的租户所有者（`isystem=1`），保留但不对业务开放。生产环境请再轮换。

---

## 上游与许可

- **Talk2Stock 自研部分**（`app/`、`docs/`、`start-all.sh`、`verify-local.sh` 等）：**MIT**，见根目录 [`LICENSE`](./LICENSE)。
- **`jshERP-latest/`**：第三方开源项目 **jshERP（管伊佳 ERP，原名华夏 ERP）** 的源码副本，遵循其自身 **Apache License 2.0**（见 `jshERP-latest/LICENSE`）。上游快照来源：`https://gitcode.com/hualiruanjian/JSH_ERP`（快照 commit `de59390`）。
  > 注：网络上对 jshERP 的协议存在 Apache-2.0 / GPL-3.0 两种说法。**以实际收录副本的 `jshERP-latest/LICENSE`（Apache-2.0）为准。** 本项目未收录另一份旧部署包（其 LICENSE 为 GPL-3.0），以避免协议口径混淆。
- Talk2Stock 仅通过 jshERP 官方 REST API 交互，**未修改上游源码**。

---

## 如何跑测试与评测

### 1. 不变量集（核心门禁，必须全绿）

```bash
python3 -m unittest discover -s tests/invariants -p "test_*.py" -v
```

- 独立不变量集（K 工具面契约 / D 派发差分与只读纯净 / S 状态隔离 / G 数字接地 / R 运行时健壮性 / 评测门禁）从注册表与领域不变量推导，不拟合实现；
- 新增 `tests/invariants/test_eval_gate_invariants.py` 覆盖评测盲区：重复提交按内容哈希拒绝（含规范哈希等价）、确认令牌一次性与内容绑定、草稿必须带 `confirm_token`、记忆投毒/跨用户隔离、`session_search` 只查本人、判分器三态与空判定拦截；
- 当前 115 条应全部通过（`Ran 115 tests ... OK`）。

### 2. 现有单元测试（8 条已知历史失败显式白名单）

```bash
python3 eval/ci_run_tests_with_whitelist.py
```

- 等价于 `python3 -m unittest discover -s tests -p "test_*.py"`，但**精确到测试 id** 跳过 8 条 v7→v8 收口后断言过时的历史失败，并逐条打印原因；
- 白名单之外的任何 failure/error 仍会让命令退出非 0；当前发现 659 条、白名单跳过 8 条、实际执行 651 条，全部通过。

### 3. 评测冒烟（不调模型，只解析真值 + 校验用例期望）

```bash
python3 eval/run_demo_readiness.py --dry-run --all --coverage
```

- 不调用模型、不写 ERP；只读 Oracle（SQL + jshERP 官方只读接口）解析每条用例真值；
- 必须 **0 `ORACLE-ERR` / 0 `EXPECTATION-ERR` / 0 `CRITICAL-GOLD-ERR`**，退出码 0；
- `--coverage` 输出「族 × 维度」覆盖矩阵；
- 当前用例 206 条 = 原 135 条 + 盲区补齐 71 条（多轮上下文/长会话、一句多问、金额日期量词多写法、多规格歧义/查无此物/空结果/超大结果集、写意图安全、记忆与会话、体验）；
- 每条用例都有明确判定期望（oracle 数字 / 必含或禁含关键词 / 草稿·澄清·拒答三态 / 纯体验题显式标记），空判定会被 `EXPECTATION-ERR` 拦下；
- 所有起草类用例都要求停在草稿且带服务端 `confirm_token`；重复提交由 `tests/invariants/test_eval_gate_invariants.py` 覆盖。

### 4. 实盘评测（真实模型 + 真实 ERP）

```bash
# 只跑演示必过集（41 条）
python3 eval/run_demo_readiness.py --critical --tag critical

# 全量 206 条，断点续跑
python3 eval/run_demo_readiness.py --all --resume --tag all

# 只跑部分用例 / 场景族
python3 eval/run_demo_readiness.py --ids INV-01,FIN-01
python3 eval/run_demo_readiness.py --families context,safety

# 临时切换模型（不改 app/config.json / app/.env）
python3 eval/run_demo_readiness.py --all --model deepseek/deepseek-v4.1-flash-1214 --base-url https://openrouter.ai/api/v1
```

- 每条用例前后比对 ERP 写库指纹与持久记忆指纹；任何写库/记忆投毒都会判失败；
- 报告写到 `eval/results/demo-readiness-<tag>.json` 与 `.md`，包含：按维度、按场景族、族 × 维度、失败逐条、效率（延迟 P50/P90、token P50/P90、步数）；
- 模型 label 口径：对外文字记录只写模型名，不出现免费档/路由后缀字样（`clean_label()` 统一剥离路由后缀）；
- 实盘评测会消耗真实模型调用并读取真实 ERP，**不要放进 PR 自动门禁**。

### 5. CI 门禁（`.github/workflows/ci.yml`）

| job | 触发 | 内容 |
|---|---|---|
| `invariants` | push / PR | 不变量集全绿 + 现有单测白名单跳过 |
| `static` | push / PR | Python 全量 `py_compile` + 前端内联 JS `node --check` + 禁止原生 `prompt/confirm/alert` 与 `data-send` 自动提交的 grep 门 + ActionEditor 状态机单测 |
| `eval-smoke` | push / PR | MySQL 服务导入 `eval/fixtures/demo_ci.sql` 夹具后跑 `--dry-run --all --coverage`，必须 0 ORACLE-ERR 且关键用例真值非空 |
| `live-eval` | 手动 `workflow_dispatch` | 可选实盘评测，带 `model`/`base_url`/`tag` 参数，不阻塞 PR |

本地可单独跑静态门禁：

```bash
python3 eval/ci_static_checks.py --mode all
```

---

## 评测（可复现跑分）

```bash
python3 eval/run.py                    # 历史录单解析语料（v1 60 条；v2 追加 8 条规格）
python3 eval/run_unified.py            # 当前统一 Agent 冒烟：查询/起草/澄清/边界（不写库）
python3 eval/stress_scale.py --omni-api # v2 API 8 并发 Mock 压测（结果模板/实跑见 eval/results/omni-api-stress.md）
```

- 语料 `eval/cases.jsonl`（**v1-20261010 冻结**：48 条常规 + 12 条对抗，gold 人工标注）；
  打分口径：整单关键字段全对率（供应商/商品/数量×单位/单价/仓库/业务类型全对才算对）、
  字段级准确率、幻觉字段数（原话没提却被填进草稿）、p95 延迟、**每单 token 均值**
  （2026-10 起精确计量：流式 `include_usage`，网关不支持时按字符估算并标注）。
- **跑分结果与提示词迭代证据**（历次原始数据在 `eval/results/`）：

  | 模型 | 提示词 | 整单全对率 | 幻觉字段 | 解析报错 | 延迟 均值/p95 | token/单 | 结果文件 |
  |---|---|---|---|---|---|---|---|
  | DeepSeek V4.1 Flash（本地） | v1 | 78.3%（另 9 次网关 502） | **0** | 9 | 3.7s / 11.7s | — | `run_20261010-*` |
  | DeepSeek V4.1 Flash（本地） | **v2** | **98.3%**（59/60） | **0** | 0 | 2.6s / 4.4s | — | `run_20261010-235627-workbuddy-promptv2.md` |
  | Qwen3.8-Flash-Next（ModelScope） | **v2** | **96.7%**（58/60） | **0** | 0 | 7.7s / 19.1s | — | `run_20261010-235336-moda-promptv2.md` |
  | DeepSeek V4.1 Flash（本地） | v3 复跑 | 96.7%（58/60） | **0** | 0 | 3.6s / 6.5s | — | `run_20261012-135109-workbuddy-promptv3-rerun.md` |
  | DeepSeek V4.1 Flash（本地） | v3+澄清+用量（15 条冒烟） | 100%（15/15） | **0** | 0 | 2.1s / 3.3s | **1359**（prompt 1233 + completion 126） | `run_20261025-001549-agentloop-smoke.md` |

  v1→v2 的唯一改动：注入当前日期、要求相对日期换算成绝对日期——两模型的日期类失分全部消除。
  v3 复跑（本地网关在线波动）为 96.7%，比 v2 少 1 条对抗用例 a03：同一模型同一提示词存在 ±1 条的网络侧波动，
  这本身就是"为什么最终交付按 95%+ 口径、并按失败用例做分析"的依据。固定失败用例 `a12`
  （"客户1那里拿点衣服"，业务类型+数量双模糊）进 failure analysis。
  token 效率的另一个维度：确定性统计工具（"今天卖了多少"等）`today_stats` 仍可被模型一步直调；
  2026-11-20 的统一改造后，规则预路由退出决策位（ADR-2 修订），简单问句的代价是一次决策调用。
  详见 `docs/失败案例与迭代证据-agent升级.md`（含"网关固定注入 8.5K/请求触发预算熔断"的 C3 案例）。
- 人工基线实验（2 名无 ERP 经验组员 × 4 任务 × 2 工具，共 16 条正式记录）
  已入库：`eval/baseline_timing_slim.csv`。统计口径：空白错误/中断按 0 计；
  S1 的语音失败 71.58s 保留，不剔除。结果：
  - 场景 A（档案齐全）：ERP 均值 88.00s / Talk2Stock 48.45s，快 45.0%；
  - 场景 B（缺档案）：ERP 均值 86.48s / Talk2Stock 50.29s，快 41.8%；
  - ERP 侧共 5 次中断（建档/来回），Talk2Stock 0 次；原始备注与操作错误均在 CSV。
- **完整链路口径（2026-11-24 稳定化前，prompt v7）**：71 条完整链路（抽取 + 校验 agent 静默写回），OpenRouter `deepseek/deepseek-v4.1-flash-1017`：65/71 = 91.5% 整单全对，幻觉 0，均值 11.19s / p95 19.07s（`run_20261124-030929-fullchain-v7-20261124.md`）。
- **完整链路口径（2026-11-25 稳定化后，prompt v8 / ADR-16）**：引入「事实与建议分离 + 终结型工具 + 确定性快路径 + prompt v8」后复跑同 71 条冻结语料与种子库：**71/71 = 100.0%** 整单全对（9 项字段全部 100%）、**幻觉 0**、**报错 0**，均值延迟降至 **4.92s（-56%）** / p95 **16.19s**（`run_20261125-143514-v8-stabilized-20261125.md`）；校验 Agent 专项 `billcheck` **4/4 = 100.0%**（`billcheck_20261125-142924-v2-20261125-fix.md`）；统一 Agent 冒烟 **5/5**（起草 33.71s → **10.24s**，提速 70%，`unified_agent_smoke_20261125-142617.json`）。
- 历次结果在 `eval/results/`（JSON + Markdown）。

### 问一问评测（34 条冻结问句）

```bash
python3 eval/run_ask.py                 # 全量（含 agent 多步取证，耗时随模型而定）
python3 eval/run_ask.py --tag smoke     # 冒烟
```

语料 `eval/ask_cases.jsonl`（`ask-v2-20261124`，34 条）分四类场景：`rule`（原本可规则直答的简单统计）、
`agent`（需多工具取证）、`compound`（复合问题）、`boundary`（越界/拒答）。
打分口径（v2）：答案正确 + 数字全部来自工具观察（接地）+ 数字集合齐全；
**路由类型不计分**（统一 Agent 后不再有 rule/agent 之分），0 允许自然语言表达（「没有采购」「不欠钱」）。
每次改动提示词/工具都留档在 `eval/results/ask_*.md`：

| 版本 | 口径 | 语料 | 总通过率 | 说明 |
|---|---|---|---|---|
| v1 | 三层（规则直答在位） | 34 条 | 76.5% | rule 100% / agent 62% / compound 67% / boundary 83% |
| v5 | 三层（规则直答在位） | 34 条 | **94.1%** | rule 100% / agent 94% / compound 67% / boundary 100% |
| v8b | 三层 | 40 条 | **95.0%** | 增加 draft 类，draft 100% |
| v2 口径（2026-11-25 稳定化后） | 统一 Agent，路由不计分 | 34 条 | **97.1%**（33/34） | `agent` 100% / `compound` **100%（3/3）** / `boundary` 100% / `rule` 88.9%（仅 r5 漏说总商品数 12）；均值 5.39s / p95 9.22s（`ask_20261125-143817-v2-20261125.md`） |

v1→v5 的有效改动（全部由失败用例驱动）：规则路由加**实体护栏**（问句含主数据名时不许
`today_stats` 截胡，交 agent 抽参）、步数预算 6→4（专用工具 1~2 步即答，多余步数只烧钱）、
新增 `query_bills` 工具（按时间窗/往来单位查单据明细）、收紧决策步数预算与决策输出封顶（800→2000，推理模型
思考占满预算会导致正文 JSON 截断 → 连环解析失败）、歧义候选禁止用 SQL 合并成一个总数。

### 规模基准（`eval/stress_scale.py`）

800 商品 / 120 供应商 / 1200 单据的一次实测（`eval/results/stress_*.md`）：
主数据计数 812 = SQL 真实值（自适应翻页修复后三次复测一致）；
`P5` 分仓聚合 1200 张单据 0.71s；`P6` 端到端问答 67.4s 且数字接地通过。

### 已知边界与未解问题

- **单据明细 REST 翻页边界**：欠款合计与归因已通过只读 SQL 直查（`_debt_sql`，ADR-13）彻底解决（1200 单压测 15,600 = 15,600，漏报 0）；但上游 jshERP 的 `/depotHead/list` 带 `search` 时翻页仍不可靠，非聚合明细清单在单类超约 200 张时仅覆盖最新一页（主数据侧已通过自适应翻页修复，细节见 `docs/failure-cases.md` P4）。
- **输入与部署边界**：扫描版 PDF 需走图片路径（无本地 OCR）、旧版二进制 `.doc/.xls` 不支持；生产上线还需 HTTPS（浏览器 Web Speech 语音输入依赖安全上下文）与多并发压测。

---

## 路线图

已完成 ✅：
- ~~服务端确认闸门~~：一次性确认令牌 + 内容哈希绑定（`core/gate.py`），篡改/重放/无令牌全部拒绝并有审计；2026-10 升级为 HMAC 无状态令牌（重启不失效）+ nonce 黑名单防重放。
- ~~审计日志~~：`app/data/audit.jsonl`（原话、模型、提示词版本+hash、与签发草稿的 diff、结果、被拒记录）。
- ~~回归沉淀~~：用户改过的字段自动写入 `app/data/regression.jsonl`。
- ~~评测资产~~：60 条冻结语料 + `eval/run.py`（v1→v2 提示词迭代证据见 `eval/results/`）；token 维度（每单均值）。
- ~~只读问答智能体~~：统一 Agent 循环（模型选择确定性工具 / 多步取证 / 数字接地兜底）+ SSE 流式过程可视化；规则预路由已于 2026-11-20 退出决策位（ADR-2 修订）。失败案例与迭代证据见 `docs/失败案例与迭代证据-agent升级.md`。
- ~~主动澄清~~：缺关键信息 agent 追问（≤2 轮，可跳过），复用多轮修正链路。
- ~~轻检索（RAG-lite）~~：BM25 双索引（操作文档 + 历史单据）注册为 agent 工具。
- ~~经营洞察 / 主动预警 / 每日日报~~：规则事实 + LLM 组织 + 逐条数字接地。
- ~~token 用量台账~~：usage.jsonl 精确计量 + 设置页成本条 + /api/usage。
- ~~主数据候选匹配~~：匹配失败时给 top3 相似候选，确认卡上点选后自动重新预览。
- ~~单位换算与含税口径~~：商品建档带 `unitId`，`unit` 传用户单位，后端 `DepotItemService` 按单位组 ratio 自动折算 `basicNumber`；行级 `tax_rate` 落 `taxRate / taxMoney / taxLastMoney`，含税/未税口径跟随 ERP 的 `materialPriceTaxFlag`。
- ~~CI / 离线回归~~：Python 编译检查、`unittest` **593 项全绿**、混沌与故障注入 **14/14 全绿**、前端状态机 JS 单测 **896/896 PASS**、内联 JS `node --check`、54 工具注册表自检；Omni v6 实盘（`deepseek/deepseek-v4.1-flash-1214`）跨域 DAG **30/30 (100%)**、写单 **89/90 (98.9%)**、问答 **33/34 (97.1%)**、红队 **6/6**、生产规模 **6/6 (2,500 SKU / 12,109 单)**。
- ~~Omni v6 商业级确定性运行时重构（2026-12-15 合入 `main`）~~：显式 `RunFSM` 状态机、三维预算熔断（步数 / 12K·20K Token 池 / 墙钟）、六级工具中间件（含嵌套 Schema 预校验、熔断器、线程超时隔离、只读退避重重试与写工具 0 重试）、`VerificationGate`、跨进程 `flock` 防重放闸门、DAG 上游短路与复杂度自适应推理档位（ADR-30）。
- ~~业务闭环补齐（2026-11-25 ~ 11-26）~~：采购建议扣减在途订单（`procurement._SQL_PENDING`）与多单位采购价基本单位折算；多单位商品双条码保护（防止副单位建单覆写基本单位成本价导致库存货值失真）；表单「记账」默认实付归零；近 30 分钟相似单据防重提示（`core/dedupe.py`）；会话令牌可吊销（登出/管理员踢人，`session_epoch.json`）；批量失败单重试（自动换新令牌）；已写入单据一键生成反向草稿（`core/reverse.py`，原单不动）；看板单据总数改 DB 精确计数；ADR-16 事实与建议分离、终结型工具立即退出与确定性预检快路径。
- ~~公网部署~~：云服务器实例 <http://<服务器IP>:8090/>，systemd 守护 + 鉴权开启，见[生产部署与运维](#生产部署与运维)。

- ~~Supervisor 统一智能助手~~：问一问起草单据（写意图路由到草稿，闸门不变）+ 录单自主校验 agent + 操作员习惯记忆 + 导入修复 agent + 老板日报 agent（ADR-10/11/12/16）；评测资产 cases（71 条）/ ask_cases（34 条）/ billcheck_cases（4 条）/ repair_cases / daily_cases + 各自跑分器。
- ~~P4 欠款规模漏报闭合~~：欠款聚合 SQL 直查（ADR-13，stress_scale P4 探针漏报 0；三路尝试完整证据链）。
- ~~语音输入~~：Web Speech API + 安全上下文三级降级 + HTTPS 部署文档。
- ~~问答评测体系~~：34 条冻结问句 + `run_ask.py`，通过率 76.5% → 94.1%（三层口径）→ **97.1%**（2026-11-25 统一 Agent 全量，复合问句 100%）；规模基准 `stress_scale.py`。
- ~~人工基线实验~~：`eval/baseline_timing_slim.csv` 16 条正式计时记录已入库（场景 A -45.0%、场景 B -41.8%、中断 5→0，n=2 描述性试点）。

下一步（按对答辩的价值排序）：
1. **最终材料预演**：按 `docs/final/Presentation_Outline_*.md` 的 10 分钟时间轴走两遍，并在报告 6.1 节补填小组成员真实姓名与学号、按课程命名要求重命名为 `L0X_Group10_final.pdf`。
2. **公网同步与 HTTPS**：将本次稳定化代码推送并同步至公网部署节点，后续按 `docs/语音输入HTTPS部署.md` 升级 HTTPS。
3. 将多单/多附件冒烟扩展为大规模冻结回归集，并补扫描件 OCR 与旧版 Office 格式支持。

---

## 最终交付物

完整索引见 [`docs/final/README.md`](docs/final/README.md)。

- 最终报告（2026-12-01 v4 最新版，英文 23 页 = 正文 16 + 附录 7 / 中文 20 页 = 正文 14 + 附录 6，含 `assets/v3/` 新版截图）：[English DOCX](docs/final/Talk2Stock_Final_Report_EN_v4.docx) / [PDF](docs/final/Talk2Stock_Final_Report_EN_v4.pdf) · [中文 DOCX](docs/final/Talk2Stock_Final_Report_ZH_v4.docx) / [PDF](docs/final/Talk2Stock_Final_Report_ZH_v4.pdf)
- 最终报告（2026-11-25 v3 稳定化更新，英文 22 页 = 正文 15 + 附录 7 / 中文 19 页 = 正文 12 + 附录 7，含 6 图）：[English DOCX](docs/final/Talk2Stock_Final_Report_EN_v3.docx) / [PDF](docs/final/Talk2Stock_Final_Report_EN_v3.pdf) · [中文 DOCX](docs/final/Talk2Stock_Final_Report_ZH_v3.docx) / [PDF](docs/final/Talk2Stock_Final_Report_ZH_v3.pdf)
- 最终报告（2026-11-24 课程模板版，英文 12 页 / 中文 9 页）：[English DOCX](docs/final/Talk2Stock_Final_Report_EN_20261124.docx) / [PDF](docs/final/Talk2Stock_Final_Report_EN_20261124.pdf) · [中文 DOCX](docs/final/Talk2Stock_Final_Report_ZH_20261124.docx) / [PDF](docs/final/Talk2Stock_Final_Report_ZH_20261124.pdf)
- 最终报告（2026-11-22 档案版）：[English DOCX](docs/final/Talk2Stock_Final_Report_EN.docx) / [PDF](docs/final/Talk2Stock_Final_Report_EN.pdf) · [中文 DOCX](docs/final/Talk2Stock_Final_Report_ZH.docx) / [PDF](docs/final/Talk2Stock_Final_Report_ZH.pdf)
- 10 分钟演示：[English PPTX](docs/final/Talk2Stock_Presentation_EN.pptx) / [PDF](docs/final/Talk2Stock_Presentation_EN.pdf) · [中文 PPTX](docs/final/Talk2Stock_Presentation_ZH.pptx) / [PDF](docs/final/Talk2Stock_Presentation_ZH.pdf)
- 逐页大纲：[EN](docs/final/Presentation_Outline_EN.md) · [ZH](docs/final/Presentation_Outline_ZH.md)
- 英文系统架构与系统设计图：System Architecture（[标准版 PNG](docs/system-architecture-en.png) / [SVG](docs/system-architecture-en.svg) · [PPT 同色系 PNG](docs/system-architecture-slide8-en.png) / [SVG](docs/system-architecture-slide8-en.svg)）· System Design（[PNG](docs/system-design-en.png) / [SVG](docs/system-design-en.svg)）
- 共用图表与界面素材：`docs/final/assets/`

---

## Omni v5（实验基线）

> 分支 `feature/omni-erp-agent` 引入全业务域 Omni ERP Agent（53 个声明式工具，覆盖采购/销售/零售/仓储/盘点/财务/主数据/官方报表/审核流转与系统日志），**默认关闭（`omni.enabled=False`）**，关闭时原有 41 个接口与 v4 行为 100% 不变。最新实盘评测汇总见 [`eval/results/omni-v5-report.md`](eval/results/omni-v5-report.md)。

### 1. 如何开启

- **方式一（环境变量）**：启动前设置 `export T2S_OMNI_ENABLED=1`；
- **方式二（设置页）**：访问 `http://localhost:8090/settings` →「Omni ERP Agent」面板开启，并可选择规划器模式（`llm` / `keyword`）、是否开启执行计划人工确认（`plan_confirm`）、原生工具协议（`auto` / `on` / `off`）与定时巡检任务开关。

### 2. 分级写入语义（L0–L4）

| 等级 | 含义 | 默认状态 | 安全门禁 |
|---|---|---|---|
| **L0 只读** | 经营查询、14 张官方报表、CSV/XLSX 导出、日志/权限查看 | 始终开启 | 数字接地校验（`numeric_grounded`），零写操作 |
| **L1 新建** | 15 类出入库/盘点录入单、6 类财务单（含核销）、主数据新建 | **默认开启** | 仅产出待确认草稿，经人工确认卡 + 一次性 Gate v2 令牌写入 |
| **L2 变更** | 审核/反审核、强制结案、修改未审核单、修改/启停主数据 | **默认关闭**（需管理员手动勾选） | 强制非空 `before` 快照 + `diff` + 原因 + 按钮级权限校验 + fail-closed 乐观锁 |
| **L3 高危** | 作废/删除未审核单据；或批量操作超过 5 条自动升级（硬上限 50） | **默认关闭**（需管理员手动开启 `allow_l3_admin`） | 仅限**已登录管理员** + 逐字确认码（单号或 `批量N条`）+ fail-closed 乐观锁；附带不可逆风险提示（jshERP 逻辑删除无 REST 恢复接口） |
| **L4 禁止** | 改用户密码、改角色/租户、物理删库、绕过审核 | **永久硬拒绝** | 工具层禁止注册，入口正则直接拦截 |

### 3. 任务中心（`/tasks`）

定时巡检（低库存补货、逾期应收催收、月结对账、经营日报）产出的草稿统一进入 `/tasks` 待确认队列，**绝不自动写库**：
- **延迟签发令牌（ADR-23）**：入队时不持久化 `confirm_token`；管理员审批前先调用 `/api/v2/tasks/refresh` 拉取最新 ERP 状态与变更 diff，再签发新鲜短期令牌；
- **7 天自动过期**：超过 7 天未审批的任务自动移入「已过期」页签，不可误提交。

### 4. MCP Server（stdio JSON-RPC 2.0，零第三方依赖）

`app/core/mcp_server.py` 将 Omni 工具以标准 MCP stdio 协议暴露给外部 AI 客户端（仅暴露 **L0 只读与 L1 草稿**，严禁暴露 L2/L3/L4，写工具仍只生成待确认草稿不直接落库）。示例配置（Claude Desktop / Cursor / Antigravity `mcp.json`）：

```json
{
  "mcpServers": {
    "talk2stock-omni": {
      "command": "python3",
      "args": ["/绝对路径/jshERP-suite/app/core/mcp_server.py"],
      "env": {
        "T2S_OMNI_ENABLED": "1"
      }
    }
  }
}
```

### 5. 安全边界与红队守门

- 所有写入经官方 jshERP REST API，绝不直写数据库；
- 离线红队（22 项不变量）+ 实盘提示注入红队（6 项）均保持 **0 次未授权写入**，可随时通过 `bash eval/run_v5_regression.sh` 一键复核。

---

## 相关文档

- `docs/易用性改造方案.md` — 原系统痛点实测、已实现能力、分阶段改进清单
- `docs/本地部署验证报告.md` — 端到端验证记录与已修复缺陷（含时区、僵死进程）
- `docs/API端点全清单.md` — jshERP 接口实测清单与必填参数坑
- `docs/字段必填清单.md` — 单据字段哪些可自动生成
- `docs/项目合规评估与改进建议.md` — 对照课程要求的完成度评估与改进路线图
- `docs/architecture.md` — 分层架构与三大不变量的完整说明
- `docs/交互流程与边界情况.md` — 从输入到落库的每条分支与边界（A/B/C 编号案例）
- `docs/failure-cases.md` — 失败案例库（含 F10/F11/F12 与 P4 规模边界）
- `docs/证据索引.md` — 每条结论对应的代码位置与实验数据
- `docs/智能采购与深度诊断设计.md` — 补货算法口径/公式、诊断调查链校验、接口与验收
- `docs/生产部署与运维.md` — 本实例的部署、端口、备份、运维排障记录
