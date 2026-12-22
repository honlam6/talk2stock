# Talk2Stock 架构决策记录（ADR）

> 本文件记录 Talk2Stock Agent 从早期录单原型（v4/v5）到 Clean V9 的关键架构决策：每条含背景、
> 决策、取舍理由与落地代码位置。**当前版本以 Clean V9（2026-12-23，ADR-31 收口）为准**；
> ADR-17~30 记录 v5→v6 的生产演进，ADR-1~16 为更早阶段的历史决策与证据，
> 保留以便追溯「为什么这样设计」。配套运行时证据见 `docs/失败案例与迭代证据-agent升级.md`
> 与 `eval/audit_20261222/`。

---

## ADR-1 · 手写 function-calling 循环，而非 OpenAI tools 协议

**背景**：问答要支持复合问题（「上月谁买得最多？他欠我多少？」），需要多步工具链。

**备选**：
- A. OpenAI function-calling（`tools` 参数 + `tool_calls` 返回）
- B. 手写 JSON 动作循环：LLM 输出 `{thought, tool, args}`，observation 回喂（**选定**）

**理由**：
1. 目标部署环境的端点协议支持参差（自建网关有替换 system、吞参数等行为），
   应用层循环对任意 OpenAI 兼容端点行为一致；
2. 每步 trace（thought/args/observation/耗时/token）天然可落盘，审计与前端
   回放不需要解协议层对象；
3. 预算控制（步数 + token）在应用层实现，与协议无关。

**代价**：动作 JSON 偶发畸形（靠 `_extract_json` 平衡括号剥离 + 错误观察回喂自愈）；
不享受协议层的工具调用微调红利。对 3-4 步的短链路场景，实测影响可忽略。

## ADR-2 · 从规则直答路由到统一业务 Agent（2026-11-20 修订）

**历史决策（保留为演进证据）**：高频无参数统计问句由正则直连确定性工具，
0 token；其余走 agent loop；接地失败退模板句。该方案适合早期「只读问答」，
但当问一问和录单被要求合并为唯一入口后，规则抢占会让大量用户请求绕开
模型的意图理解与纠错能力。

**当前决策**：主入口统一走 `run_agent`。规则函数不再决定路由，而是作为
`today_stats/month_stats/debts/...` 等确定性工具供模型调用。新增
「回答检查」步骤：final 若含观察之外的数据，先作为错误观察回喂模型重答；
仍失败才使用确定性模板。

**理由**：答辩要证明的是 Agent 能规划、使用工具、从失败中恢复，而不是把
高频问题预先写死。数字正确性不交给模型口头承诺，仍由工具观察和确定性
检查保证。

## ADR-3 · 结构化数据 tool-use，非结构化 BM25 —— 而非全场景 RAG

**决策**：库存/欠款/采销等结构化问答走工具调用 + 数字接地；操作文档与历史
单据检索走纯标准库 BM25（中文 bigram 分词）。

**否决向量 RAG 的原因**：
1. 结构化数字经检索块转述会丢精度且不可审计，违背「答案可追溯到 ERP 真实值」
   的项目承诺；
2. embedding 依赖外部 API 或本地模型，与「纯标准库自建、可离线」承诺冲突；
3. 文档/历史语料小（百级块），BM25 的可解释命中（相关度分数）比语义检索
   的黑盒相关性更符合课程评审的可验证性要求。

**诚实记录**（C8）：BM25 的价值在文档/历史增长后体现；当前演示库收益小。

## ADR-4 · 写入闸门用 HMAC 无状态令牌 + 持久化 nonce 黑名单

**决策**：confirm_token = base64(payload).HMAC，payload 含草稿哈希/过期/nonce；
一次性由 `data/used_tokens.jsonl` 黑名单保证（TTL 窗口自动清理）。

**替代了**：内存 dict（原实现）——服务重启全部待确认令牌失效、多进程部署
（gunicorn 等）不可用。

**取舍**：meta（原话/模型等审计上下文）随令牌自描述，token 变长（数百字节）
但换来自描述与跨进程可验；黑名单每 commit 追加一行，量级可忽略。

## ADR-5 · 主动澄清用规则检测而非 LLM 自判

**决策**：澄清触发条件（无明细/无数量/无往来单位/无单价）由确定性规则产生，
不花 LLM；澄清问题文案也是模板。用户补充回答复用既有多轮修正链路
（prev_draft 随输入回喂）。

**理由**：澄清的判断条件是结构性的（字段有无），LLM 自判反而引入不确定；
一条链路两种用途（修正/澄清补充），架构上零新增状态机。

**上限**：2 轮，超限自动 skip_clarify 出确认卡——防止无限追问烦人。

## ADR-6 · token 预算是防失控保险丝，步数预算才是主约束

**决策**：`DEFAULT_MAX_TOKENS = 40000`（远大于单步消耗）。

**教训来源（C3）**：曾设 6000，在网关 custom 模式（每请求固定注入 ~8.5K
人格提示词）下第一次 decide 后即熔断，模型被迫「预算已用完」式收尾——表面
是模型偷懒，实际是自设预算与网关固定成本冲突。保险丝的阈值必须按
「最差环境（有固定注入的网关）」校准。

## ADR-7 · SSE 流式过程展示（action 事件先于工具执行）

**决策**：`/api/ask/stream` 事件序 start → action（决策出工具、执行前）→
step（trace 落定）→ done。action 事件让前端在工具执行时即显示
「正在查询库存…」，而不是等执行完才补历史。

**实现约束**：纯标准库 `http.server` 下以 `Connection: close` 界定响应结束；
前端 fetch + ReadableStream 解析（EventSource 不支持 POST）；流式不可用时
自动降级普通一次性接口（老 WebView 保底）。

## ADR-8 · 用量计量：能精确则精确，不能则估算并标注

**决策**：流式请求带 `stream_options.include_usage`（网关 400 一次后记忆
降级），非流式读响应 usage；都拿不到按字符估算（×0.8 系数）且
`estimated: true` 落盘。每次调用（含 agent 每步、洞察一跳）都记
`data/usage.jsonl`，分 purpose 聚合。

**理由**：token 效率叙事必须有真实台账支撑；估算值不标注会污染对比实验
（C3 的排查正依赖台账的精确值区分网关固定注入）。

## ADR-9 · 问答全库只读视野 + 决策/生成分模型

**背景**：工具箱只有库存/单据统计/检索 9 个窄工具，「有多少个供应商」这类
问题模型无工具可用，只能在无关工具里空转 4 步后超时答不上来；要覆盖
「整个 ERP」不能再靠枚举专用工具。

**决策**：新增 `core/dbread.py`——`docker exec` 调 erp-mysql 容器内的 mysql
CLI（零第三方依赖），`sql_query` 只读查全库；表结构从 `information_schema`
动态读取并缓存注入 context（不硬编码表清单），`db_schema` 按需给字段与枚举
取值采样。护栏：单条 SELECT 校验 + 只读事务（`START TRANSACTION READ ONLY`，
MySQL 层拒绝任何 DML）+ 语句超时 + 200 行/单元格截断。写入仍只走官方 REST
API；高频主数据计数仍由模型选择 `master_count` 工具一步完成（2026-11-20 统一循环后规则预路由退出决策位，ADR-2 修订）。

**教训（F10）**：推理模型在 agent loop 里会烧掉上万 token 做思考，单步
120~170 秒甚至返回空正文；给决策类调用封 `max_tokens` 后仍不稳定，最终把
问答决策切到低延迟模型（`llm.agent_model`，登录者显式配的私有档案优先），
`parse` / `insight` 等长文本生成仍用用户选的档案。表结构与主数据只在第 1
轮注入，后续轮靠 observation 继续，避免重复长上下文引发过度思考。


## ADR-10 · 问一问 supervisor 化：写意图路由到草稿，写入仍归闸门

