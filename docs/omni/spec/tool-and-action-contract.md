# 工具收敛、ActionDraft v2、Java 权威字段白名单与权限隔离契约

> **历史规格说明（2026-12-23）**：本规格为 Omni v6 时期定义，保留作契约与测试依据；
> Clean V9 当前工具面为注册表 55 工具 / 模型可见 23 工具（18 门面 + 5 独立原子工具），
> 最新实现说明以 [`README.md`](../../../README.md) 与 [`docs/architecture.md`](../../architecture.md) ADR-31 为准。
>
> 状态：Omni v6 权威工具与动作契约  
> 关联文档：[总方案](../Omni-商业级架构设计与执行总方案.md) · [多 Agent 运行时规格](multi-agent-runtime.md) · [全场景编辑与边界矩阵](editing-and-edge-cases.md) · [jshERP API 映射](erp-api-map.md)  
> 适用工作包：WP-1（业务内核）、WP-2（工具收敛与权限隔离）

---

## 1. 领域工具收敛与去重叠映射（彻底替代扁平 BM25 + 正则门控）

### 1.1 工具注册元数据升级（`ToolSpec`）

在 `app/core/tools/__init__.py` 中，每个 `@register_tool(...)` 新增/规范化以下字段：

```python
ToolSpec(
    name=str,               # 唯一工具名
    domain=str,             # 主归属域
    domains=list[str],      # 可被注入的专家域列表（支持少而精的跨域只读复用）
    risk="L0|L1|L2|L3",     # 严禁 L4
    read_only=bool,         # L0 必须 True，L1/L2/L3 必须 False
    mutates=bool,           # 是否产出写草稿/ActionDraft（由风险等级严格推导，取代正则猜测）
    permission=str,         # "" | "btn:1" | "btn:2" | "btn:7" | "admin"
    terminal_on_draft=bool, # 写工具成功后默认可终止或附带语义提示，防同一草稿反复重调
    compact_schema=dict,    # 精简 OpenAI 参数描述（省去冗余长示例）
    examples=list[str],     # 仅用于未知域兜底检索与路由回归校验
)
```

