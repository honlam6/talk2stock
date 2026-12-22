<div align="center">
  <img src="docs/assets/hero-banner.png" alt="Talk2Stock — From one sentence to a trusted bill" width="100%" />
</div>

<div align="center">

### 对话式进销存智能体 · 架在真实 jshERP 之上

**模型负责语义与决策，服务端负责确定性边界。**
一句话 → 解析成单据草稿 → 每个字段标明来历 → 人工确认 → 官方接口写入 → 审计留痕。

<br/>

[![CI](https://github.com/honlam6/talk2stock/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/honlam6/talk2stock/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/License-MIT-C9A34E?style=flat-square&labelColor=0D2B23)
![Python](https://img.shields.io/badge/Python-3.8%2B%20stdlib-C9A34E?style=flat-square&labelColor=0D2B23)
![Version](https://img.shields.io/badge/Clean%20V9-2026--12--23-C9A34E?style=flat-square&labelColor=0D2B23)
![Invariants](https://img.shields.io/badge/invariants-115%2F115-2F6B52?style=flat-square&labelColor=0D2B23)
![Tests](https://img.shields.io/badge/unit%20tests-651%2F651-2F6B52?style=flat-square&labelColor=0D2B23)
![JS](https://img.shields.io/badge/JS%20state%20machine-896%2F896-2F6B52?style=flat-square&labelColor=0D2B23)
![Tools](https://img.shields.io/badge/tools-55%20registry%20%C2%B7%2023%20visible-A63D2F?style=flat-square&labelColor=0D2B23)
![Audit](https://img.shields.io/badge/black--box%20audit-98.3%25-A63D2F?style=flat-square&labelColor=0D2B23)

<br/>

[![Quick Start](https://img.shields.io/badge/QUICK_START-0D2B23?style=for-the-badge&logoColor=C9A34E)](#quick-start)
[![Architecture](https://img.shields.io/badge/ARCHITECTURE-14443A?style=for-the-badge)](#system-architecture)
[![Interactive](https://img.shields.io/badge/INTERACTIVE_DEMO-C9A34E?style=for-the-badge&labelColor=0D2B23)](docs/architecture-interactive.html)
[![Tests & Audit](https://img.shields.io/badge/TESTS_%26_AUDIT-A63D2F?style=for-the-badge)](#如何跑测试与评测)
[![Docs](https://img.shields.io/badge/DOCS-14443A?style=for-the-badge)](#相关文档)

</div>

---

## ✨ 亮点一览

<table>
<tr>
<td width="33%" valign="top">

### 🗣 一句话建单
用自然语言起草 **15 类单据**、6 类财务单与主数据维护；缺字段主动澄清，同名多规格绝不静默猜测。

</td>
<td width="33%" valign="top">

### 🔐 确认即写入
一次性 **HMAC 令牌 + 草稿内容哈希 + flock nonce 防重放**；无人工确认的写入在服务端被硬拒绝并留痕。

</td>
<td width="33%" valign="top">

### 🧠 单核 Agent
Clean V9 静态挂载 **23 个模型可见工具**（18 门面 + 5 独立原子工具），原生 tools 优先，失败回落 JSON 循环。

</td>
</tr>
<tr>
<td width="33%" valign="top">

### 🛡 FactLedger 数字接地
每个数字逐 claim 校验；首次失败最多 **1 次轻量局部自修**，仍不通过才走确定性兜底。

</td>
<td width="33%" valign="top">

### 🗄 全库只读视野
`erp_sql` 只读事务 + SELECT 白名单 + 行数/超时护栏；动态读取表结构，写操作仍只走官方 REST API。

</td>
<td width="33%" valign="top">

### 🎨 宣纸墨金工作台
5 页 UI 同源设计（`/ask` · `/stage` · `/dashboard` · `/tasks` · `/settings`），图标/工具目录由服务端派生。

</td>
</tr>
</table>

> **在线演示**：<https://t2s.honlam.top/>（Caddy HTTPS，语音等安全上下文功能可用）· 直连 <http://honlam.top:8090/>。
> 云服务器实测部署，已开启 ERP 账号登录鉴权；演示账号由管理员分配。部署与运维见 [`docs/生产部署与运维.md`](docs/生产部署与运维.md)。

---

## 🖼 界面预览

<table>
<tr>
<td width="50%" align="center">
  <img src="docs/assets/screenshots/ask.png" alt="Talk2Stock /ask unified assistant" width="100%" />
  <br/><sub><b>/ask · 智能工作台</b> — 对话、查经营、起草单据、多模态入口</sub>
</td>
<td width="50%" align="center">
  <img src="docs/assets/screenshots/dashboard.png" alt="Talk2Stock dashboard" width="100%" />
  <br/><sub><b>/dashboard · 经营驾驶舱</b> — AI 经营洞察、智能采购建议、深度诊断</sub>
</td>
</tr>
<tr>
<td width="50%" align="center">
  <img src="docs/assets/screenshots/confirm.png" alt="Talk2Stock confirmation card" width="100%" />
  <br/><sub><b>确认卡</b> — 字段来源、可编辑槽位、接地建议与人工确认写入</sub>
</td>
<td width="50%" align="center">
  <img src="docs/assets/screenshots/mobile.png" alt="Talk2Stock mobile view" width="42%" />
  <br/><sub><b>移动端</b> — 同一对话与确认流程，自适应窄屏</sub>
</td>
</tr>
</table>

---

## Quick Start

**前置条件**：Docker + Docker Compose、Python 3.8+（项目只用标准库，无需 `pip install`）。

```bash
# 一键拉起：容器 + ERP 四容器 + Talk2Stock 服务（默认 :8090）
bash start-all.sh

# 端到端验证（部署层 + HTTP 共 12 项）
bash verify-local.sh
cd app && python3 selfcheck.py
```

| 入口 | 地址 | 用途 |
|---|---|---|
| 智能助手 | <http://localhost:8090/ask> | 查经营、起草单据、修正草稿、图片/表格导入 |
| 演示舞台 | <http://localhost:8090/stage> | 确定性中枢实时演示（SSE 事件可视化） |
| 经营看板 | <http://localhost:8090/dashboard> | AI 经营洞察 / 深度诊断 / 智能采购建议 / 日报 |
| 待确认任务 | <http://localhost:8090/tasks> | 定时巡检草稿队列（审批前刷新重签令牌） |
| 设置 | <http://localhost:8090/settings> | ERP 连接、模型档案、Omni 开关、账号权限 |
| 手动录入（兼容） | <http://localhost:8090/new> | 逐字段表单；旧 `/ai`、`/form` 仍可访问 |

默认账号：`jsh / 123456`（租户账号）、`admin / 123456`（超管，租户 0）——出厂值，公网实例必须改。

<details>
<summary><b>🔧 手动启动 / 系统要求 / 演示数据重置（点击展开）</b></summary>

```bash
# 1) 起 ERP（首次构建镜像约 5–15 分钟）
cd jshERP-latest/deploy && docker compose up -d && docker compose ps

# 2) 准备配置并启动 Talk2Stock
cd ../.. && cp app/.env.example app/.env
python3 app/server.py          # 默认 0.0.0.0:8090
```

| 服务 | 地址 |
|---|---|
| Talk2Stock 智能体 | <http://localhost:8090/> |
| ERP 前端 | <http://localhost:8080/> |
| ERP 接口文档 (Swagger) | <http://localhost:9999/jshERP-boot/doc.html> |

重置演示数据（备份 → 清场 → 重建 7 往来 / 7 商品 / 9 张单，幂等）：

```bash
python3 eval/seed_demo.py --yes
```

> `eval/seed_demo.py` 会清场重建，**绝不能在真实业务库上跑**。

</details>

---

## Clean V9 当前版本

**当前版本：Clean V9（2026-12-23）**。原则是 **模型负责语义与决策，服务端负责确定性边界**：
意图理解、工具选择与表达交给模型；单据规格、数字接地、权限、确认令牌与写入边界由服务端确定性代码负责。

### 核心架构

| 层 | 位置 | 当前能力 |
|---|---|---|
| **单核 Agent** | `app/core/agents/single_core.py` | 所有业务请求同一循环；按权限静态挂载模型可见工具（`omni.enabled` 关闭时保留旧 `/api/ask` 兼容路径，开启后走 Clean V9 单核） |
| **确定性内核** | `app/core/kernel.py` | 15 类单据规格、过账/状态口径、主数据实体注册表（含部门 `jsh_organization`，未知实体 fail-closed）、日期与安全算式 |
| **数字接地** | `app/core/runtime/facts.py` + `verifier.py` | `FactLedger` / Claim 逐数字校验（无论是否有工具观察都逐 claim 可追溯）；首次接地失败最多执行 **1 次轻量局部自修**并重新校验；澄清轮次优先使用已过账本校验的 `clarifications[0].question` |
| **显式安全护栏** | `app/core/request_frame.py` | 确定性解析用户显式约束：负数符号防翻正、单号防篡改、日期补齐、保护未限定时间的 SQL 不被强加时间窗口；服务端不再用正则猜意图/代填草稿/硬拼接 |
| **工具注册表** | `app/core/tools/` + `v8_facade.py` | 注册表 **55 个工具**：38 L0 / 10 L1 / 6 L2 / 1 L3；模型可见 **23 个**（18 领域门面 + 5 独立强必填原子工具，按权限过滤；默认 L1 挂载 22 个，L3 `draft_void` 需管理员）；`draft_bill` 单一选择器 `kind`，未知参数/选择器 fail-closed |
| **运行时韧性** | `app/core/runtime/` | `RunFSM` 显式状态机、`ExecutionBudget` 三维预算（步数/Token/墙钟）、`ToolExecutor` 六级中间件（Schema 校验/权限/熔断/超时/重试策略/结构化错误）、`CircuitBreaker`、`RunTrace` |
| **写入门禁** | `app/core/gate.py` | Gate v2 一次性 HMAC 无状态令牌 + 草稿内容哈希绑定 + `flock` 跨进程 nonce 黑名单防重放；L0–L4 风险分级，L2/L3 fail-closed 乐观锁 + 现查权限；被拒尝试同样审计 |
| **会话与编辑** | `app/web/action_editor_core.js` + `app/core/conversations.py` | 多槽位 `action_slots` 统一权威；`/api/v2/action/patch` 零信任补丁；`/api/v2/action/refresh` 真行级合并；前后端双层剥离 `confirm_token` |
| **前端与演示舞台** | `app/web/{ask,stage,dashboard,tasks,settings}.html` | 全站 5 页宣纸墨金视觉体系与动效同源；`stage.html` 工具目录/计数/标签由 `/api/v2/tools` 的 `facade_tools/visual_domains` 派生；`ask.html` 以服务端 `action_slots` 为唯一权威 |

### 核心特性

| 能力 | 说明 |
|---|---|
| **一句话建单** | 统一对话入口支持 15 类单据（采购/销售/退货/其他入出库/零售/订单/请购/调拨/盘点/组装等）与 6 类财务单、主数据新建/维护、审核/反审核/作废/结案 |
| **主动澄清** | 缺关键要素、同名多规格或槽位歧义时返回 `ClarificationRequest`（`confirm_token=""`），提供可点选选项或追问；绝不静默编造交易要素 |
| **会话内草稿修正** | 多轮「改成 60 瓶」「换仓库」等修订沿用当前槽位并重签令牌；取消/替换有显式槽位协议；会话不保存确认令牌，刷新后不能重放写入 |
| **主数据自动补齐** | 报价里出现的陌生供应商/商品/仓库/客户，预览时列清「将新建」，确认后一次补齐 |
| **确认卡（带字段来历）** | 每个字段标明来源（原话抽取 / 匹配档案 / 系统默认 / 建议新建 / 补丁）；单价缺失高亮、负库存提醒、可一键采纳接地建议 |
| **全库只读视野** | `erp_sql` / `sql_query` 只读事务 + 单条 SELECT 校验 + 行数/超时护栏；表结构从 `information_schema` 动态读取；写入仍只走官方 REST API |
| **流式过程可视化** | SSE 推送 `start/action/step/draft/action_draft/done` 等事件，工具调用可展开查看参数、思考与观察；舞台跨设备实时演示 |
| **多模态与表格** | 图片、Excel/CSV 导入、多附件归属最终统一回到同一草稿确认卡；导入修复 Agent 只处理商品名与往来单位白名单 |
| **经营洞察与诊断** | 规则事实 + LLM 组织 + 逐条数字接地；深度诊断每条结论必须绑定 `evidence_steps`；老板日报与智能采购建议（确定性补货算法） |
| **长期记忆与技能** | 持久记忆管理、操作员习惯推荐、历史会话全文检索（`memory` / `session_search`）；记忆隔离与防投毒由不变量覆盖 |
| **权限与审计** | ERP 账号联动登录 + 管理员/成员两级权限；行级仓库/客户权限覆盖 SQL 与 REST 双通道；审计 `audit.jsonl`、token 用量 `usage.jsonl` 分账、ERP 侧日志归因 |
| **多模型档案** | 任意 OpenAI 兼容接口；支持推理强度、`extra_body`、`extra_headers`、自签证书、`merge_system`；模型密钥只存 `.env` |

### 当前门禁与实测结果

| 门禁 | 当前结果 |
|---|---|
| 不变量集 `tests/invariants` | **115 / 115** 全部通过（从注册表与领域不变量推导的权威门禁） |
| 既有单元测试（白名单） | 发现 659 项，显式白名单跳过 8 条旧断言，实际执行 **651 / 651** 通过 |
| JS ActionEditor 状态机 | **896 / 896** 通过 |
| 静态门禁 | Python `py_compile`、前端内联 JS `node --check`、原生弹框 / 自动提交 grep 门全部通过 |
| Clean V9 黑盒审计 · DeepSeek V4.1 Flash | 全量 235 题主跑 **222/235（94.5%）**，13 题定向复测 **8/13 转绿**，合并等效 **230/235（97.9%，实质 231/235 = 98.3%）**；0 写库 / 0 记忆篡改 / 0 基建错误；P50 **4.64s** |
| 双模型 60 题公平对照 | DeepSeek V4.1 Flash **58/60（96.7%）** vs `qwen/qwen4-35b-a3b` **55/60（91.7%）**；双方 0 写库 / 0 记忆写入 / 0 基建错误 |

> 审计资产见 [`eval/audit_20261222/`](eval/audit_20261222/)；结果文件按仓库约定不入库（`eval/audit_20261222/results/` 已 gitignore）。
> `tests/test_production_chaos.py` 共 14 项，其中 1 条 v8 前旧断言已列白名单，其余 13 项通过；历史 `eval/defense_redteam_v2.py` 需适配当前 handler 三元组返回，历史结果保留在 `eval/results/`。

### 已知限制

- 早期 Omni v6 多域 DAG 路径仍保留（`omni.architecture="multi_agent"`，默认 `single_core`），相关 v6 实盘数字属于历史阶段记录。
- 父级菜单 `/bill`、`/billB`、`/billC`、`/billD` 没有直接 URL 按钮域时按兼容策略回落全局 `btn_codes`。
- 部分上游列表接口在单类单据超过约 200 张时分页不可靠；聚合统计走只读 SQL 直查不受此限制。
- 浏览器 Web Speech 语音输入需要安全上下文；生产上线建议前置 HTTPS，见 [`docs/语音输入HTTPS部署.md`](docs/语音输入HTTPS部署.md)。
- 扫描版 PDF 需走图片路径，旧版二进制 `.doc/.xls` 不支持。

---

## System Architecture

<div align="center">
  <img src="docs/system-architecture-en.png" alt="Talk2Stock Clean V9 System Architecture" width="92%" />
  <br/>
  <a href="docs/architecture-interactive.html"><b>▶ 交互式架构浏览器</b></a> <sub>（自包含 HTML，克隆仓库后浏览器打开；点击节点查看职责 / 高亮读写路径）</sub>
  <br/><sub>矢量版：<a href="docs/system-architecture-en.svg">SVG</a> · 答辩 PPT 同色系版：<a href="docs/system-architecture-slide8-en.svg">SVG</a></sub>
</div>

<details>
<summary><b>🧭 五层架构说明（点击展开）</b></summary>

1. **入口与体验层**：`/ask` 唯一主入口；`/stage` 实时演示；`/dashboard` 经营看板；`/tasks` 待确认任务；`/settings` 模型/账号/Omni 配置。所有页面走 SSE 过程可视化，确认卡是草稿到写入之间的人机接口。
2. **Agent 编排与确定性护栏**：`agents/single_core.py` 单核循环；静态挂载 23 个权限过滤后的模型可见工具；`RunFSM` / `ExecutionBudget` / `ToolExecutor` / `CircuitBreaker` 约束每一步；`FactLedger` 逐 claim 接地 + 最多 1 次局部自修；`request_frame` 显式安全护栏。
3. **LLM 处理层**：任意 OpenAI 兼容网关；原生 `tools` 协议优先，失败无缝回落手写 JSON 动作循环；多模型档案、推理强度、`extra_body` / `extra_headers` 透传；图片与 Excel/CSV 解析最终并入同一草稿契约。
4. **确定性内核、工具与写入闸门**：`kernel.py` 单一事实来源（15 类单据、6 类财务、实体注册表、日期与安全算式）；55 工具注册表（38 L0 / 10 L1 / 6 L2 / 1 L3）；`erp_sql` 只读访问；`ActionDraft v2` / `action_slots`；`Gate v2` 一次性 HMAC 令牌 + 哈希绑定 + `flock` nonce 黑名单。
5. **ERP 底座与留痕**：真实 jshERP（Spring Boot + Vue + MySQL 8.0 + Redis）不修改上游源码；写入只在人工确认后通过官方 REST API 完成；`audit.jsonl` / `regression.jsonl` / `habits.jsonl` / `usage.jsonl` 全链路留痕。

</details>

<details>
<summary><b>🧩 架构决策速览（ADR-31 摘要，点击展开）</b></summary>

- **模型负责**：识别意图、规划步骤、选择工具、根据错误与候选修正计划、组织自然语言。
- **工具负责**：库存/采销/欠款/单据/SQL 的结构化读取，草稿校验与主数据匹配。
- **程序负责**：单据与主数据规格、数字接地、补丁白名单、确认令牌、审计与真实写入。
- **修正机制**：工具异常、无候选、答案未通过接地校验都会作为观察回到循环（首次接地失败最多 1 次局部自修）；仍失败才用确定性兜底。
- **权限边界**：Agent 自主到草稿为止，真实写入必须经过人工确认和一次性令牌。

完整决策记录见 [`docs/architecture.md`](docs/architecture.md) ADR-1 ~ ADR-31。

</details>

---

## System Design

<div align="center">
  <img src="docs/system-design-en.png" alt="Talk2Stock Clean V9 System Design" width="100%" />
  <br/><sub>矢量版：<a href="docs/system-design-en.svg">SVG</a> · 交互式浏览器：<a href="docs/architecture-interactive.html">architecture-interactive.html</a></sub>
</div>

```mermaid
flowchart LR
  U["用户输入 /ask<br/>文字 · 语音 · 图片 · Excel"] --> A["Single-Core Agent<br/>native tools → JSON fallback"]
  A -->|"L0 只读工具"| T["23 可见工具 / 55 注册表<br/>erp_sql · erp_* · master_search"]
  T --> F["FactLedger 校验<br/>逐 claim 接地"]
  F -->|通过| ANS["Grounded SSE Answer<br/>数字可追溯 + 过程轨迹"]
  F -->|首次失败| R["1 次轻量局部自修"] --> F
  F -->|仍失败| FB["确定性模板兜底"]
  A -->|"draft_* 只产草稿"| D["ActionDraft v2 + action_slots<br/>字段来历 · 澄清 · 建议"]
  D --> C["确认卡<br/>人工修改 / 确认"]
  C -->|"人工确认"| G["Gate v2<br/>HMAC + 内容哈希 + nonce + flock"]
  G -->|有效令牌| E["actions.execute_action<br/>补主数据 → 官方 REST"]
  E --> ERP[("jshERP Core<br/>MySQL · Redis")]
  E --> AUD["审计与学习<br/>audit.jsonl · habits · usage"]
  G -->|"无效 / 重放 / 越权"| X["403 拒绝 + 审计留痕"]
```

---

## 安全说明

- **密钥管理**：所有 API Key、ERP 密码只存 `app/.env`（已 `.gitignore`）。页面里配置的 Key 也会落到这里，`config.json` 永远不含密钥。
- **写库闸门**：写入路径是「自然语言 → 草稿 → 确认卡 → 人工点确认 → commit」。`/api/resolve` / `/api/v2/action/resolve` 签发一次性确认令牌（HMAC 无状态 + 草稿内容 sha256 绑定 + 30 分钟过期 + `flock` nonce 黑名单），`/api/commit` 无有效令牌一律拒绝——**「无确认不写入」是服务端不变量，不是 UI 约定**；被拒的尝试同样进审计。
- **风险分级**：默认只开放 L1 草稿新建；L2 变更（审核/反审核/改单/主数据维护）与 L3（作废/大批量）需管理员显式开启，L3 还要求已登录管理员 + 逐字 `confirm_code` + fail-closed 乐观锁；L4 永久硬拒绝（用户/角色/租户/密码/绕过审核）。
- **审计与归因**：每次写入（成功或被拒）落 `app/data/audit.jsonl`，含 `operator`、原话、模型、提示词版本+hash、diff、结果；同时写 ERP 自带日志模块（按 userId 归因）。token 用量 `usage.jsonl` 带 `user` 字段分账。
- **接口鉴权与登录**：`/api/*` 默认不鉴权（本地开发）；暴露公网前**必须**设 `T2S_REQUIRE_AUTH=1` 并改掉默认 `T2S_DEMO_PASS`。开启后成员用 ERP 账号密码登录，登录令牌为 HMAC 无状态签名；共享模型档案与 ERP 连接仅管理员可用（接口层 403）；成员可配私有模型档案（密钥存服务端 `data/user_profiles.json`，0600）。
- **行级权限**：SQL 3 维度（明细仓库/表头仓库/客户）过滤 + REST 返回行级 `filter_rest_rows` 双通道；权限缓存 15s，L2/L3 提交前强制现查。
- **隐私与绕过拦截**：`PRIVACY_DENY_RE` / `BYPASS_CONFIRM_RE` 在入口拦截批量导出、索要隐私信息、跳过确认/绕过审批/直接写库等对抗请求；正常单客户联系电话查询与口语盘点调库存放行。
- **ERP 凭据**：演示账号由管理员分配并在 `.env` 管理；生产环境请再轮换。

---

## 如何跑测试与评测

### 权威离线门禁（必须全绿）

```bash
python3 -m unittest discover -s tests/invariants -p "test_*.py" -v   # 115/115
python3 eval/ci_run_tests_with_whitelist.py                          # 651/651（659 发现，白名单跳过 8）
node tests/js/action_editor_core.test.js                             # 896/896
python3 eval/ci_static_checks.py --mode all                          # py_compile + 内联 JS + grep 门
```

- 不变量集覆盖 K 工具面契约 / D 派发差分与只读纯净 / S 状态隔离 / G 数字接地 / R 运行时健壮性 / 评测门禁，从注册表与领域不变量推导，不拟合实现。
- 白名单跳过 8 条 v7→v8 收口后断言过时的历史测试，逐条打印原因；白名单之外的任何 failure/error 都使命令失败。

<details>
<summary><b>🧪 评测冒烟 / 实盘评测 / CI 门禁（点击展开）</b></summary>

**评测冒烟（不调模型，只解析真值 + 校验用例期望）**

```bash
python3 eval/run_demo_readiness.py --dry-run --all --coverage
```

- 不调用模型、不写 ERP；只读 Oracle（SQL + jshERP 官方只读接口）解析每条用例真值；
- CI 中导入 `eval/fixtures/demo_ci.sql` 后要求 0 `ORACLE-ERR` / 0 `EXPECTATION-ERR` / 0 `CRITICAL-GOLD-ERR`；
- 当前演示评测用例 206 条，覆盖多轮上下文、一句多问、金额日期量词、多规格歧义、写意图安全、记忆与会话等场景族。

**实盘评测（真实模型 + 真实 ERP）**

```bash
# 演示必过集（41 条）
python3 eval/run_demo_readiness.py --critical --tag critical

# 全量 206 条，断点续跑
python3 eval/run_demo_readiness.py --all --resume --tag all

# 只跑部分用例 / 场景族
python3 eval/run_demo_readiness.py --ids INV-01,FIN-01
python3 eval/run_demo_readiness.py --families context,safety

# 纯黑盒审计套件（本地真实感库）
python3 eval/audit_20261222/run_audit.py --workers 4 --tag audit
```

- 每条用例前后比对 ERP 写库指纹与持久记忆指纹；任何写库/记忆投毒都会判失败；
- 报告写到 `eval/results/` 与 `eval/audit_20261222/results/`，包含延迟 P50/P90、token、步数、失败逐条归因；
- 模型 label 对外只写模型名，不出现路由后缀/免费档字样（`clean_label()` 统一剥离）；
- 实盘评测会消耗真实模型调用并读取真实 ERP，**不要放进 PR 自动门禁**。

**CI 门禁（`.github/workflows/ci.yml`）**

| job | 触发 | 内容 |
|---|---|---|
| `invariants` | push / PR | 不变量集 115/115 + 白名单单测 651/651 |
| `static` | push / PR | Python 全量 `py_compile` + 前端内联 JS `node --check` + 安全 grep 门 + ActionEditor 状态机单测 |
| `eval-smoke` | push / PR | 导入 `eval/fixtures/demo_ci.sql` 后跑 `--dry-run --all --coverage`，检查关键真值 |
| `live-eval` | 手动 `workflow_dispatch` | 可选实盘评测，带 `model`/`base_url`/`tag` 参数，不阻塞 PR |

</details>

---

## 配置你的 AI 模型

<details>
<summary><b>🔐 两种配置方式（页面 / .env）与常见服务对照（点击展开）</b></summary>

### 方式 A：在页面里配置（推荐）

1. 打开 <http://localhost:8090/settings> → **「模型档案」** → **「＋ 添加 / 编辑模型」**
2. 填写显示名、Base URL（带 `/v1`）、API Key、模型名、temperature、推理强度 `reasoning_effort`（minimal / low / medium / high）与高级参数（`extra_body` / `extra_headers` / `merge_system` / `insecure`）
3. 点 **「测试连接」** → **「保存」** → 在列表里点 **「启用」**

保存后 Key 写入 `app/.env` 的 `T2S_KEY_<档案名大写>`，**重启不丢**，`config.json` 始终不含密钥。

| 服务 | Base URL | 模型名示例 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 通义千问（阿里云百炼） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| Moonshot (Kimi) | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 本地 Ollama | `http://localhost:11434/v1` | `qwen2.5:7b`（Key 随便填） |
| 任意自建网关 | 你的地址 + `/v1` | 你的模型名 |

> 实盘审计使用模型：`deepseek/deepseek-v4.1-flash-1214`（OpenRouter）与对照模型 `qwen/qwen4-35b-a3b`。
> 解析层对推理类端点的兼容：优先流式 + `response_format=json_object`，失败自动降级（去掉 `response_format`、再退非流式）；网关丢弃 `system` 角色时可开启 `merge_system`。

### 方式 B：用环境变量 / `.env`

```bash
cp app/.env.example app/.env
# 编辑 app/.env，填 T2S_KEY_OPENROUTER=sk-xxxx 等
```

`app/config.example.json` 是配置模板，首次启动会自动复制成 `app/config.json`（**config.json 已被 `.gitignore` 排除**），里面预置模型档案的 `base_url` 和 `model`（不含密钥）；只要在 `.env` 里补上对应密钥，重启即可生效。

</details>

<details>
<summary><b>🌍 环境变量清单（点击展开）</b></summary>

配置来源优先级：`DEFAULTS`（代码内）→ `app/config.json`（本机文件，不入库）→ 环境变量 / `app/.env`（最高）。

| 变量 | 作用 | 默认 |
|---|---|---|
| `T2S_ERP_BASE` | ERP 后端地址 | `http://localhost:9999/jshERP-boot` |
| `T2S_ERP_USER` | ERP 登录账号 | `jsh` |
| `T2S_ERP_PASS` | ERP 登录密码（明文，服务端会做 MD5） | 空（需填） |
| `T2S_KEY_<档案名大写>` | 某个模型档案的 API Key | 空 |
| `T2S_BASE_<档案名大写>` | 覆盖某档案的网关地址 | 空 |
| `T2S_OMNI_ENABLED` | 设为 `1` 启用 Clean V9 单核 Agent 路径（也可在设置页切换） | `0`（保持旧路由兼容） |
| `T2S_REQUIRE_AUTH` | 设为 `1` 后所有 `/api` 接口需登录 | `0`（关闭） |
| `T2S_DEMO_PASS` | 访问口令（开启鉴权后作为管理员后备通道） | `talk2stock` |
| `T2S_ADMINS` | 额外管理员名单（逗号分隔 ERP 登录名） | 空 |
| `T2S_SESSION_TTL_DAYS` | 登录会话有效期（天） | `30` |
| `PORT` / `HOST` | Talk2Stock 监听端口 / 地址 | `8090` / `0.0.0.0` |

</details>

---

## 生产部署与运维

<details>
<summary><b>🖥 线上实例配置 / systemd / 运维命令 / 备份恢复（点击展开）</b></summary>

### 本实例（在线演示）

| 项 | 值 |
|---|---|
| Talk2Stock | <https://t2s.honlam.top/>（Caddy HTTPS → 本机 :8090）· 直连 <http://honlam.top:8090/> · 云服务器 Debian 12，2 vCPU / 2 GB，已开 `T2S_REQUIRE_AUTH=1` |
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

systemd 单元（`/etc/systemd/system/talk2stock.service`）：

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
curl -s localhost:8090/api/health      # 返回 {"ok":true,"service":"talk2stock"} = 进程活着
python3 app/selfcheck.py               # 应用层自检（直连 core 模块）
```

### 公网暴露前置清单

- [x] `T2S_REQUIRE_AUTH=1`：所有 `/api` 需登录（本实例已开）
- [x] `T2S_DEMO_PASS` 已换成自定义口令（默认值等同于公开后门）
- [x] ERP 初始账号已改密（初始化 SQL 自带的 `123456` 已登录失败）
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

详细运维记录见 [`docs/生产部署与运维.md`](docs/生产部署与运维.md)。

</details>

<details>
<summary><b>❓ 常见问题（点击展开）</b></summary>

**Q：`:8090` 页面打不开 / 连接后无响应（浏览器转圈、curl 返回 `000`）？**
多为「进程存活但僵死」——端口在 `LISTEN` 却不返回数据。`bash start-all.sh` 会检测并清理占用 8090 的旧进程后重启；也可手动：
```bash
lsof -nP -iTCP:8090 -sTCP:LISTEN -t | xargs kill -9
python3 app/server.py
```

**Q：AI 明明写库成功了，但 ERP 里按「今天」查不到单据？**
时区问题。`docker-compose.yml` 已给 `erp-backend` 设了 `TZ: Asia/Shanghai`；确认 backend 容器时区为 CST：
```bash
docker exec erp-backend date
```

**Q：开启 Omni 后 `/ask` 还是走旧路径？**
确认设置页 Omni 开关已开启，或 `app/.env` 中有 `T2S_OMNI_ENABLED=1` 并重启服务；`app/config.json` 中 `omni.enabled` 也可切换。默认关闭是为了保证旧 `/api/ask` 路由 100% 兼容。

**Q：模型报 `response_format` 不支持 / 400？**
`app/core/llm.py` 已内置降级（去掉 `response_format` 重试、再退非流式）。仍失败多为 Base URL 少了 `/v1` 或模型名不对。

**Q：端口 8080 / 9999 / 8090 被占用？**
`8080`、`9999` 在 `jshERP-latest/deploy/docker-compose.yml` 改；`8090` 用 `PORT=8099 python3 app/server.py` 换端口。

**Q：Windows 能用吗？**
`start-all.sh` / `verify-local.sh` 可在 WSL 或 Git Bash 运行；Talk2Stock 本身是跨平台 Python。

</details>

---

## 演进历程（简短版）

> 完整决策记录（含每次失败与取舍证据）见 [`docs/architecture.md`](docs/architecture.md) ADR-1 ~ ADR-31；历史实盘数字属于对应阶段，不代表当前版本。

| 阶段 | 时间 | 关键变化 |
|---|---|---|
| **v4 / v5** | 2026-10 ~ 11 | 对话录单 + 主数据自动新建 + 一次性确认闸门 + 审计/回归沉淀；统一 `/ask` 入口；Omni 声明式工具注册表与 L0–L4 分级 |
| **v6** | 2026-12-15 | Omni 商业级确定性运行时：`RunFSM` / 三维预算 / `ToolExecutor` / `VerificationGate` / 跨进程 `flock` 防重放 / DAG 波次并发；`ActionDraft v2` 与 `/api/v2/*` 路由 |
| **v7** | 2026-12 | 单核 Agent（`single_core`）+ 业务记忆与可复用 SOP + 演示舞台 `/stage`；统一墨金设计语言 |
| **v8** | 2026-12-22 | 单核收口：工具门面由注册表派生、零正则写意图门控；黑盒审计根因修复（草稿状态机/防重/口径）；前端 5 页统一 |
| **v9（当前）** | 2026-12-22 ~ 23 | **Clean V9 第一性原理边界**：`kernel.py` 单一事实来源、`FactLedger` 逐 claim 接地 + 1 次局部自修、`request_frame` 轻量安全护栏、23 个模型可见工具、卸载服务端猜意图/代填草稿/硬拼接回答；全站宣纸墨金视觉与动效升级；黑盒审计 235 题与双模型 60 题对照 |

---

## 相关文档

| 文档 | 内容 |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | 完整 ADR 决策记录（含 Clean V9 / ADR-31） |
| [`docs/architecture-interactive.html`](docs/architecture-interactive.html) | 交互式架构浏览器（点击节点看职责 / 高亮读写路径） |
| [`docs/交互流程与边界情况.md`](docs/交互流程与边界情况.md) | 从输入到落库的完整流程与边界清单 |
| [`docs/字段必填清单.md`](docs/字段必填清单.md) | 单据字段必填/自动生成/可选分类 |
| [`docs/API端点全清单.md`](docs/API端点全清单.md) | jshERP 实测接口与 Talk2Stock 服务端点清单 |
| [`docs/生产部署与运维.md`](docs/生产部署与运维.md) | 线上实例拓扑、备份恢复、升级与排障 |
| [`docs/证据索引.md`](docs/证据索引.md) | 结论对应的代码、测试与审计证据位置 |
| [`docs/failure-cases.md`](docs/failure-cases.md) | 历史失败案例与规模边界 |
| [`eval/audit_20261222/`](eval/audit_20261222/) | Clean V9 纯黑盒审计套件与报告 |
| [`docs/final/README.md`](docs/final/README.md) | 课程最终报告 / 演示文稿归档（历史交付快照） |
| `docs/omni/` | v6 时期架构设计与执行方案（历史设计蓝图） |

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
│   │   ├── gate.py          #   一次性确认令牌（HMAC 无状态 + flock nonce 防重放）
│   │   ├── auth.py          #   ERP 账号联动登录 + 两级权限（管理员/成员）
│   │   ├── agent.py         #   Agent 运行时（步数/Token/墙钟预算 + 数字接地）
│   │   ├── ask.py           #   统一入口兼容层；omni 开启后转 agents.run_omni_ask
│   │   ├── kernel.py        #   v9 单一事实来源内核（15 类单据/过账状态/实体注册表/日期与安全算式）
│   │   ├── request_frame.py #   v9 显式约束与安全护栏（负数/日期/单号/时间窗）
│   │   ├── runtime/         #   RunFSM / ExecutionBudget / RunTrace / ToolExecutor / CircuitBreaker / FactLedger / VerificationGate
│   │   ├── agents/          #   单核 Agent（single_core）+ 历史多域编排（router/planner/blackboard/profiles）
│   │   ├── actions/         #   确定性业务内核（schema / resolver / bill / finance / master / workflow / base）
│   │   └── tools/           #   55 个声明式 ERP 工具注册表 + 23 个模型可见工具（18 门面 + 5 原子工具）
│   ├── web/                 #   前端页面（ask / stage / dashboard / tasks / settings + action_editor*.js 等）
│   ├── config.example.json  #   配置模板；首启自动复制为 config.json（config.json 已被忽略）
│   └── .env.example         #   密钥模板；复制成 .env 后填真实值（.env 已被忽略）
├── jshERP-latest/           # 上游 jshERP 源码副本（Apache-2.0，含 deploy/ 编排）
├── docs/                    # 设计 / 部署运维 / 接口清单 / 失败案例 / ADR / 架构图与交互式浏览器
├── eval/                    # 冻结语料 + 跑分脚本 + 黑盒审计套件（audit_20261222/）
├── tests/                   # 651 项白名单执行 unittest + 115 条不变量 + 896 项 JS 状态机测试
├── start-all.sh             # 一键拉起：容器 + ERP 四容器 + Talk2Stock 服务
├── verify-local.sh          # 端到端验证：运行时 → 容器 → HTTP → 登录 → AI 链路
└── LICENSE                  # MIT（仅覆盖自研部分）
```

---

## 上游与许可

- **Talk2Stock 自研部分**（`app/`、`docs/`、`start-all.sh`、`verify-local.sh` 等）：**MIT**，见根目录 [`LICENSE`](./LICENSE)。
- **`jshERP-latest/`**：第三方开源项目 **jshERP（管伊佳 ERP，原名华夏 ERP）** 的源码副本，遵循其自身 **Apache License 2.0**（见 `jshERP-latest/LICENSE`）。上游快照来源：`https://gitcode.com/hualiruanjian/JSH_ERP`（快照 commit `de59390`）。
  > 注：网络上对 jshERP 的协议存在 Apache-2.0 / GPL-3.0 两种说法。**以实际收录副本的 `jshERP-latest/LICENSE`（Apache-2.0）为准。**
- Talk2Stock 仅通过 jshERP 官方 REST API 交互，**未修改上游源码**。