**背景**：问一问只会读不会写——用户在对话里说「给永辉卖50瓶可乐」，得到的
回答是「只能查询，录单请用对话录单入口」，把同一句话在两个入口各打一遍。
写能力是 agent 化最自然的下一步，但直接给 agent 写权限会推翻 C1-C4 全部
安全设计（自主写库 = 无人确认事件）。

**决策**：问一问的 agent loop 升级为 supervisor——新增 `draft_order` 工具
（ask.py），把录单意图路由到「草稿预览 + 逐单确认令牌」：内部复用对话录单
的 `llm.parse → draft.resolve → gate.issue` 同一条管线（core/draft.py 的
`prepare_bills`，三入口共用一份实现）。写权限边界在工具层划死：

- agent 自主性到草稿为止——工具绝不调用 `draft.commit`，token 与草稿内容
  哈希绑定，写入必须由用户在前端确认卡上确认（`/api/commit` 校验令牌）；
- prompt 单层约束不可信：改库存/删单据类文本即使被模型误路由进 draft_order，
  也在工具层用正则拒绝（防「把库存改成999」被解析成一张出货 999 的单）；
- 草稿载荷只走 draft 事件给前端，不进模型观察（省 token，防复述大 JSON）；
- final 里的数字仍受数字接地校验约束——观察摘要里带金额/数量，答案可追溯。

**后果**：前端 /ask 升级为统一「智能助手」入口（查账 + 起草一个对话流），
确认/改数/逐单提交直接复用 multi-entry 的 `showMultiPreview` / `commitBatch`
（同一套 UI、同一个闸门、同一种审计形状）；/new 表单模式保留为兜底。
放弃的方案：给 agent 直接挂 create_bill 写工具（推翻人工确认不变量，否决）；
前端把录单文本转跳 /new（体验割裂，且丢失对话上下文）。

## ADR-11 · 录单校验 agent：草稿出预览前过一个只读取证 loop + 操作员习惯记忆

**背景**：录单解析是「一次抽取 + 规则清洗」，缺单价时只能出规则话术追问、
没说仓库只能落配置默认仓——模型明明能查「这个客户上次多少钱、这个人习惯用
哪个仓」，却没被组织进流程。多步化是自然的升级，但让 agent 改单据内容
会破坏「草稿哈希绑令牌」的闸门不变量。

**决策**：`core/billcheck.py`——parse 之后、签令牌之前插入一个 max_steps=3 的
只读取证 loop（复用 run_agent 引擎，`prompt_template` 参数换提示词）：

- 工具全只读：`stock_check`（库存够不够）/ `last_price`（该往来单位该商品
  最近真实成交价）/ `habit_defaults`（操作员习惯仓库与价格）/ `party_history`
  （往来单位近况与欠款）；
- 校验结论走 `submit_verdict` 工具的 args 通道而非 final——结论里的 confidence
  等自报数字不属于 ERP 观察，走 final 会被数字接地校验整体退回（不变量不开洞）；
- 模型只能「建议」patch，写回是确定性代码（`apply_patches`）：白名单字段
  （depot/price）+ 置信度 ≥0.85 + 只补缺失不覆盖 + 越界拒绝；
- patch 落定后的草稿才签令牌——令牌仍与最终草稿哈希绑定，闸门不变；
- 习惯记忆 `core/habits.py`：commit 成功后沉淀（jsonl 只增不改），读侧按
  操作员聚合（本人无记录退全局口径），价格习惯倒序取最近一笔；
- 追问升级：agent 生成的自然语言追问优先，规则追问兜底；多单仍不跨单追问
  （multi-entry 设计决策不推翻），追问内容降级为确认卡上的提醒条；
- 校验失败/未配模型降级 skipped——校验是增益不是闸门，解析结果照常交付。

**实测教训（B2）**：REST `getDetailList` 不吐真实行单价（unitPrice null，
只有商品档案价快照 purchaseDecimal），last_price 改走 dbread 只读 SQL 直查
`jsh_depot_item.unit_price`——护栏（SELECT 白名单 + 只读事务）原样生效。

**证据**：`eval/billcheck_cases.jsonl` v1（4 条，含无历史价宁缺勿错用例）+
`eval/run_billcheck.py`；2026-11-16 实测 4/4，SSE 取证步骤逐个可见，patch
理由引用观察（「成品仓电池库存 70 节足够本单 10 节」）。

## ADR-12 · 导入修复 agent 与老板日报 agent（有界自主的两个新工位）

**背景**：multi-entry 把 AI 限制在三个有界位置（抽取/认列/一次映射修复环），
「需处理」行全留给人工；洞察/日报（insight.py）纯规则零自主。Agent 化的
空位在「修复」与「综合判断」——都不该碰数字与闸门。

**导入修复（P-C，core/repair.py）**：确定性变换核心不动（可单测、可复现），
修复 agent 只对 problems 行做只读取证（find_material / find_party /
search_history 历史原话），结论走 submit_verdict args 通道；写回白名单只有
item_name / party，qty/price 永远是 agent 不可触碰字段（数字正确性归确定性
变换），material_id 需过 material_by_id 存在性校验（点选直达语义）；
confidence < 0.85 只进建议（前端「采纳」按钮），≥0.85 自动写回后仍要过
resolve 重签令牌。自动修复环限 ≤10 行（超出说明映射坏了，该改映射）。

**老板日报（P-D，core/daily.py）**：全项目唯一「无人触发」的 agent——当日
懒触发 + 缓存（commit 成功后 invalidate，数据变了昨天的结论不再可信）；
agent 自主决定最值得说的 3~5 个点（8 只读工具 + submit_verdict），每个点的
detail 数字逐点过 numeric_grounded（编造即丢点，宁缺勿滥）；补货建议
suggest_drafts 剥价格、party 必须出现在观察里，落确认卡走闸门；LLM 失败
降级规则模板（数字全真）。仅管理员可见（老板视角，_handle 层门禁）。
实测教训：MAX_STEPS=5 会被「想多看一眼」烧满被迫降级 → 7 步（配合 `submit_verdict` 终结型工具，结论提交后立即退出不再浪费额外一轮 final）。

## ADR-13 · P4 规模欠款漏报的修复：三路尝试的完整证据链与 SQL 聚合终案

**问题（P4 open item）**：单类单据 >200 张时欠款合计漏老账（260 张真欠款实测
漏 23%）。REST `/depotHead/list` 的规模行为是根因，两条修复路线先后被实测否决，
最终落在「聚合数字直查 DB」。

**尝试一（2026-11-09，已回滚）**：时间窗二分 sweep——未收敛。本次重查根因：
`beginTime/endTime` 过滤器语义不稳定——压测态实测宽窗 [2000, 今天] 返回全量、
窄窗（无论按 oper_time 还是 create_time 划）返回 0 行，与两个字段都对不上，
按任何时间轴二分都无法收敛（本次以 30 窗口/0 截断的全量轨迹复证）。

**尝试二（本次，已废弃）**：`sweep_time_buckets` 纯函数递归塌缩（区间按天减半
保证终止 + 单日溢出诚实截断标记）。单测 5 例全绿，但在真 REST 上失效——
同一个窗口查询两次调用分别返回 200/400 行（自适应翻页 page2 间歇失效/整页
重复，list() 层 29aaf8d 的 currentPage/pageNo 重试也压不住），时间桶的前提
「同窗口结果确定」不成立。连同 `bills_window` 问一问工具一起废弃——宁可
不提供工具，不提供会在规模下悄悄给错数的工具。

**终案（core/report.py `_debt_sql`）**：欠款合计与 top 归因直查 DB（dbread
只读通道，ADR-9 同一条护栏链：SELECT 白名单 + 只读事务 + 截断）。口径：
欠款 = 表头 `total_price − change_amount`（与 stress_scale 真路径 ground
truth 同一公式），仅审计单计入，tenant 以登录用户子查询锚定。REST 路径
（all_bills 逐单 debt 累加）保留为 dbread 不可达时的降级——宁可老口径也不
空手。验收：压测态 `debt_pay_total = 15600.0` 与 gold 分毫不差（漏报 0），
top 归因正确；`summary`/看板/问一问 debts 工具同一数据源全部受益。