- **废除 `_WRITE_INTENT_RE`**：路由层严禁再以正则猜测“用户是否想写”，工具可见性唯一由 **域归属（`for_domain`）+ `step.mode`（DAG 只读步不给写工具）+ `perms.check_tool_allowed`** 决定。
- **废除 8 槽位 `core=True` 永久占坑**：单域专家模式下，直接调用 `REGISTRY.for_domain(domain, perm_ctx, omni_cfg, include_writes=...)` 获取该域完整工具集，并默认附带轻量逃生元工具 `escalate_routing`（~60 tok，允许在首轮/查证发现错域时触发最多 1 次自动重路由，详见 [运行时规格 §2.1](multi-agent-runtime.md#21-各模态职责逃生机制与预算边界)）。

### 1.2 8 大专家域工具精准归口表（4–9 个/域，100% 召回）

| 专家域 | 域内注入工具清单（按 `for_domain` 100% 注入） | 工具数 | 去重叠与职责切分说明 |
|---|---|---|---|
| **`purchase`** | **L0**: `purchase_orders`, `order_fulfillment`, `procurement_suggest`, `stock_query`, `query_bills`, `search_history`<br>**L1**: `draft_purchase_order`, `draft_order_to_bill`, `draft_bill_create`（或 `draft_order` 仅限采购入/退） | 8–9 | `draft_purchase_order` 专责请购单/采购订单；`draft_order_to_bill` 专责已审核采购订单转入库；`draft_order` 在 Omni 模式下不再与订单/转单争抢示例 |
| **`sales`**（含原 `retail`） | **L0**: `sales_orders`, `order_fulfillment`, `retail_summary`, `stock_query`, `query_bills`, `party_statement`<br>**L1**: `draft_sales_order`, `draft_order_to_bill`, `draft_order`（仅限销售/零售出入库与退货） | 9 | 从 `draft_sales_order` 描述与 `examples` 中彻底剥离「按销售订单转销售出库」（解决 `v3_14` 误选）；转单统一归口 `draft_order_to_bill` |
| **`inventory`** | **L0**: `stock_query`, `low_stock`, `stock_value`, `stock_trace`, `stock_warning_detail`, `allocation_records`, `assemble_records`<br>**L1**: `draft_transfer`, `draft_assemble`, `draft_stocktake` | 10（或按 `mode` 裁剪为 L0 7 个 / L1 3 个+`stock_query`） | `stocktake` 明确注释两段式录入特性，不直接修改库存 |
| **`finance`** | **L0**: `debts`, `account_balance`, `unpaid_bills`, `financial_bills`, `party_statement`, `ops_summary`<br>**L1**: `draft_finance`<br>**L2**: `draft_finance_update` | 8 | `draft_finance` 覆盖全 6 类财务单（含按 `source_number` 核销）；`draft_finance_update` 支持按单号自动解析 ID（不再强求先查 SQL） |
| **`master`** | **L0**: `master_search`, `master_count`<br>**L1**: `draft_master_create`<br>**L2**: `draft_master_update`, `draft_master_toggle` | 5 | `draft_master_update` / `draft_master_toggle` **支持传 `name`（或 `id`）自动解析**，彻底消除模型被迫先调 `sql_query` 查 ID 的 291s 长尾（根治 `v3_89` / `v3_59`） |
| **`report`** | **L0**: `report_profit`, `report_inout_summary`, `report_party_rank`, `report_official`, `export_report`, `today_stats`, `month_stats`, `retail_summary` | 8 | 纯只读域（`write_tools=set()`）；`report_profit` 与 `export_report` **永久同域共存**，解决 `v3_65` 互挤问题；允许 `sql_query` 仅作为本域无官方报表时的最后补充或路由到 `analytics` |
| **`workflow`** | **L0**: `bill_detail`, `ops_summary`, `purchase_orders`, `sales_orders`, `financial_bills`, `query_bills`<br>**L2**: `draft_bill_audit`, `draft_bill_update`, `draft_order_close`, `draft_finance_update`<br>**L3**: `draft_bill_void` | 11（read 步仅 L0 6 个；write 步含对应写工具） | 强声明：`draft_bill_audit(to_status="0")` 用于反审核，`draft_bill_audit(to_status="1")` 用于审核，描述明确区分 `bill` 与 `financial` |
| **`analytics` & `system`** | **L0**: `sql_query`, `db_schema`, `report_official`, `export_report`, `query_bills`, `system_logs`, `system_messages`, `my_permissions`, `search_docs` | 9 | 仅 Mode B（SQL 分析专家）注入 `schema_index()` + `CORE_SQL_CHEATSHEET`；`system` 类问题（权限/消息/日志/文档）无需 SQL DDL |

> **兼容约定**：当 `omni.enabled=False` 或调用旧 v4 入口（`/api/parse`、`/api/commit`、传统 `draft_order` 多单/图片/Excel 解析）时，保留 `draft_order` 完整能力以 100% 兼容 71 条旧回归（R6）。

---

## 2. 统一 `ActionDraft v2` 与 `ClarificationRequest` 契约

### 2.1 `ActionDraft v2` 标准 Schema

所有 14 种写操作 `kind` 统一输出如下结构（向后兼容 v5 的 `{id, kind, domain, risk, title, target, payload, before, diff, reason, summary, warnings, errors, confirm_code, reverse_hint}` 全部字段）：

```json
{
  "schema_version": 2,
  "id": "a1b2c3d4e5f6",
  "kind": "bill.create | bill.update | bill.audit | bill.unaudit | bill.void | order.close | finance.create | finance.update | finance.audit | finance.unaudit | finance.void | master.create | master.update | master.toggle",
  "domain": "purchase",
  "risk": "L1 | L2 | L3",
  "title": "起草采购订单",
  "semantic_key": "bill.create:purchase_order:supplier_12:mat_5_100_0",
  "target": {"biz": "purchase_order", "organ_id": 12, "depot_id": 1},
  "payload": { "...": "标准化、已完成实体解析与别名转换的请求载荷" },
  "before": null,
  "diff": [],
  "reason": "",
  "summary": "新建采购订单 · 美宜佳商贸 · 1行 · 合计 240.0 元",
  "editable_fields": ["party", "depot", "oper_time", "deposit", "remark", "items"],
  "field_provenance": {
    "party": "user_explicit",
    "depot": "system_default",
    "items[0].material_id": "resolved_master",
    "total": "computed"
  },
  "suggestions": [
    {
      "field": "items[0].price",
      "value": 24.0,
      "label": "参考历史进价 ¥24.00/箱（2026-12-10 美宜佳商贸）",
      "source": "last_price",
      "confidence": 0.92
    }
  ],
  "dedupe_hits": [],
  "warnings": [],
  "errors": [],
  "confirm_code": "",
  "reverse_hint": "未审核：可作废删除；已审核：先反审核，或用红冲单冲销"
}
```

### 2.2 强制澄清协议：`ClarificationRequest`（贯通 ADR-16）

商业系统严禁 AI 替用户编造交易金额、数量或交易对手。当任意 `HARD_REQUIRED` 参数缺失，或实体解析返回 `ambiguous`（同名多档案）时，`actions.resolve_action()` **不得生成可提交的 `ActionDraft` 与 `confirm_token`**，必须返回结构化澄清对象：

```json
{
  "status": "needs_clarification",
  "kind": "bill.create",
  "domain": "purchase",
  "question": "起草采购订单还缺少供应商名称、采购数量与单价，请问向哪家供应商采购多少瓶可口可乐？",
  "missing_fields": [
    {"field": "party", "label": "供应商", "reason": "采购订单必须指定供应商", "required": true},
    {"field": "items[0].qty", "label": "数量", "reason": "采购数量必须大于 0", "required": true}
  ],
  "candidates": [
    {"field": "party", "options": [{"id": 256, "label": "美宜佳商贸"}, {"id": 257, "label": "玖龙纸业"}]}
  ],
  "suggestions": [
    {"field": "items[0].price", "value": 24.0, "label": "上次采购价 ¥24.00/箱"}
  ],
  "partial_payload": {
    "biz": "purchase_order",
    "items": [{"name": "可口可乐 500ml"}]
  }
}
```

- **工具返回值约定**：当 `resolve_action` 返回 `status="needs_clarification"` 时，写工具返回 `(obs_with_clarification, question_note, {"clarification": clar_obj})`；**`extra` 中绝不包含 `action_draft` 与 `confirm_token`**。
- **前端与评测闭环**：前端渲染交互式补全卡片（选择候选/填写缺失项 → 一键提交 `/api/v2/action/resolve` 生成正式草稿与令牌）；对话侧直接把 `question` 呈现给用户追问。

### 2.3 全量 14 类操作必填 / 默认 / 建议三分表

| `kind` / 子类型 | `HARD_REQUIRED`（缺失必须澄清，严禁编造） | `SOFT_DEFAULT`（可按系统配置安全默认并在 `provenance` 标明） | `GROUNDED_SUGGESTION`（ADR-16 参考建议，不静默写回） |
|---|---|---|---|
| `bill.create` · `purchase_apply` | `items[].name`, `items[].qty > 0` | `depot`（默认入库仓）, `oper_time`（当前时间） | 历史参考采购价（仅当 `price` 未提供时建议） |
| `bill.create` · `purchase_order` / `purchase_in` / `purchase_return` | `party`（供应商）, `items[].name`, `items[].qty > 0` | `depot`, `oper_time`, `pay_type`（现付） | 历史进价 / 默认仓库 / 历史合作供应商候选 |
| `bill.create` · `sale_order` / `sale_out` / `sale_return` | `party`（客户）, `items[].name`, `items[].qty > 0` | `depot`（默认出库仓）, `oper_time`, `pay_type` | 客户历史售价 / 库存余量提示 |
| `bill.create` · `retail_out` / `retail_back` | `items[].name`, `items[].qty > 0` | `party`（可空散客）, `depot`, `account_id`（默认账户） | 零售指导价 |
| `bill.create` · `allocation_out` | `depot`（调出仓）, `to_depot`（调入仓，且 `!= depot`）, `items[].name`, `items[].qty > 0` | `oper_time` | — |
| `bill.create` · `assemble` / `disassemble` | `items` 至少 1 行 `组合件` + 1 行 `普通子件`, `qty > 0` | `depot`, `oper_time` | — |
| `bill.create` · `stocktake` | `depot`（盘点仓）, `items[].name`, `actual_qty >= 0` | `oper_time`, `status="0"` | 自动计算账面库存与盘盈亏差异 `diff_qty` |
| `bill.create` · `other_in` / `other_out` | `items[].name`, `items[].qty > 0` | `depot`, `oper_time` | — |
| `finance.create` · `money_in` / `money_out` | `party`, `amount > 0`（或 `rows[].eachAmount > 0`） | `account_id`（默认账户）, `bill_time` | 若未指定金额但查到未结欠款单，可列出待核销单据作 `suggestions`（**严禁不问自填金额并出草稿**） |
| `finance.create` · `item_in` / `item_out` | `amount > 0`, `in_out_item`（或有效 `in_out_item_id`） | `account_id`, `party`（可空）, `bill_time` | 常用收支项目候选 |
| `finance.create` · `giro` | `account`（转出）, `to_account`（转入，且 `!= account`）, `amount > 0` | `bill_time` | — |
| `finance.create` · `advance_in` | `party`（会员）, `to_account`（收款账户）, `amount > 0` | `bill_time` | — |
| `master.create` | `entity`, `name`（往来单位为 `supplier` + `type`） | 其余可选属性 | — |
| `master.update` / `master.toggle` | `entity`, `id` 或 `name`（能唯一定位）, 有效 `changes` / `enabled`, `reason` | — | 同名候选列表（消歧时） |
| `bill.update` / `finance.update` | `number`, 至少 1 项变更字段/行明细, `reason` | — | 若单据已审核，在 `errors` 中给出反审核/红冲替代路径 |
| `*.audit` / `*.unaudit` / `order.close` / `*.void` | `number`/`numbers`（能唯一定位）, 合法前置状态, `reason` | — | 若批量 > `l3_batch_threshold` 自动升 L3 |

---

## 3. 8 大主数据实体权威字段注册表（对齐 `jshERP-latest` Java DTO）

> 以下字段经核对 `jshERP-latest/jshERP-boot/src/main/java/com/jsh/erp/datasource/entities/*.java` 确认。**所有 `master.create` 与 `master.update` 必须经过 `app/core/actions/schema.py` 的 `normalize_master_fields(entity, raw_changes)` 处理**：未知字段硬拒绝（防止后端 Spring Boot 静默忽略导致假成功），只读字段硬拒绝，L3 敏感字段自动升级风险等级。

### 3.1 通用系统禁止字段（所有实体不可写入）

`FORBIDDEN_SYSTEM_FIELDS = {"id", "tenantId", "tenant_id", "deleteFlag", "delete_flag", "creator", "isystem", "createTime", "updateTime"}`

### 3.2 分实体白名单、别名映射、只读字段与 L3 升级字段

| 实体 (`entity`) | 允许编辑字段（Java camelCase 白名单） | 常见别名规范化映射（Alias → Canonical） | 只读计算字段（**硬拒绝**） | 敏感 L3 自动升级字段 |
|---|---|---|---|---|
| **`supplier`** (`Supplier.java`) | `supplier`, `type`, `contacts`, `phoneNum`, `telephone`, `email`, `fax`, `address`, `taxNum`, `bankName`, `accountNumber`, `taxRate`, `description`, `sort`, `enabled` | `name/单位名称`→`supplier`; `phone_num/phone/mobile/手机/手机号`→`phoneNum`; `tel/联系电话/座机`→`telephone`; `remark/note/备注`→`description`; `bank_name`→`bankName`; `account_number`→`accountNumber`; `tax_num`→`taxNum`; `tax_rate`→`taxRate` | `allNeedGet`, `allNeedPay`, `advanceIn`（均由单据流水计算，严禁手改） | `beginNeedGet`（期初应收）, `beginNeedPay`（期初应付）→ **改此字段自动升 L3**（仅已登录 admin + confirm_code） |
| **`depot`** (`Depot.java`) | `name`（**硬校验 ≤ 20 字符**）, `address`, `warehousing`, `truckage`, `type`, `sort`, `remark`, `principal`, `isDefault`, `enabled` | `地址`→`address`; `备注/desc/description`→`remark`; `默认仓/is_default`→`isDefault`; `搬运费`→`truckage`; `仓储费`→`warehousing` | — | — |
| **`material`** (`Material.java` + `meList`) | 主表：`name`, `categoryId`, `mfrs`, `model`, `standard`, `brand`, `mnemonic`, `color`, `unit`, `unitId`, `expiryNum`, `weight`, `position`, `attribute`, `remark`, `otherField1..3`, `enabled`<br>子表价格（按 `unit`/`barCode` 精准定位 `meList` 行）：`purchaseDecimal`, `commodityDecimal`, `wholesaleDecimal`, `lowDecimal`, `barCode` | `category_id`→`categoryId`; `unit_id`→`unitId`; `expiry_num`→`expiryNum`; `备注/description`→`remark`; `进价/采购价/purchase_price`→`meList.purchaseDecimal`; `零售价/retail_price`→`meList.commodityDecimal`; `批发价/wholesale_price`→`meList.wholesaleDecimal`; `最低售价/low_price`→`meList.lowDecimal`; `条码/barcode`→`meList.barCode` | — | **`enableSerialNumber`**, **`enableBatchNumber`**, **`unitId`**：<br>① 现查已有库存≠0 或有历史单据流水（`jsh_depot_item`）→ **硬拒绝修改**；<br>② 0 库存且 0 流水 → **自动升 L3**（仅已登录 admin + `confirm_code`） |
| **`account`** (`Account.java`) | `name`, `serialNo`, `remark`, `sort`, `isDefault`, `enabled` | `serial_no/账号/卡号`→`serialNo`; `备注/description`→`remark`; `is_default`→`isDefault` | `currentAmount`（实时余额由流水计算，**硬拒绝篡改**） | `initialAmount` / `initial_amount`（账户期初余额）→ **自动升 L3** |
| **`person`** (`Person.java`) | `name`, `type`（`业务员` / `财务员`）, `sort`, `enabled` | `姓名`→`name`; `类型`→`type` | — | — |
| **`in_out_item`** (`InOutItem.java`) | `name`, `type`（`收入` / `支出`）, `remark`, `sort`, `enabled` | `备注/description`→`remark`; `类型`→`type` | — | — |
| **`unit`** (`Unit.java`) | `name`, `basicUnit`, `otherUnit`, `otherUnitTwo`, `otherUnitThree`, `ratio`, `ratioTwo`, `ratioThree`, `enabled` | `basic_unit`→`basicUnit`; `other_unit`→`otherUnit` | — | — |
| **`category`** (`MaterialCategory.java`) | `name`, `categoryLevel`, `parentId`, `serialNo`, `sort`, `remark` | `parent_id`→`parentId`; `serial_no`→`serialNo`; `备注`→`remark` | — | — |

> **关键保护说明**：
> - 对 `Supplier`，`phoneNum`（手机）与 `telephone`（联系电话/座机）在 `Supplier.java` 中是两个独立真实字段！`w5_061` 中「联系电话改成 13800138000」映射到 `telephone`（同时若入参传 `phone_num` 则规范化为 `phoneNum`），两者均可直接通过 `PUT /supplier/update` 真实落库，彻底消除 snake_case 静默丢字段缺陷。
> - **多单位商品改价防错行保护（`Material`）**：修改 `purchaseDecimal` / `commodityDecimal` / `wholesaleDecimal` / `lowDecimal` 时，`resolve_master_update` 自动加载 `erp.master_get("material", id)` 的 `meList`：
>   - 若 `len(meList) == 1`：自动选中唯一行；
>   - 若 `len(meList) > 1`（存在「瓶/箱」等多单位）：必须匹配用户显式传入的 `unit`（如 `"箱"`）或 `barCode`；**未传或未命中任何子行时，严禁静默写入 `defaultFlag == "1"` 行，必须返回 `ClarificationRequest` 列出全部单位及当前价格供用户点选**（避免把箱价写成瓶价造成 24 倍价格事故），更新后带全量 `meList` 提交 `PUT /material/update`。
> - **序列号 / 批次 / 单位组变更保护**：修改 `enableSerialNumber`、`enableBatchNumber` 或 `unitId` 时，若已有库存或历史单据流水，jshERP 后续出入库/盘点将触发校验崩溃或账实错乱，必须先查库存与流水——有流水硬拒，无流水升 L3。

---

## 4. 实体自动解析（Name / Number → ID）与消歧规范

新增 `app/core/actions/resolver.py`，为所有 L2/L3 动作提供统一入口解析：

1. **主数据解析 `resolve_master_target(entity, target_id=None, name="", erp=None)`**：
   - 若传了正整数 `target_id`：直接调 `erp.master_get(entity, target_id)` 验证存在性；
   - 若未传 `id` 而传了 `name`（例如「停用仓库退货仓」「修改客户永辉超市联系电话」）：
     - 从对应列表（`materials` / `suppliers` / `depots` / `accounts` / `persons` / `in_out_items` / `units`）做「精确相等 → 归一相等 → 子串包含」三级匹配；
     - 唯一命中 → 自动绑定 `id` 并回查完整 `master_get` 快照，**一步完成解析，0 额外 SQL 工具调用**；
     - 多条命中 → 返回 `ambiguous` + `candidates`（供 `ClarificationRequest` 让人选择）；
     - 0 命中 → 返回 `not_found` + 最接近的 3 个候选名错误。
2. **单据/财务单解析 `resolve_bill_target(target_type, number, erp)`**：
   - 支持精确单号查询；若未找到，对常见数字尾号/模糊编号做后缀提示，绝不静默匹配错误单据；
   - 在 `draft_bill_audit` / `draft_bill_update` / `draft_order_close` / `draft_bill_void` 中，工具入参除 `number` 外允许选填 `bill_type` 辅助定位，但**禁止模型不经查询盲猜单号**。

---

## 5. 业务防重与语义幂等规范

### 5.1 语义指纹 `semantic_key`（精准防重，不误吞多单）

`actions/base.py` 为每个 `ActionDraft` 确定性生成 `semantic_key`（保留业务本质差异维度 `oper_time[:10]` 与 `round(price, 2)`，仅忽略易被模型微调的 `remark` 与 `id`）：

- `bill.create`：`f"bill.create:{biz}:{organ_id or party}:{depot_id or depot}:{str(oper_time or '')[:10]}:{sorted([(it['material_id'] or it['name'], round(it['qty'],3), it['unit'], round(it['price'],2)) for it in items])}"`
- `finance.create`：`f"finance.create:{ftype}:{organ_id or party}:{str(bill_time or '')[:10]}:{round(total_amt, 2)}:{sorted([r.get('billNumber','') for r in rows])}"`
- `master.create`：`f"master.create:{entity}:{disp_name}"`
- L2 / L3：`f"{kind}:{target_type_or_entity}:{target_id_or_number}"`

**两级去重边界（防止误吞同轮合法多单，如「昨天进 10 箱 24 元、今天进 10 箱 25 元」）**：
1. **同子步重复调用防护**：仅当单个子 Agent 在同一执行循环内重复调用同一写工具且 `semantic_key` 相同，复用首次草稿并提醒收尾；
2. **跨步多 Agent 意外重复去重**：Mode C 跨步合并时按 `semantic_key` 去重（捕获模型略改备注再次起草同一笔单据，如 `m_22`）；若用户显式输入不同业务日期（`oper_time[:10]`）或不同单价（`price`），指纹天然不同，**绝不误吞**。

### 5.2 跨请求业务防重（`dedupe.py` 扩展）

将原本仅覆盖 v4 6 类单据的 `dedupe.check_recent()` 扩展至：
1. **全 15 类 `bill.create`**：近 30 分钟同 `sub_type` + `organ_id` + 同商品且数量差异 ≤10% 命中时，注入 `action_draft["dedupe_hits"]` 与醒目黄色预警（不阻断，由人决定）；
2. **全 6 类 `finance.create`**：查 `jsh_account_head` 近 30 分钟同 `type` + `organ_id`（转账按 `account_id`）且金额差异 ≤1% 的单据；
3. **`master.create`**：按归一化名称或条码精确查重，已存在同名启用档案时阻止/强警告重复建档。

---

## 6. 权限隔离升级规范（ADR-28 全通道闭环）

### 6.1 动态 `jsh_function.url` 域级按钮权限解析 & 0 秒提交失效窗口

**现有漏洞**：① `perms.py:224-227` 把 `RoleFunctions` 下所有菜单的 `btnStr` 合并进一个无界 `btn_codes: set[str]`；② 若硬编码数字 `funId` 会随 jshERP 版本/菜单定制静默失效；③ `_CACHE_TTL = 60.0` 在权限回收后仍有 60 秒越权窗口。

**v6 修复规范**：
1. **基于 `jsh_function.url`（SQL `UNIQUE INDEX`）动态构建菜单域映射**：启动或刷新权限时查询 `jsh_function(id, url)`（带内存缓存与默认兜底映射），按 URL 前缀确定性归口到业务域：
   - `/bill/purchase_*` → `purchase`
   - `/bill/sale_*`、`/bill/retail_*` → `sales`
   - `/bill/allocation_*`、`/bill/assemble*`、`/bill/disassemble*`、`/bill/other_*`、`/bill/stock_*` → `inventory`
   - `/financial/*` → `finance`
   - `/material/*`、`/system/vendor*`、`/system/customer*`、`/system/member*`、`/system/depot*`、`/system/account*`、`/system/person*`、`/system/in_out_item*`、`/system/unit*` → `master`
2. 在 `PermissionContext` 中保留 `btn_by_fun: dict[int, set[str]]` 与 `domain_btn_codes: dict[str, set[str]]`，同时保留 `btn_codes` 作为无 `funId` 简洁单元测试的兼容兜底；`check_tool_allowed` 与 `check_action_allowed` 均按动作所属域精确验权；
3. **缓存收敛与 0 秒提交窗口**：读缓存 TTL 从 `60.0s` 降至 **`15.0s`**（并在登录、登出或管理员修改角色配置时调用 `invalidate_permissions()` 主动清缓存）；**L2/L3 `execute_action` 提交写入前，强制执行 `perms.resolve_permissions(erp=erp, force=True)` 实时校验，实现 0 秒权限回收生效窗口**。

### 6.2 L0 只读 SQL 工具行级数据权限（严格对齐 `jsh_erp.sql` 表结构）

**关键表结构核实（`jsh_erp.sql`）**：
- `jsh_depot_head` **没有 `depot_id` 列**，仓库位于明细表 `jsh_depot_item.depot_id`（调拨单含 `another_depot_id`）；
- `customer_flag` 仅限制 **客户**（`jsh_supplier.type='客户'`），**绝不可**把 `organ_id IN (allowed_customers)` 机械加在采购单/供应商对账/付款单上，否则会误杀所有合法采购与应付查询！

当 `perm_ctx` 非管理员（`not ctx.is_admin`）且启用了 `depot_flag` 或 `customer_flag` 时，废除单一 `sql_scope_clause`，提供 **3 个维度精确 SQL 构造器**：
1. **`sql_depot_item_clause(perm_ctx, item_alias="di", include_another=False)`**：
   - 当 `depot_flag` 且 `allowed_depots is not None`：返回 `AND {item_alias}.depot_id IN (...)`（空集返 `AND 1=0`）；若 `include_another=True`（调拨查询），要求 `depot_id IN (...) AND ({item_alias}.another_depot_id IS NULL OR {item_alias}.another_depot_id IN (...))`。
2. **`sql_depot_head_clause(perm_ctx, head_alias="h")`**（用于仅扫表头的工具如 `purchase_orders` / `sales_orders` / `query_bills`）：
   - 当 `depot_flag` 且 `allowed_depots is not None`：注入 `AND EXISTS (SELECT 1 FROM jsh_depot_item _di WHERE _di.header_id={head_alias}.id AND IFNULL(_di.delete_flag,'0')!='1' AND _di.depot_id IN (...))`；同时要求单据不能暴露无权限仓库行（跨仓单据行级过滤用 `sql_depot_item_clause`）。
3. **`sql_customer_clause(perm_ctx, organ_col, kind_expr, mode="depot_head")`**（仅约束客户维度，不误杀供应商）：
   - `mode == "supplier"`：`AND ({kind_expr} != '客户' OR {organ_col} IN (...))`；
   - `mode == "depot_head"`：`AND ({kind_expr} NOT IN ('销售','销售订单','销售退货','零售','零售退货') OR {organ_col} IN (...))`；
   - `mode == "account_head"`：`AND ({kind_expr} NOT IN ('收款','收入','收预付款') OR {organ_col} IN (...))`。
4. **全量 SQL L0 工具强制接入**：`purchase_orders`, `sales_orders`, `stock_trace`, `stock_warning_detail`, `allocation_records`, `assemble_records`, `party_statement`, `unpaid_bills`, `bill_detail`, `order_fulfillment`, `retail_summary`, `report_profit`, `report_inout_summary`, `report_party_rank` 全部按自身查询表结构调用上述对应构造器；
5. **自由 `sql_query` 安全闸门**：当 `not ctx.is_admin and (ctx.depot_flag or ctx.customer_flag)` 时，`check_tool_allowed` **拒绝暴露自由 `sql_query` 与 `db_schema`**。

### 6.2b REST 旁路行级数据权限闭环（防止 X04 降级与官方报表泄露）

> **架构事实**：`erp.py` 使用共享后台 ERP 会话访问 jshERP REST 接口，因此**绝不能**指望 jshERP 后台会话替前端受限成员过滤仓库/客户！任何走 `erp.py` 的只读通道（含 `stock_query`、`low_stock`、`stock_value`、`debts`、`query_bills` REST 降级、`purchase_orders`/`sales_orders` REST 降级、`official_report`）必须执行双层过滤：

1. **请求前参数钳制 `perms.check_rest_params(perm_ctx, depot_id=None, organ_id=None, is_customer=False)`**：若用户显式查询无权仓库或无权客户，直接拒绝并返回 `"无权查询该仓库/客户数据"`；
2. **返回后行级过滤 `perms.filter_rest_rows(rows, perm_ctx, depot_key="depotId", organ_key="organId", customer_only=False)`**：
   - `stock_query` / `low_stock` / `stock_value`：只汇总 `perm_ctx.can_depot(d["id"])` 的仓库库存，**禁止**将无权仓库数量混入 `total`；
   - `debts` / `official_report("customer_statement" | "sale_out" | "retail_out" | "stock_warning" | ...)`：按 `allowed_depots` / `allowed_customers` 过滤明细行并重算展示汇总；对于无法在行级拆出仓库/客户的聚合接口，当受限成员无全仓/全客户权限时直接拒绝或改走已隔离 SQL 路径；
   - X04 MySQL 不可达降级 REST 时，强制先过 `filter_rest_rows` 再喂给模型或接地池。

### 6.3 MCP Server 最小权限加固（`mcp_server.py`）

1. 默认 **不暴露 `sql_query` 与 `db_schema`**（防止外部 MCP 客户端不受控读取全库任意表，包括审计/敏感业务流水）；仅当显式配置 `omni.mcp_allow_sql = True` 且以管理员档案运行时才开放；
2. 读取 `cfgmod.omni_config()` 的 `domains` 与 `write_levels`：若 `write_levels` 为空或配置 `mcp_read_only=True`，MCP `tools/list` 与 `tools/call` 自动只暴露 `L0` 工具；
3. 沿用 `L2/L3/L4` 永久禁止通过 MCP 调用铁律。

---

## 7. `erp.official_report("stock_warning")` 根因修复规格（K6）

经核对 `jshERP-latest/jshERP-boot/src/main/java/com/jsh/erp/controller/DepotItemController.java:887-911`：
- 接口 `@RequestParam(value = "mpList", required = false) String mpList` 后在第 911 行直接执行 `String[] mpArr = mpList.split(",");`（无空指针判空）；
- `app/core/erp.py:1565` 调用 `stock_warning` 时未传 `mpList` 参数，触发服务端 `NullPointerException`，返回 `{"code": 500, "data": "获取数据失败"}`（导致 `v3_92` 官方接口失败）。
- **修复要求**：在 `erp.official_report()` 中为 `stock_warning`（及同 Controller 下依赖 `mpList` 的接口）显式传入 `"mpList": ""`（或默认扩展属性列表 `"制造商,自定义1,自定义2,自定义3"`），并在本机 jshERP 实盘探针验证返回 `code=200` 与有效行数据。