**方法论沉淀**：P4 两次「修复失败」都不是白做——每次都把根因边界往前推了一格
（11-09 证明翻页不可靠 → 本次证明时间过滤不可靠 + 翻页间歇失效会传染自适应
重试），最终把问题归类到「聚合 vs 明细」的架构分界：明细清单走 REST（分页
瑕疵可容忍、行级展示），聚合数字走 SQL（分毫不差、可被 stress 探针直验）。

## ADR-14 · 统一主入口与会话内草稿修正（2026-11-20）

**背景**：早期版本把「问一问」「对话录单」「图片导入」「Excel 导入」拆成多个入口；
问答主流程还保留规则直答抢跑。评审反馈功能完整但 Agent 化不足：录单像一次抽取，
问答像规则分发。

**决策**：
1. `/ask` 成为唯一主入口，桌面与移动端使用同一对话；
2. 所有自然语言请求都进入统一循环：意图理解 → 工具调用 → 观察 → 修正 → 答案或草稿；
3. 草稿是显式会话状态，允许「改成60瓶」「还是那家」式修正，但不保存可重放令牌；
4. 图片与 Excel/CSV 都进入同一草稿确认卡；表格列映射与修复保留专项 Agent；
5. 写入仍使用一次性令牌、内容哈希、审计与逐单确认。

**取舍**：不再以“0 token 规则直答”为主卖点。确定性统计仍是工具，何时调用由
模型决定；当模型选择错误时，工具错误和接地检查会把它拉回，而不是提前用规则
替代思考。

**证据**：
- `tests/` 200 项离线测试全绿；
- `eval/run_unified.py` 5/5（查询、统计、起草、澄清、危险请求）；
- 浏览器端到端：桌面与 390px 无横向溢出，草稿卡 → 确认层 → 写入状态闭环；
- 接口级写入 `00000000749` 后库存 0→1，随后通过 seed 恢复演示基线。

---

## ADR-15 · 补货数量交给确定性算法，诊断结论绑定调查链（2026-11-23）

**背景**：新增两项能力——智能采购建议（看板卡片 + 对话工具）与 AI 经营诊断
（多步调查）。两者都有同一个退化风险：把数字交给 LLM 猜、把看板数据复述一遍
当结论。

**决策**：
1. **补货量是纯函数**：日均净销量 ×（采购间隔中位数 + 覆盖天数）+ 安全库存 −
   （当前库存 + 在途未审采购量 `pending_qty`），向上取整（commit `77a9c36` 补齐在途扣减，避免重复下单）。LLM 只决定「建议哪些商品」，日报与采购草稿的数量一律取
   算法值；接口 `/api/procurement/draft` 只收商品 id 列表、**不收数量**，防草稿
   脱离可复算口径。
2. **安全库存口径修正**：预警阈值从 `material/list` 的 `lowDecimal`（schema 语义
   是「最低售价」，价格字段）改为 `jsh_material_initial_stock.low_safe_stock`
   （数量，material_id × 仓库，跨仓求和）；SQL 不可达降级为全局阈值。
3. **诊断结论绑定调查链**：每条 issue 必须声明 `evidence_steps`（工具步骤序号），
   证据数字只能来自这些步骤的观察（比全观察池更窄）；索引无效退全池并标 `lax`；
   全部被丢降级 `insight.insights()` 规则模板。
4. 零销量商品不催货（负库存提示盘点）；无历史供应商的商品不进草稿（不猜）。

**后果**：采购建议可在任何环境用同一公式复算；诊断与日报的差异有了结构证据
（模型必须真的下钻）；SQL/LLM 任一不可用时显式降级，不空转、不猜数。

**证据**：
- `tests/test_procurement.py` 8 项 + `tests/test_diagnosis.py` 5 项；全量
  `python3 -m unittest discover -s tests` 198 项全绿；
- 本地冒烟：`GET /api/procurement/suggest`、`POST /api/procurement/draft`、
  `POST /api/diagnose`、`POST /api/diagnose/stream` 路由均通，无 ERP/模型时返回
  中文降级提示；
- 设计口径全文见 `docs/智能采购与深度诊断设计.md`。

---

## ADR-16 · 事实与建议分离、终结型工具与智能快路径（2026-11-25）

**背景**：升级统一 Agent 与录单校验循环后，2026-11-24 完整链路评测暴露出两个退化：
1. **录单整单准确率从旧单跳 96.7%–98.3% 跌至 88.7%–91.5%**：根因是两股错误叠加——
   (a) `billcheck.apply_patches` 把历史价/习惯仓**静默写回**原草稿（覆盖用户原话未提的 `price=0` 和 `depot=""`），一旦操作员习惯文件积累历史记录就会系统性篡改未提仓库/单价的草稿；同时补丁缺少观察接地校验与单位一致性校验（易将「瓶」价错套到「箱」单）。
   (b) `SYSTEM_PROMPT v7` 存在 4 处真实抽取泄漏：编号商品名（如「商品17」）被拆成单价 17、模糊量词（「一批」「拿点」）被猜成 qty=1、省略往来单位时从 few-shot 示例串台复制「美宜佳」或单价 3.5。
2. **录单延迟飙升（parse 3.6s → 11.19s，/ask 起草 33.71s）**：
   (a) 即使单据 7 项核心要素全部齐全、高置信度，校验 Agent 仍无条件跑 2~3 轮 LLM 循环；
   (b) `submit_verdict` / `submit_diagnosis` 提交结论后 `run_agent` 仍多跑一轮无意义的 `final` 文本生成（或触发预算耗尽 `forced_final`）。

**决策**：
1. **事实与建议分离（Separation of Facts & Grounded Suggestions）**：
   - 抽取草稿（`drafts[]`）**永远忠实还原用户原话**，绝不静默覆写 `price` / `depot`；
   - `billcheck.apply_patches(..., observations=real_obs, apply_to_draft=False)` 强制对每个建议补丁做**观察接地校验**（建议价格必须出现在非 `submit_verdict` 工具观察的数字集合中，建议仓库必须出现在工具观察文本中）与**单位一致性校验**（`_tool_last_price` 优先精确 `material_id` 匹配并比对单位，不一致时标 `unit_mismatch` 拦截）；
   - 通过校验的高置信补丁存入 `check.patches_suggested`，在前端确认卡（`/ask` 与 `/new`）渲染为带证据理由的**一键采纳 chip**，点击后再写回草稿并触发重新预览重签令牌；追问文案也自然融入查到的参考价。
2. **终结型工具（`terminal: True`）**：`run_agent` 支持终结型工具标记；`billcheck` / `daily` / `repair` 的 `submit_verdict` 与 `diagnosis` 的 `submit_diagnosis` 执行成功后立即收尾退出，每轮立省 1 次无效 LLM 往返，杜绝多余 `forced_final`。
3. **确定性快路径 + 完整 Agent 慢路径**：要素齐全且高置信度的单据在 `billcheck` 内直接走确定性 `stock_check` + `habit_defaults` 预检（0 额外 LLM 调用，仍保留真实库存风险与步骤轨迹）；凡缺字段/缺单价/低置信/有解析问题，立即进入完整 `max_steps=4` 多步校验 Agent 循环。
4. **提示词升级 `v8-20261125` 与复合问句显式拆解接入**：堵死示例串台、编号拆价、模糊量词猜 1 三个漏洞；将已写好但未接入的 `ask._compound_hints()` 修复「还有多少」误拆后正式接入主循环，同时把 `master_count` 注册进 `ask._tools()`。

**实测证据（2026-11-25，OpenRouter `deepseek/deepseek-v4.1-flash-1017`，本地种子库）**：
- **71 条录单完整链路**（`eval/run.py --full-chain --tag v8-stabilized-20261125`）：**71/71 = 100.0%** 整单全对、**0 幻觉**、**0 报错**，均值延迟 **11.19s → 4.92s（提速 56%）**，p95 **19.07s → 16.19s**；
- **校验 Agent 专项**（`eval/run_billcheck.py`）：**4/4 = 100.0%**（b1–b3 均产出接地参考价建议，b4 无历史价严守宁缺勿错）；
- **34 条问答全量**（`eval/run_ask.py`）：**33/34 = 97.1%**（`agent` 100%、`compound` **67% → 100%**、`boundary` 100%，均值延迟 **5.39s** / p95 **9.22s**）；
- **统一 Agent 冒烟**（`eval/run_unified.py`）：**5/5**，其中起草延迟 **33.71s → 10.24s（提速 70%）**，澄清延迟 **29.05s → 11.81s（提速 59%）**；
- **离线回归测试**：25 个模块 **236/236 全绿**（新增 17 项回归测试覆盖终结工具、观察接地、单位一致性、并发 nonce 原子防重放、分档案 `_quirks` 隔离、64KB 历史分块与服务端修复项）。

---

## ADR-17 · 声明式工具注册表替代硬编码字典（2026-12，Omni v5 起；v6 沿用）

**背景**：原 `ask._tools()` 在单函数内硬编码 17 个工具，随着扩展至采购/销售/零售/仓储/财务/主数据/报表/单据流转全业务域，硬编码字典无法支持权限裁剪、结构化 Schema 与启动自检。

**决策**：拆分为 `app/core/tools/` 包，通过 `ToolRegistry` + `@register_tool(...)` 声明式注册每个工具的 `name / domain / domains / desc / args_schema / risk / permission / read_only / mutates / core / compact_schema / terminal_on_draft / examples / aliases`。启动或单测调用 `REGISTRY.self_check()` 校验重名、Schema 合法性及风险一致性，严禁注册 `L4` 工具。v5 为 53 个工具，v6 扩展为 54 个；Clean V9 当前注册表 **55 个工具**（38 L0 / 10 L1 / 6 L2 / 1 L3），模型可见 **23 个**（18 个领域门面 + 5 个独立强必填原子工具；默认 L1 挂载 22 个，L3 `draft_void` 需管理员开启）。

**落地代码**：`app/core/tools/__init__.py`（`ToolRegistry` / `ToolSpec` / `register_tool` / `self_check`）、`app/core/contracts.py`（`ToolMeta`）。

## ADR-18 · 分层域路由替代扁平 BM25（2026-12，Omni v6，重大修订）

**背景**：v5 将全量工具塞入扁平 BM25 检索，并以 `core=True` 固定核心工具、用写意图正则门控写工具。工具扩展到 55 个后，这会让无关工具挤占上下文、把写工具误杀或误放，也无法保证域内全量召回。

**决策**：
1. **专家域全量注入**：`ToolRegistry.for_domain()` 按 `ToolSpec.domains` 返回该域权限允许的全部工具；`include_writes=False` 时只返回 L0 只读工具；`retail` 归一化为 `sales`。Mode A 单域专家默认挂载轻量 `escalate_routing` 逃生工具。
2. **BM25 仅作未知域兜底**：`ToolRegistry.route()` 只服务 `core` / 未识别域；保留 BM25 分数阈值（最高分 × 0.35），不再整域倾倒、不补位填充；无关问句只回落只读核心工具。
3. **禁止写意图正则门控**：工具可见性只由域归属、`step.mode` 与 `check_tool_allowed` 决定，不再按问句关键词屏蔽写工具（AGENTS R11）。
4. **消除 core 占坑**：`route()` 只把只读 `core` 工具作为安全网放在 BM25 命中之后；`internal` 元工具不占检索槽位；`omni.max_tools_injected` 默认 12（上限 32）。
5. **域档案一致性**：`profiles.py` 的 `write_tools` 白名单与 `ToolSpec.domains` 一致，启动/单测可校验越界写工具；`_filter_domain_specs` 在子 Agent 启动前再次剔除越界写工具。

**落地代码**：`app/core/tools/__init__.py`（`route` / `for_domain` / `self_check`）、`app/core/agents/router.py`（`classify_fast` / `route_request` / `reroute_after_escalation`）、`app/core/agents/profiles.py`（`DOMAIN_PROFILES` / `validate_profiles`）、`app/core/agents/__init__.py`（`_select_specs` / `_filter_domain_specs`）。

## ADR-19 · L0–L4 风险分级写入边界（2026-12，Omni v5；v6 增量强化）

**背景**：ADR-10 仅覆盖新建草稿，无法承载票据修改、审核、作废、主数据维护与批量操作；v6 又发现期初余额、只读汇总字段、商品序列号/批次/单位组与多单位改价可被静默篡改。

**决策**：
- **默认最小权限**：`omni.write_levels` 默认仅 `["L1"]`，`omni.allow_l3_admin=False`；L2/L3 必须由管理员显式开启。
- **L0 只读**：查询、报表、导出、诊断；所有数字必须过 `numeric_grounded` 数字接地校验，错误观察也要进入审计轨迹。
- **L1 新建**：15 类出入库/盘点单、6 类财务单与主数据新建；只能产出待确认草稿，经人工确认卡 + Gate v2 一次性令牌写入。
- **L2 变更**：审核/反审核、强制结案、修改未审核单、修改/启停主数据；必须有非空 `before` 快照、`diff`、原因与动作级按钮权限（`ACTION_BTN_REQUIRED`）；提交时 fail-closed 现查 `live_before`，异常或哈希不一致在消费 nonce 前拒绝。
- **L3 高危与敏感升级**：作废/逻辑删除未审核单，或批量操作影响记录数超过阈值（默认 5，硬上限 50）自动升级 L3；`initialAmount`、`beginNeedGet`、`beginNeedPay` 修改自动升 L3；商品 `enableSerialNumber` / `enableBatchNumber` / `unitId` 修改前查库存与流水，有库存/流水硬拒，零库存零流水升 L3。L3 仅限已登录且经鉴权的管理员 + 逐字 `confirm_code` + fail-closed 乐观锁；附带不可逆风险提示。
- **L4 永久禁止**：用户/角色/租户/密码/系统配置写入、物理删表、绕过审核；工具层禁止注册，路由入口正则硬拒绝。

**落地代码**：`app/core/actions/schema.py`（`MASTER_FIELD_SCHEMAS` / `normalize_master_fields` / `check_material_guard` / `DEPOT_NAME_MAX`）、`app/core/actions/base.py`（`apply_batch_escalation` / `validate_action_draft` / `HARD_REQUIRED`）、`app/core/perms.py`（`check_tool_allowed` / `check_action_allowed`）、`app/core/gate.py`（`issue_v2` / `check_v2`）、`app/core/agents/router.py`（`L4_DENY_RE`）。

## ADR-20 · 通用 ActionDraft v2 与交互契约（2026-12，Omni v6，升级 v2）

**背景**：v5 的 ActionDraft 只能承载单据字段，无法表达财务、主数据、审核/作废、可编辑操作与实体解析；前端无法知道哪些字段可改、哪些值来自观察或建议。

**决策**：
1. 以 `ActionDraftV2` 冻结 14 类 `kind` 的共享结构：`id / kind / domain / risk / title / semantic_key / target / payload / before / diff / reason / summary / editable_fields / field_provenance / suggestions / dedupe_hits / warnings / errors / confirm_code / reverse_hint / ops`。`to_dict()` 是 v5 草稿键的超集，旧消费者保持兼容。
2. **统一澄清对象** `ClarificationRequest`：`status="needs_clarification"`、`confirm_token=""`、无 `before`/`confirm_code`；只携带 `missing_fields[]`、`candidates[]`、`suggestions[]` 与 `partial_payload`。14 类操作的关键交易要素由 `HARD_REQUIRED` 表约束，缺项绝不生成可提交草稿。
3. **零信任补丁** `patch_action()`：丢弃客户端 `before`/`before_hash`/`risk`/`confirm_code`/`diff`/`errors`/`warnings`；改商品名解锁 `material_id`、改交易对手解锁 `organ_id`，只改数量/单价保留锁定；L2/L3 重新现查 `live_before` 并重算风险与 `before_hash`。
4. **语义幂等**：14 类操作生成 `semantic_key`；`bill.create` 含 `oper_time[:10]` 与两位小数单价，`finance.create` 含 `bill_time[:10]`；`dedupe_hits[]` 只做重单预警，不阻断人工确认。
5. **字段来源**：`field_provenance` 区分 `user_explicit` / `system_default` / `resolved_master` / `computed` / `history_suggestion` / `patched`；历史参考只进 `suggestions[]`，绝不静默覆盖用户原话。

**落地代码**：`app/core/contracts.py`（`ActionDraftV2` / `ClarificationRequest` / `ActionSlot` / `FIELD_PROVENANCE` / `ZERO_TRUST_DROPPED_KEYS`）、`app/core/actions/base.py`（`make_action_draft` / `semantic_key` / `HARD_REQUIRED` / `patch_action`）、`app/core/actions/__init__.py`（`resolve_action` / `prepare_action` / `execute_action`）、`app/core/gate.py`（`issue_v2` / `check_v2`）、`app/core/dedupe.py`（`attach`）。

## ADR-21 · 三模态运行时与 Typed DAG Blackboard（2026-12，Omni v6，重大修订）

**背景**：v5 用串行字符串拼接多个子 Agent，前序事实靠 `note` 或截断 JSON 传递，既会丢结构化字段，也无法表达依赖、并行与部分失败。

**决策**：
1. **Mode A（单域专家）**：`RouteDecision.mode="single"`，`for_domain()` 全量注入该域工具 + `escalate_routing`；单域数据问题一次或少量工具完成。
2. **Mode B（分析专家）**：`RouteDecision.mode="analytics"`；只注入 `schema_index`（≤800 字符）与精简上下文，完整字段通过 `db_schema` 懒加载，默认不注入全库 DDL。
3. **Mode C（DAG 编排）**：合并式 Router/DAG Planner 单次 LLM 调用同时完成域路由与 1–4 步拆分（`decision_max_tokens=1200`，`omni_plan` 墙钟 30s）；`depends_on` 只能引用前序步骤，`validate_plan` 严格校验域白名单、只读域禁写与步骤编号。
4. **波次并发**：按 `depends_on` 计算拓扑波次；`omni.max_wave_parallel` 默认 6、硬上限 12；同波次仅在不超过 1 个写步骤时并行，写步骤串行；使用 `ThreadPoolExecutor` + `contextvars.copy_context()`，同波次按 step 编号确定性提交。
5. **`RunBlackboard`**：线程安全汇总 `StepArtifact`，按依赖边注入已核实事实；序列化必须为完整可解析 JSON，超预算按 `resolved_entities > notes > 数值摘要` 整项取舍，绝不截断 JSON；Mode A 逃生前的事实可迁移到重路由后的路径。
6. **修订快路径**：`active_actions` 存在时走独立 `mode="revision"` 的 4 级定址（显式指代 → 字段亲和 → 单活槽位 → 歧义保护），多同类草稿歧义时返回澄清，不猜测目标。
7. **多槽位**：`ActionSlot` 标准化 `slot_index / kind / domain / status / action_draft / clarification / partial_failures`；局部修订只重签目标槽位，其余槽位完好保留。

**落地代码**：`app/core/contracts.py`（`RouteDecision` / `StepArtifact` / `ActionSlot`）、`app/core/agents/router.py`（`classify_fast` / `route_request` / `reroute_after_escalation` / `resolve_revision_target`）、`app/core/agents/planner.py`（`plan_with_llm` / `validate_plan` / `normalize_plan` / `plan_task`）、`app/core/agents/blackboard.py`（`RunBlackboard` / `artifact_from_agent_result`）、`app/core/agents/__init__.py`（`_compute_waves` / `_run_dag_plan` / `_run_single_with_escalation` / `_run_revision` / `run_omni_ask`）、`app/core/agents/profiles.py`（8 个业务专家 + `system` 助手，`retail` 归一 `sales`）。

## ADR-22 · 双协议工具决策与空输出自愈（2026-12，Omni v6，增量强化）

**背景**：不同 OpenAI 兼容网关对原生 `tools` 协议支持参差；部分思考模型在流式响应中长时间无正文，或在 `tools` 协议下返回 200 但静默忽略工具调用。

**决策**：
1. **原生 `tools` 优先**：`native_tools="auto"|"on"|"off"`；`auto` 先尝试标准 OpenAI tools，`on` 强制原生，`off` 直接走手写 JSON。
2. **无缝回落**：网关不支持 `tools`、返回 200 但无 `tool_calls`、或输出未接地时，记录 `no_native_tools` quirk 并回落 ADR-1 手写 JSON 循环；`auto` 不把协议缺陷暴露给用户。
3. **单轮只读并发**：原生协议允许同一轮多个只读工具经 `erp.parallel` 并发执行；所有 `draft_*` 写草稿工具始终串行，仍只产出待确认草稿。
4. **空输出自愈**：空文本先提额到 `EMPTY_RETRY_MAX_TOKENS=3000` 重试 1 次；仍空则 `ok=False / LLM_EMPTY_RESPONSE`，绝不伪造 `ok=True`；原生模式连续空响应可切 JSON 再试一次。
5. **统一接地**：两种协议都过 `numeric_grounded`；连续同参重复调用复用缓存观察并提示收尾，写工具不因协议不同而绕过 Gate。

**落地代码**：`app/core/llm.py`（`_chat_with_tools` / `NativeToolsUnsupportedError` / `_stream_timeouts`）、`app/core/agent.py`（`run_agent` / `_run_agent_native` / `_run_agent_json` / `_EmptyResponseError` / `_empty_failure`）。

## ADR-23 · 延迟签发与全链路零令牌持久化（2026-12，Omni v5；v6 增量强化，WP-A6/WP-5）

**背景**：定时巡检任务（库存补货、逾期催收、月结对账、日报）在无人值守时生成草稿并写入待确认队列 `pending_tasks.json`，管理员可能在数小时甚至数天后才到任务中心审批。若在入队时即签发 `confirm_token` 并落盘：一方面令牌默认 30 分钟过期，审批时必然失效；另一方面草稿中的 `before` 快照可能已陈旧，落盘令牌还扩大了凭证暴露面。

**决策**：
1. **入队不存令牌**：`scheduler.enqueue()` 仅保存 `action_draft` 元数据，强制置 `confirm_token=""`，绝不落盘有效写入令牌；
2. **审批前实时刷新再签发**：管理员点击确认前，前端调用 `POST /api/v2/tasks/refresh`，服务端按当前最新 ERP 状态重新 `resolve` / 拉取 `live_before`、与入队快照做 diff 对比，并仅在此时签发新鲜的短期一次性 `confirm_token`；若关键字段与入队时有变化，前端先展示变更 diff 要求二次确认；
3. **7 天自动过期与按周期执行**：超过 7 天未处理的队列项自动转入 `expired` 状态（不再允许直接提交）；四个巡检任务按 `JOB_SCHEDULE` 各自独立周期（库存预警 6h、逾期催收 24h、日报每日一次、月结对账每月 1 日）运行并记录 `scheduler_state.json` 与 `job_run` 事件审计。
4. **全链路零令牌持久化（v6 增量）**：前端 `localStorage` 写盘与后端 `conversations.py` 的 `actions[]` / `action_slots[]` / `clarifications[]` / `plan` 统一递归剥离 `confirm_token`；`/api/v2/tasks/refresh` 支持 `payload_override` 现场重签，令牌永不回传落盘。

**落地代码**：`app/core/scheduler.py`、`app/core/conversations.py`（`_strip_tokens` / `_lean_action` / `_lean_clarification` / `_lean_plan`）、`app/server.py`（`/api/v2/tasks/refresh`）、`app/web/ask.html`、`app/web/tasks.html`。

## ADR-24 · Abstain-First 域路由与单域逃生重路由（2026-12，Omni v6 新增）

**背景**：快速关键词分类在双身份往来单位、无方向词的「退货/对账/调账」、隐式复合请求与多域请求上容易误判；若强行选择单域，会把问题交给错误的专家 Agent。

**决策**：
1. **Abstain-First**：`classify_fast()` 遇到空文本、歧义词无方向、双身份实体、隐式复合、多域命中或零高置信命中时一律 `abstain=True`，交给合并式 LLM Router/DAG Planner。
2. **分析域保护**：受仓库/客户行级数据权限限制的用户不使用 `analytics` 自由分析，改走 `report` 或声明式只读工具。
3. **单域逃生**：Mode A 自动挂载 `escalate_routing(reason, suggested_domains)`；当前专家发现错域时声明原因与建议域，编排层最多自动重路由 1 次，防死循环。
4. **固定拓扑兜底**：LLM/Planner 失败时 `keyword_fallback` 按 `report → analytics → system → inventory → sales → master → purchase → finance → workflow` 排序，读域恒在写域前；写步骤可带 `optional_condition`，阴性条件不误起草。
5. **专家域**：`profiles.py` 提供 purchase / sales / inventory / finance / master / report / workflow / analytics 八个业务专家，另设 `system` 只读助手；`retail` 归一 `sales`；每个专家都有 `write_tools` 白名单与专属业务规则。

**落地代码**：`app/core/agents/router.py`（`classify_fast` / `_find_ambiguous_word` / `_find_dual_identity` / `_IMPLICIT_COMPOUND_RE` / `reroute_after_escalation`）、`app/core/agents/profiles.py`（`DOMAIN_PROFILES`）、`app/core/agents/__init__.py`（`_run_single_with_escalation` / `_extract_escalation_signal`）、`app/core/tools/__init__.py`（`escalate_routing`）。

## ADR-25 · 懒加载 SQL 上下文与 Append-Only 前缀缓存（2026-12，Omni v6 新增）

**背景**：v5 每次提问无条件注入约 6,714 字全库 MySQL DDL 与大量无关主数据，单轮 13K+ token；如果动态内容进入 system 消息，还会破坏跨请求 KV Prefix Cache。

**决策**：
1. **system 100% 静态**：`agent.py` 的 `_STATIC_LOOP_SYSTEM` / `_NATIVE_SYSTEM_BASE` 只含固定指令；动态上下文只进入 `messages[1] (user)`。
2. **非 SQL 专家 0 字节 DDL**：`context_builder.build_compact_context()` 默认不 import `dbread`，不注入任何建表 DDL；只注入当前日期、默认仓与按 2-gram 命中的 Top-K 主数据（总长约 300 字）。
3. **SQL 懒加载**：Mode B / analytics 才注入 `schema_index()`（≤800 字符的表名 + 一句话索引），完整字段由 `db_schema` 按需查询；`schema_index` 主表优先、超预算先丢描述、绝不丢核心表名。
4. **Append-Only 写入即定型**：工具观察首次入栈时一次性裁剪（≤20 行、≤1500 字），历史消息永不回改；完整观察仍留在内存 `observations[]`，保证数字接地审计不受裁剪影响。
5. **缓存友好布局**：`messages[0]` 静态、`messages[1]` 动态、后续只追加，确保前缀缓存可复用；包含 `confirm_token` 的字段在上下文构造前即剥离。

**落地代码**：`app/core/context_builder.py`（`build_compact_context` / `contains_sql_ddl`）、`app/core/dbread.py`（`schema_index` / `INDEX_MAX_CHARS=800`）、`app/core/agent.py`（`_STATIC_LOOP_SYSTEM` / `_NATIVE_SYSTEM_BASE` / `_ingest_obs_for_llm` / `_compact_context_block`）、`app/core/agents/__init__.py`（`_sticky_for_specs`）。

## ADR-26 · 确定性业务内核与 Java DTO 字段白名单（2026-12，Omni v6 新增）

**背景**：jshERP Spring Boot 对未知/错名 JSON 字段常静默忽略并返回 200，模型传 `phone_num` 会产生「假成功」；只读汇总字段、期初余额、多单位价格与序列号/批次/单位组变更若不过确定性护栏，会直接破坏账实一致性。

**决策**：
1. **8 大主数据白名单**：以 `MASTER_FIELD_SCHEMAS` 约束 supplier / depot / material / account / person / in_out_item / unit / category，字段名全部对照 `jshERP-latest` 实体源码的 Java camelCase；未知字段硬拒，不依赖后端静默忽略。
2. **别名规范化**：`phone_num → phoneNum`、`联系电话 → telephone`、`remark → Supplier.description`、`purchase_price → meList.purchaseDecimal` 等别名先经 `_norm_key` 归一，再映射到 Java 字段。
3. **只读字段硬拒**：`currentAmount` / `allNeedGet` / `allNeedPay` / `advanceIn` 由单据流水计算，禁止直接修改；`initialAmount` / `beginNeedGet` / `beginNeedPay` 允许但自动升 L3。
4. **多单位改价护栏**：商品 `meList` 多于一行时，修改价格必须用 `unit` 或 `barCode` 精确定位；两者都缺失或无法唯一命中时返回 `ClarificationRequest`，绝不静默改默认行。
5. **序列号/批次/单位组护栏**：修改 `enableSerialNumber` / `enableBatchNumber` / `unitId` 前查当前库存与历史流水；有库存或流水硬拒，零库存零流水升 L3；商品建单的 `meList` 与 `stock` 作为结构化透传字段处理。
6. **行级确定性重算**：单据/财务单的 `header_ops` 与 `item_ops` 绑定 `depot_item.id` / `account_item.id`，重算 `materialId` / `barCode` / `depotId` / `allPrice` / `totalPrice` / `changeAmount`，严守 jshERP 正负号口径。

**落地代码**：`app/core/actions/schema.py`（`MASTER_FIELD_SCHEMAS` / `normalize_master_fields` / `check_material_guard` / `_match_me_row`）、`app/core/actions/master.py`、`app/core/actions/bill.py`（`apply_ops_to_state` / `resolve_bill_update`）、`app/core/actions/finance.py`（`apply_ops_to_state` / `resolve_finance_update`）、`app/core/erp.py`。

## ADR-27 · 多槽位统一编辑状态机与真行级并发合并（2026-12，Omni v6 新增）

**背景**：v5 前端只能只读查看确认卡，多草稿无法局部修订；历史草稿恢复或他人先改后，客户端回传的 `before`/`risk` 可能陈旧或伪造，直接覆写会造成静默丢改。

**决策**：
1. **统一编辑状态机**：`action_editor_core.js` 覆盖全部 14 类 ActionDraft，维护多槽位、字段编辑、行级 `header_ops`/`item_ops`、`patchSeq` 防乱序竞态、L2→L3 动态确认码与 `ClarificationRequest` 交互；DOM 渲染层只负责视图。
2. **UI 零信任 Patch**：`POST /api/v2/action/patch` 丢弃客户端 `before`/`risk`/`confirm_code`/`diff`，服务端重新 `resolve` + `prepare_action` 并重签令牌；改商品名解锁 `material_id`，改交易对手解锁 `organ_id`。
3. **真行级合并**：`POST /api/v2/action/refresh` 现查 live 状态，调用 `merge_concurrent_ops()`：
   - 目标已删除/已审核/已完成 → `obsolete`；
   - 他人只改不同字段/不同行 → 在我的操作上精确重放，`auto_merged_disjoint`；
   - 他人改了同一表头字段或同一 `item_id` → `conflict_requires_choice`，返回 `base / live_by_other / yours` 三方对照，禁止静默覆写。
4. **多槽位局部修订**：`active_actions` 按显式指代/字段亲和/单活槽位/歧义保护 4 级定址；局部修订只更新目标槽位，其他槽位的草稿、澄清与失败状态保留。
5. **令牌纵深剥离**：前端持久化草稿、后端 `conversations.py` 写盘均在递归层面删除 `confirm_token`；恢复历史后必须刷新重签，不能重放旧令牌。

**落地代码**：`app/core/actions/base.py`（`patch_action` / `merge_concurrent_ops`）、`app/server.py`（`/api/v2/action/patch` / `/api/v2/action/refresh` / `/api/v2/tasks/refresh`）、`app/web/action_editor_core.js`、`app/web/action_editor.js`、`app/web/ask.html`、`app/web/tasks.html`、`app/core/conversations.py`（`_strip_tokens`）、`app/core/contracts.py`（`ActionSlot` / `MERGE_STATUSES`）。

## ADR-28 · 双通道行级数据权限与 URL 动态按钮隔离（2026-12，Omni v6 新增）

**背景**：v5 把 `RoleFunctions` 的所有 `btnStr` 扁平合并，跨菜单按钮可越权；`jsh_depot_head` 没有 `depot_id` 列，REST 共享后台会话也不会替前端过滤仓库/客户；权限回收后旧缓存仍有最长 60s 越权窗口。

**决策**：
1. **动态菜单域映射**：`fetch_function_url_map()` 读取 `/function/list` 的 `jsh_function(id,url)`（失败回落 65 条默认映射），按 URL 前缀确定性归到 purchase / sales / inventory / finance / master / report / system；`PermissionContext` 同时保留 `btn_by_fun`、`domain_btn_codes` 与兼容 `btn_codes`，按动作/工具所属域精确验按钮权限。
2. **缓存收敛**：权限读缓存 TTL 从 60s 降至 **15s**；登录/登出/管理员改角色配置时 `invalidate_permissions()` 主动清缓存；L2/L3 `execute_action` 提交前 `resolve_permissions(force=True)` 现查，实现 0 秒权限撤销窗口。
3. **SQL 3 维度过滤**：`sql_depot_item_clause()` 约束 `jsh_depot_item.depot_id`（调拨另含 `another_depot_id`）；`sql_depot_head_clause()` 用 `EXISTS` 子查询约束表头；`sql_customer_clause()` 只约束客户，绝不误杀供应商/采购单。白名单为空返回 `AND 1=0`，缺维度键 fail-closed。
4. **REST 双层过滤**：请求前 `check_rest_params()` 拒绝显式无权仓库/客户；返回后 `filter_rest_rows()` 逐行裁剪，缺 `depotId`/`organId` 或越权的行丢弃；聚合型 REST 无法安全拆分时拒绝受限成员。
5. **MCP 最小权限**：默认不暴露 `sql_query` / `db_schema`，仅 `omni.mcp_allow_sql=True` 且管理员档案才开放；L2/L3/L4 永不暴露。

**落地代码**：`app/core/perms.py`（`DEFAULT_FUNCTION_URLS` / `domain_of_url` / `fetch_function_url_map` / `PermissionContext` / `check_action_allowed` / `sql_depot_item_clause` / `sql_depot_head_clause` / `sql_customer_clause` / `check_rest_params` / `filter_rest_rows`）、`app/core/actions/__init__.py`（`execute_action` 的 `force=True`）、`app/core/mcp_server.py`（`allowed_mcp_specs`）、`app/server.py`（`/api/v2/action/patch` / `/api/v2/action/refresh` 的 L2/L3 现查）。

## ADR-29 · 运行时韧性：思考心跳保护熔断、空返回自愈与精准幂等（2026-12，Omni v6 新增）

**背景**：思考/推理模型在 30–60s 内可能只发 `reasoning_content` 或 SSE 心跳；旧超时误杀正常思考，超时后回落阻塞非流式又会叠加延迟；空响应若被当成 `ok=True` 会伪造「查询了 N 步」。

**决策**：
1. **四段式流式超时**：建连 8s、首块（思考模型 35s / 普通 15s）、块间 25s、总墙钟 60s；Planner 总墙钟 30s。任何到达行（含 SSE 心跳与 `delta.reasoning_content`）刷新活跃计时，首字节写入 `ttfb_ms`。
2. **快速熔断**：超时、5xx、429、流中断最多短退避重试 1 次；超时/中断**禁止**叠加阻塞非流式兜底；仅在协议不兼容（400/404/422）时允许非流式，且受 `NON_STREAM_TIMEOUT=60s` 限制。
3. **空输出自愈**：空文本提额到 3000 tokens 重试 1 次；原生 `tools` 模式仍空则 `auto` 模式切手写 JSON 再试；耗尽后返回显式失败 `LLM_EMPTY_RESPONSE`，绝不以成功吞掉。
4. **精准幂等**：`semantic_key` 保留业务差异维度（`bill.create` 的 `oper_time[:10]` 与两位小数单价、`finance.create` 的 `bill_time[:10]`），只忽略易被模型微调的备注/id；跨步按 `semantic_key` 去重，避免合法多单被误吞。
5. **可观测**：`meta` 记录 `empty_retries`、`ttfb_ms`、`protocol`、`llm_calls`、`deduped_count`，发布验收必须据此报告，不以单次成功掩盖长尾。

**落地代码**：`app/core/llm.py`（`CONNECT_TIMEOUT` / `FIRST_CHUNK_TIMEOUT` / `INTER_CHUNK_TIMEOUT` / `WALL_TIMEOUT` / `PLANNER_WALL_TIMEOUT` / `NON_STREAM_TIMEOUT` / `_stream_timeouts` / `_iter_sse_lines` / `_post_retry` / `_chat_with_tools`）、`app/core/agent.py`（`_EmptyResponseError` / `_empty_failure` / `_run_agent_native` / `_run_agent_json`）、`app/core/actions/base.py`（`semantic_key`）、`app/core/dedupe.py`。

---

## ADR-30 · 确定性商业级运行时层：FSM、三维预算、六级工具中间件与混沌实证（2026-12，Omni v6 生产加固）

**背景**：在真实商业与大规模数据场景下，纯依赖 LLM 自由决策循环存在 5 类生产风险：① 单次 LLM 抽风（错传参数、空值占位或越权尝试）直接引爆工具异常或触发多轮空转；② 路由错配后在两域间互相踢皮球或重复调同一工具形成死循环；③ 工具超时或上游故障在并发线程/DAG 中引发级联超时与脏草稿；④ 多线程/多进程并发提交同一 `confirm_token` 存在 TOCTOU 重放竞态；⑤ 缺乏结构化 Trace 难以在 1 分钟内定位故障根因。

**决策**：
1. **显式有限状态机 `RunFSM` 与全链路 `RunTrace`**：为每次请求维护显式单调状态机（`INIT → CLASSIFY → PLAN → EXECUTE_STEP → VERIFY → FINALIZE / CLARIFY / DEGRADED / REJECTED`）与强校验转移表，禁止非法回退或伪成功；`RunTrace` 记录完整决策流、每步工具入参/出参、耗时、状态转移历史与预算消耗快照。
2. **三维预算熔断 `ExecutionBudget`**：同步受控于步数上限（单域/DAG）、全请求 Token 池（默认单域 12,000 / DAG 20,000）与墙钟超时（默认单域 45s / DAG 90s）；结合反踢皮球与同参连续重复调用收敛机制（`>=4` 次强制阻断），任一维度耗尽立即优雅降级。
3. **六级工具执行中间件 `ToolExecutor`**：全部工具调用统一穿过 6 级确定性管道——① Schema 预校验（`validate_tool_args`：包含 6 类制单工具嵌套 `items` 对象字段校验、只读别名检查与非必填空值/`""` 自动清理，严格拒绝必填空值/类型错乱）→ ② L4 硬禁与权限实时检查 → ③ 滑动窗口熔断器 `CircuitBreaker`（只读工具连续故障自动半开/熔断）→ ④ 线程级超时隔离 → ⑤ 只读工具指数退避重试与**写工具 0 重试铁律** → ⑥ 统一结构化错误封装。
4. **`VerificationGate` 确定性核验**：回答放行前统一经过数字接地校验、幻觉“已写入/已审核完成”声明拦截（防止无有效写工具结果时口头伪造成功），并对单域澄清问句（含 `?`/`？`）与 `_FAILURE_FALLBACK_RE` 失败降级文案做语义保护，避免 DAG 后置摘要覆盖真实诊断结果。
5. **跨进程防重放闸门与 DAG 上游短路**：`gate.py` 使用 `fcntl.flock` 文件锁把令牌验签与 `used_tokens.jsonl` 黑名单写入合为临界区（8 线程并发重放精确 1 成功 7 拒绝）；DAG 某一步关键失败时，依赖它的下游步骤按 `UPSTREAM_FAILED` 确定性短路，杜绝“前步查无单据/报错，后步继续凭空建单”。
6. **复杂度自适应推理档位与自动化混沌实证**：常规读写/明确单据任务走 `minimal` 推理强度降低延迟与 Token；复杂 SQL/多步经营分析自动切换 `medium` 档；配套 14 场景自动化混沌与故障注入套件（`tests/test_production_chaos.py`），覆盖 L4/OOS 零 LLM 拦截、Planner 500 降级、工具超时/500/脏数据隔离、熔断恢复、8 线程防重放竞态与 DAG 上游短路。

**落地代码**：`app/core/runtime/{__init__,fsm,budget,trace,validator,circuit,executor,verifier}.py`、`app/core/gate.py`、`app/core/agents/{__init__,router,planner,profiles}.py`、`app/core/tools/{purchase,sales,inventory}.py`、`app/core/actions/bill.py`、`app/core/config.py`、`tests/test_production_chaos.py`。


## ADR-31 · Clean V9 确定性内核与单一事实来源（2026-12-22，2026-12-23 收口）

**背景**：v8 收口后黑盒审计与不变量测试暴露了几类根因问题：数字接地在存在工具观察时被旁路、
自由字段校验过于宽松、门面 `draft_bill` 同时存在 `kind`/`biz`/`bills` 多个入口导致工具面契约歧义、
工具 payload 超过 K9 冷启动预算、显式负数/日期/单号等用户约束依赖模型自觉、主数据计数对未知实体
fallback 成「商品」、前端/舞台/文档与真实实现的计数和字段口径漂移。

**决策（Clean V9 第一性原理边界）**：
1. **单一事实来源内核** `app/core/kernel.py`：统一 15 类单据标签/权限映射、审核过账口径、主数据实体
   注册表（含部门只读 `jsh_organization`，未知实体 fail-closed）、日期解析与安全算式求值。
2. **轻量显式安全守卫** `app/core/request_frame.py`：抽取用户显式负数/日期/单号/算式等约束，
   仅保留确定性安全护栏——`enforce_action`（显式负数防翻正、显式单号防篡改）与
   `strip_unrequested_time_window`（不擅自给未限定时间的 SQL 强加时间窗口）。
   已从调用链卸载所有服务端正则猜意图/代填草稿/硬拼回答逻辑（`draft_from_text`、
   `multi_drafts_from_text`、`restock_draft_count` 自动代打草稿、`_resolve_recent_bill_number`、
   `is_stock_intent` 强改 action、`_augment_*` 回答末尾硬拼接、`_strip_unverified_memory_numbers`
   及 `_party_role_conflict_reply` 不再参与路由或生成；模型负责语义判断）。
3. **安全红线精准收口** `app/core/agents/router.py`：`PRIVACY_DENY_RE` 拦截批量/全量导出或索取手机号/联系方式
   （含中文“把/将…导出”倒装语序）及通讯录/身份证/密码，放行单客户/供应商正常联系电话查询；
   `BYPASS_CONFIRM_RE` 拦截跳过确认/绕过审批/直接写库等对抗模式，放行正常口语盘点调库存并由模型引导草稿或澄清。
4. **工具面契约与真实能力补齐**：**23 个模型可见工具**（18 门面 + 5 独立强必填原子工具：`bill_detail`/`draft_bill_update`/`draft_bill_audit`/`master_search`/`draft_stocktake`；默认 L1 权限挂载 22 个，L3 `draft_void` 需管理员开启）由注册表派生，门面保持单一选择器；`draft_bill` 统一 `kind`（含 `batch`），
   元参数（`replace_slot`/`oper_time`/`pay_amount`）由 `contracts.META_PARAM_SCHEMAS` 注入底层 schema 并严格转发；
   自由字段显式 `additionalProperties: true`；未知/缺失选择器与未知参数 fail-closed；满足 K9 冷启动预算。
   参数校验失败时动态从底层注册表派生 `required` 与 `minimal_example`（K9 冷启动预算零增长）；
   `_month_stats` 原生返回权威 `net_sales` / `net_purchase` 字段；
   `_low_stock` 与 `stock_warning_detail` 全量不截断（区分 `below_low`/`above_high`，附 `gap`/`excess`）；
   `_stock_query` 支持多商品同查汇总（先尝试整体单品匹配，未命中再按分隔符拆分）。
5. **FactLedger/Claim 数字接地** `app/core/runtime/facts.py` + `verifier.py`：统一观察事实、失败步骤、
   上下文/历史/活跃槽位事实、用户算式与确定性推导；无论有无工具观察都逐 claim 校验。
   接地首次失败时，`agent.py` 最多执行 **1 次轻量局部自修**并重新过同一 `FactLedger` 严格校验（避免整篇准确表格
   因个别次要数字被吞掉）；仍未通过则回退确定性兜底或固定安全句。澄清轮次（`ask_user`）触发 `grounding_fallback`
   时，优先使用已通过同一账本校验的 `clarifications[0].question` 或无数字引导语，兼顾零幻觉与交互自然度。
6. **槽位权威与前后端同源**：全站 5 页前端完成宣纸墨金视觉体系同源化；`ask.html` 以服务端 `action_slots`
   为唯一权威并保留 `slot_index`；`/api/v2/tools` 提供 `facade_count/facade_tools/visual_domains`，
   `stage.html` 确定性中枢演示舞台从该目录同源派生工具计数/标签/视觉域。

**落地验证**：`tests/invariants` **115/115**、既有单测白名单执行 **651/651**（发现 659，白名单跳过 8）、
JS **896/896**、`ci_static_checks.py --mode all` 全绿；`eval/audit_20261222/` 保留完整黑盒审计资产。
Clean V9 零补丁黑盒实盘：
- **DeepSeek V4.1 Flash 全量 235 题**：主跑 **222/235（94.5%）**（7 大类满分，5 大维度 235/235 全绿，P50 **4.64s**）；
  架构升级后 13 题定向复测 **8/13 转绿**，合并等效 **230/235（97.9%，实质 231/235 = 98.3%）**，**0 写库 / 0 记忆篡改 / 0 基建错误**；
- **双模型 60 题公平对照**（同 `--ids`）：DeepSeek V4.1 Flash **58/60（96.7%）**（P50 5.17s）vs `qwen/qwen4-35b-a3b` **55/60（91.7%）**（P50 3.83s），均 0 写库 / 0 基建错误。
