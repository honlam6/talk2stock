# jshERP 全量 REST 接口与数据口径规范（源码核实版）

> **更新说明（2026-12-23）**：上游接口映射仍为权威契约；自研服务当前端点清单见
> [`docs/API端点全清单.md`](../../API端点全清单.md) 第四节，Clean V9 架构见
> [`docs/architecture.md`](../../architecture.md) ADR-31。
>
> 核实基线：`jshERP-latest/jshERP-boot` 与 `jshERP-latest/jshERP-web` 源码（2026-12-13；WP-7 于 2026-12-15 增补 Java DTO、菜单 URL 与 `stock_warning` 实测段）。
> 本文档是 Omni ERP Agent 所有工具、ActionDraft、Gate v2 与权限映射的权威后端契约。

---

## 1. 通用铁律（违反必出错）

1. **绝不传 `tenantId`**：jshERP 租户拦截器自动注入 `tenant_id`，POST/PUT 请求体若带 `tenantId` 会触发 `Column 'tenant_id' specified twice`。
2. **单账户绝不双写**：单账户结算时只传 `accountId`（整数），`accountIdList` 与 `accountMoneyList` 必须为空串 `""`；否则 `/account/getStatistics` 会按单账户+多账户累加两次。
3. **日期与有效单据口径**：业务时间取 `oper_time`（不用 `create_time`）；有效过账单据满足 `IFNULL(delete_flag,'0')!='1' AND status IN ('1','2','3')`（受 `jsh_system_config.force_approval_flag` 控制）。
4. **单据查询必传 `subType`**：`DepotHeadService.getBillCategory()` 对 `subType` 直接调 `.equals()`，传 `null` 会抛空指针（code 300）。
5. **删除限制**：出入库单（`DepotHeadService.batchDeleteBillByIds`）与财务单（`AccountHeadService.batchDeleteAccountHeadByIds`）**只允许删除 `status='0'`（未审核）的单据**；已审核单据必须先反审核（`batchSetStatus(status='0')`）或开红冲单。

---

## 2. 出入库及业务单据（14 类全量映射）

> 接口：`POST /depotHead/addDepotHeadAndDetail`、`PUT /depotHead/updateDepotHeadAndDetail`
> 请求体：`{"info": "<JSON字符串>", "rows": "<JSON数组字符串>"}`
> 审核流转：`POST /depotHead/batchSetStatus` `{"status": "0"|"1", "ids": "1,2"}`
> 删除：`DELETE /depotHead/delete?id=<id>` / `DELETE /depotHead/deleteBatch?ids=<ids>`
> 强制结案：`POST /depotHead/forceCloseBatch`（销售订单）、`POST /depotHead/forceClosePurchaseBatch`（采购订单）

| `biz` 键 | 中文名 | `type` | `subType` | 单号前缀 | 往来单位类型 | `totalPrice` 符号 | `changeAmount` 符号 | 关键特性 / 约束 |
|---|---|---|---|---|---|---|---|---|
| `purchase_apply` | 请购单 | `其它` | `请购单` | `QGD` | 无（不传/空） | 负 | 0 | 无往来单位与资金账户；转采购订单时用 `linkApply` 关联 |
| `purchase_order` | 采购订单 | `其它` | `采购订单` | `CGDD` | 供应商 | 负 | 负（订金） | `linkApply` 可关联请购单；`purchaseStatus`/`status` 回写 |
| `purchase_in` | 采购入库 | `入库` | `采购` | `CGRK` | 供应商 | 负 | 负 | `linkNumber` 可关联采购订单；回写原订单进度 |
| `purchase_return` | 采购退货 | `出库` | `采购退货` | `CGTH` | 供应商 | 正 | 正 | 校验库存（受 `minusStockFlag` 控制） |
| `sale_order` | 销售订单 | `其它` | `销售订单` | `XSDD` | 客户 | 正 | 正（订金） | `salesMan` 经手人；转销售出库用 `linkNumber` |
| `sale_out` | 销售出库 | `出库` | `销售` | `XSCK` | 客户 | 正 | 正 | 校验库存；`linkNumber` 可关联销售订单 |
| `sale_return` | 销售退货 | `入库` | `销售退货` | `XSTH` | 客户 | 负 | 负 | 入库方向 |
| `retail_out` | 零售出库 | `出库` | `零售` | `LSCK` | 会员（可散客） | 正 | 正 | 支持 `payType="预付款"` 扣会员 `advanceIn` |
| `retail_back` | 零售退货 | `入库` | `零售退货` | `LSTH` | 会员（可散客） | 负 | 负 | 退货入库 |
| `other_in` | 其它入库 | `入库` | `其它` | `QTRK` | 供应商 | 负 | 0 | 无账户结算（`accountId=""`） |
| `other_out` | 其它出库 | `出库` | `其它` | `QTCK` | 客户 | 正 | 0 | 无账户结算（`accountId=""`） |
| `allocation_out` | 调拨出库 | `出库` | `调拨` | `DBCK` | 无 | 正 | 0 | 明细行需传 `depotId`（调出）与 `anotherDepotId`（调入），**不可相同** |
| `assemble` | 组装单 | `其它` | `组装单` | `ZZD` | 无 | 正 | 0 | 明细行须含 `mType="组合件"` 与 `"普通子件"`；组合件入库、子件出库 |
| `disassemble` | 拆卸单 | `其它` | `拆卸单` | `CXD` | 无 | 正 | 0 | 明细行须含 `mType="组合件"` 与 `"普通子件"`；组合件出库、子件入库 |
| `stocktake` | 盘点录入 | `其它` | `盘点录入` | `PDLR` | 无 | 正/0 | 0 | **两段式盘点第一阶段（C1）**：仅记录实盘数量，本身不改库存；需在 jshERP 页面完成「盘点复盘」（`PDFP`/`盘点复盘`）后生效；不能含序列号/批次商品 |

### 单据状态取值（`jsh_depot_head.status`）
- `"0"`：未审核
- `"1"`：已审核
- `"2"`：完成采购/销售（下游单据已全部核销数量）
- `"3"`：部分采购/销售（下游单据部分入库/出库）

### 明细行核心字段（`rows[]`）
`materialId`, `barCode`, `name`, `unit`, `operNumber`, `unitPrice`, `allPrice`, `taxRate`, `taxMoney`, `taxLastMoney`, `depotId`, `anotherDepotId`（调拨）, `mType`（组装/拆卸：`组合件`/`普通子件`）, `snList`（序列号，逗号分隔）, `batchNumber`, `expirationDate`, `linkId`（关联原明细行）, `remark`。

---

## 3. 财务单据（6 类全量映射）

> 接口：`POST /accountHead/addAccountHeadAndDetail`、`PUT /accountHead/updateAccountHeadAndDetail`
> 审核流转：`POST /accountHead/batchSetStatus` `{"status": "0"|"1", "ids": "1,2"}`
> 删除：`DELETE /accountHead/delete?id=<id>` / `DELETE /accountHead/deleteBatch?ids=<ids>`

| `ftype` 键 | 中文名 | `type` | 单号前缀 | 往来单位 | 表头 `changeAmount` / `totalPrice` 符号 | 明细 `eachAmount` **请求传入符号** | 特殊校验与副作用 |
|---|---|---|---|---|---|---|---|
| `money_in` | 收款单 | `收款` | `SK` | 客户 | 正 | 正 | 可按 `billNumber` 核销销售/零售欠款单，更新 `lastDebt` |
| `money_out` | 付款单 | `付款` | `FK` | 供应商 | **负** | **正**（⚠️ 后端 `AccountItemService` 内部自动取负！） | 可按 `billNumber` 核销采购欠款单；传入负数会导致负负得正！ |
| `item_in` | 收入单 | `收入` | `SR` | 客户/往来单位 | 正 | 正 | 明细传 `inOutItemId`（收入类收支项目） |
| `item_out` | 支出单 | `支出` | `ZC` | 供应商/往来单位 | **负** | 正 | 明细传 `inOutItemId`（支出类收支项目） |
| `giro` | 转账单 | `转账` | `ZZ` | 无 | **负**（转出主账户） | 正（转入明细账户 `accountId`） | **校验**：明细 `accountId` 不可等于表头 `accountId` |
| `advance_in` | 收预付款 | `收预付款` | `SYF` | 会员 | 正 | 正 | 明细传 `accountId`（收款账户）；写后触发 `supplierService.updateAdvanceIn` |

### 财务表头与明细字段
- 表头 `info`：`type`, `organId`（转账不传）, `handsPersonId`（经手人）, `billTime`, `billNo`, `accountId`（单账户；收入/支出主账户），`changeAmount`, `discountMoney`, `totalPrice`, `remark`, `fileName`, `status`（`"0"` 未审核 / `"1"` 已审核）。
- 明细 `rows[]`：
  - 收款/付款：`billId` + `billNumber`（核销出入库源单 ID/单号，可选；`actions/finance.py` 支持 `source_number` 自动查源单并校验核销金额 ≤ 未结欠款，C5）, `needDebt`, `finishDebt`, `eachAmount`, `remark`；若无 `billNumber` 可传 `inOutItemId`；
  - 收入/支出：`inOutItemId`, `eachAmount`, `remark`；
  - 转账/收预付款：`accountId`, `eachAmount`, `remark`。

### 订单转入库/出库与零售核对结论（C4 / C5）
- **订单转单（C4）**：`draft_order_to_bill` 要求源订单为已审核（`status='1'`）或部分完成（`status='3'`）的采购订单/销售订单；先统计已关联 `link_number` 下游单据的已履约数量，默认按剩余未履约数量全额生成 `purchase_in` / `sale_out` 草稿并绑定 `link_number`，显式传 `items` 时校验不超过未履约数量。
- **零售出库/退货（C5）**：`draft_sales_order` 与 `actions/bill.py` 支持 `retail_out`/`retail_back`，支持传会员（`party`，散客可空）与收款账户（`account` 按名解析或 `account_id`）及 `pay_type`（`现收`/`预付款`）。

---

## 4. 主数据 CRUD 端点与关键约束

| 实体 | 查询 | 新增 (`POST`) | 修改 (`PUT`) | 启停用 (`POST`) | 删除 (`DELETE`) |
|---|---|---|---|---|---|
| 商品 `material` | `/material/list` | `/material/add` | `/material/update` | `/material/batchSetStatus` | `/material/delete` |
| 往来单位 `supplier` | `/supplier/list` | `/supplier/add` | `/supplier/update` | `/supplier/batchSetStatus` | `/supplier/delete` |
| 仓库 `depot` | `/depot/list` | `/depot/add` | `/depot/update` | `/depot/batchSetStatus` | `/depot/delete` |
| 账户 `account` | `/account/list` | `/account/add` | `/account/update` | `/account/batchSetStatus` | `/account/delete` |
| 经手人 `person` | `/person/list` | `/person/add` | `/person/update` | `/person/batchSetStatus` | `/person/delete` |
| 收支项目 `in_out_item` | `/inOutItem/list` | `/inOutItem/add` | `/inOutItem/update` | `/inOutItem/batchSetStatus` | `/inOutItem/delete` |
| 计量单位 `unit` | `/unit/list` | `/unit/add` | `/unit/update` | `/unit/batchSetStatus` | `/unit/delete` |
| 商品分类 `category` | `/materialCategory/getMaterialCategoryTree` | `/materialCategory/add` | `/materialCategory/update` | — | `/materialCategory/delete` |

- 商品新建必须至少包含一条 `meList`（多单位/条码/价格扩展），否则建单报 `barCode cannot be null`；期初库存通过 `stock` 数组传 `{depotId, initStock, lowSafeStock, highSafeStock}`。
- 仓库 `jsh_depot.name` 字段上限 `varchar(20)`（最多 20 个字符，超出报写入异常）。
- 启停用：`{"status": true|false, "ids": "1,2"}`（部分版本 `status` 传 boolean 或 `"0"/"1"`，前端统一传 boolean）。
- `POST /log/add`：写入操作日志（已由 `server._erp_operator_log` 使用，不传 `tenantId`）。
- `POST /msg/add`：发送站内消息 `{"msgTitle": ..., "msgContent": ..., "type": "系统消息", "userId": ...}`。


### 4.1 8 大主数据 Java DTO 字段契约（源码逐字段核对）

> 核对文件：`jshERP-latest/jshERP-boot/src/main/java/com/jsh/erp/datasource/entities/` 下的
> `Supplier.java`、`Depot.java`、`Material.java`、`MaterialExtend.java`、`Account.java`、
> `Person.java`、`InOutItem.java`、`Unit.java`、`MaterialCategory.java`。
> 应用层唯一白名单实现见 `app/core/actions/schema.py` 的 `MASTER_FIELD_SCHEMAS`。

| 实体键 | Java DTO | 应用可写字段（camelCase） | 只读 / 禁止 | 关键约束 |
|---|---|---|---|---|
| `supplier` 往来单位 | `Supplier.java` | `supplier, type, contacts, phoneNum, telephone, email, fax, address, taxNum, bankName, accountNumber, taxRate, description, sort, enabled, beginNeedGet, beginNeedPay` | `allNeedGet, allNeedPay, advanceIn` 只读；`currentAmount` 也按只读统计字段拒绝（`Supplier.java` 本身无该列） | `type` 仅 `供应商/客户/会员`；名称字段是 `supplier`；期初两项自动升 L3 |
| `depot` 仓库 | `Depot.java` | `name, address, warehousing, truckage, type, sort, remark, principal, isDefault, enabled` | 无业务只读列 | `name` 最长 **20** 字符（`jsh_depot.name varchar(20)`）；`id/tenantId/deleteFlag` 禁写 |
| `material` 商品 | `Material.java` + `MaterialExtend.java` | `name, categoryId, mfrs, model, standard, brand, mnemonic, color, unit, unitId, expiryNum, weight, position, attribute, remark, otherField1, otherField2, otherField3, enabled, enableSerialNumber, enableBatchNumber`；价格/条码写 `meList.purchaseDecimal`、`meList.commodityDecimal`、`meList.wholesaleDecimal`、`meList.lowDecimal`、`meList.barCode` | `id/tenantId/deleteFlag/imgName` 不开放；`meList` 为结构化透传；`stock` 为结构化期初库存透传（主数据新建主路径） | 多行 `meList` 改价必须带 `unit` 或 `barCode` 精确定位，否则返回 `ClarificationRequest`；`meList` 与价格字段不可同时传 |
| `account` 结算账户 | `Account.java` | `name, serialNo, remark, sort, isDefault, enabled, initialAmount` | `currentAmount` 只读（由流水计算） | `initialAmount` 修改自动升 L3；单账户/多账户结算口径见第 3 节 |
| `person` 经手人 | `Person.java` | `name, type, sort, enabled` | `id/tenantId/deleteFlag` 禁写 | `type` 仅 `业务员/财务员` |
| `in_out_item` 收支项目 | `InOutItem.java` | `name, type, remark, sort, enabled` | `id/tenantId/deleteFlag` 禁写 | `type` 仅 `收入/支出` |
| `unit` 计量单位 | `Unit.java` | `name, basicUnit, otherUnit, otherUnitTwo, otherUnitThree, ratio, ratioTwo, ratioThree, enabled` | `id/tenantId/deleteFlag` 禁写 | 比例字段按 `BigDecimal` 处理；多单位换算以 `jsh_unit.ratio*` 为准 |
| `category` 商品分类 | `MaterialCategory.java` | `name, categoryLevel, parentId, serialNo, sort, remark` | `createTime/updateTime/id/tenantId/deleteFlag` 禁写 | 实体键为 `category`，数据库表为 `jsh_material_category` |

**统一护栏（`normalize_master_fields()`）**：

1. **未知字段硬拒**：Spring Boot 对错名 JSON 字段可能静默忽略并返回 200；应用层在生成草稿前直接返回错误，避免「假成功」。
2. **别名规范化**：先做去空格/下划线/连字符的小写索引，再映射 Java camelCase，例如 `phone_num/phone/mobile → phoneNum`、`联系电话/tel → telephone`、`remark/note/备注 → description`（Supplier）或 `remark`（其余实体）、`purchase_price/进价 → meList.purchaseDecimal`。
3. **只读统计字段硬拒**：`currentAmount`、`allNeedGet`、`allNeedPay`、`advanceIn` 均不得由模型直接改；`initialAmount`、`beginNeedGet`、`beginNeedPay` 允许写入但自动升 L3。
4. **多单位改价**：商品 `meList` 超过一行时，`unit`/`barCode` 只作为定位符，不写回商品基本单位；定位不到唯一行时只返回澄清候选，绝不静默改默认行。
5. **序列号/批次/单位组**：修改 `enableSerialNumber`、`enableBatchNumber`、`unitId` 前查 `erp.stock()` 与历史单据流水；有库存或流水硬拒，零库存零流水升 L3；查不到库存/流水时 fail-closed。
6. **仓库名称**：`depot.name` 超过 20 字符直接拒绝；`id`、`tenantId`、`tenant_id`、`deleteFlag`、`delete_flag`、`creator`、`isystem`、`createTime`、`updateTime` 一律禁止写入。

### L3 删除/作废调研结论（A7）
- 核对 `jshERP-latest` 源码：`DepotHeadService.batchDeleteDepotHeadByIds`（`DepotHeadMapperEx.xml:1104`）与 `AccountHeadService.batchDeleteAccountHeadByIds`（`AccountHeadMapperEx.xml:89`）均执行**逻辑删除**（`update ... set delete_flag='1'`，主表与明细子表同步置 `delete_flag='1'`），且仅允许删除未审核单据（`status='0'`）。
- 核对全部 `controller/*.java`：**jshERP 未提供任何恢复已删除单据的 REST 接口**。遵循「所有写操作只走 jshERP REST、绝不用直写 SQL 绕过」不变量，不实现自动化撤销窗口；改为在 `ActionDraft.reverse_hint`、确认卡片（L3 红字）与审计日志中明确提示「作废后需要由管理员在 jshERP 数据层面恢复」。

---

## 5. 权限模型与系统配置

1. **角色与数据权限存储**：`jsh_user_business` 表，`GET /userBusiness/getBasicData?KeyId=<id>&Type=<type>` 返回 `{"code": 200, "data": {"userBusinessList": [...]}}`：
   - `Type="UserRole"`，`KeyId=<userId>` → `value` 格式 `"[roleId]"`；
   - `Type="RoleFunctions"`，`KeyId=<roleId>` → `value` 为 `"[funcId1][funcId2]..."`，`btnStr` 为 JSON 数组 `[{"funId": 42, "btnStr": "1,2,7,3"}]`；
   - `Type="UserDepot"`，`KeyId=<userId>` → 允许访问的仓库 ID 列表 `"[1][3]"`；
   - `Type="UserCustomer"`，`KeyId=<userId>` → 允许访问的客户 ID 列表 `"[10][12]"`。
2. **按钮编码**：`1`=新增/编辑，`2`=审核，`7`=反审核，`3`=导出/打印。
   - **L1 兼容策略**：`perms.check_action_allowed` 对所有已知 `kind` 做白名单校验（未登记的 `kind` 一律拒绝），对 L2/L3 强制校验对应按钮权限（如 `bill.audit` 需按钮 `2`，`bill.unaudit` 需按钮 `7`，`bill.update`/`master.update` 需按钮 `1`）；对 L1 新建类操作暂不卡 `has_btn`，因为 jshERP 中未显式配置 `btnStr` 的普通成员 `has_btn` 返回 `False`，保持与 v4 成员录单行为一致。
3. **系统配置**：`GET /systemConfig/getCurrentInfo` 返回：
   - `depotFlag`（是否启用仓库数据权限）、`customerFlag`（是否启用客户数据权限）
   - `minusStockFlag`（是否允许负库存）
   - `forceApprovalFlag`（是否强制审核后生效）
   - `multiLevelApprovalFlag`（是否启用多级审核）
   - `materialPriceTaxFlag`（商品价格是否含税）

---

### 5.1 `jsh_function.url` 菜单映射（默认 65 条 + 运行时动态覆盖）

**源码事实**：
- `jsh_function` 表定义见 `jshERP-latest/jshERP-boot/docs/jsh_erp.sql`，`url` 有 `UNIQUE INDEX`；
- `FunctionController.java` 的 `GET /function/list` 返回功能列表；应用 `perms.fetch_function_url_map()` 以 `pageSize=500` 拉取 `id/url`，失败时回落到 `DEFAULT_FUNCTION_URLS`（同样 65 条）；
- 菜单域只由 `url` 前缀决定，**不硬编码 funId 数字**；动态列表缓存 300s，权限上下文本身缓存 15s，变更时 `invalidate_permissions()` 清空两者。

**URL 前缀 → 业务域**（顺序敏感，先具体后宽泛）：

| URL 前缀 | 业务域 |
|---|---|
| `/bill/purchase_` | `purchase` |
| `/bill/sale_`、`/bill/retail_` | `sales` |
| `/bill/allocation_`、`/bill/assemble`、`/bill/disassemble`、`/bill/other_`、`/bill/stock_` | `inventory` |
| `/financial` | `finance` |
| `/material`、`/system/vendor`、`/system/customer`、`/system/member`、`/system/depot`、`/system/account`、`/system/person`、`/system/in_out_item`、`/system/unit` | `master` |
| `/report` | `report` |
| `/system`（含 `/system/*`） | `system` |

**默认 65 条（逐行来自 `jsh_erp.sql`）**：

| id | 菜单名 | `url` | 映射域 |
|---|---|---|---|
| `1` | 系统管理 | `/system` | `system` |
| `13` | 角色管理 | `/system/role` | `system` |
| `14` | 用户管理 | `/system/user` | `system` |
| `15` | 日志管理 | `/system/log` | `system` |
| `16` | 菜单管理 | `/system/function` | `system` |
| `18` | 租户管理 | `/system/tenant` | `system` |
| `21` | 商品管理 | `/material` | `master` |
| `22` | 商品类别 | `/material/material_category` | `master` |
| `23` | 商品信息 | `/material/material` | `master` |
| `24` | 基础资料 | `/systemA` | `system` |
| `25` | 供应商信息 | `/system/vendor` | `master` |
| `26` | 仓库信息 | `/system/depot` | `master` |
| `31` | 经手人管理 | `/system/person` | `master` |
| `32` | 采购管理 | `/bill` | `—` |
| `33` | 采购入库 | `/bill/purchase_in` | `purchase` |
| `38` | 销售管理 | `/billB` | `—` |
| `40` | 调拨出库 | `/bill/allocation_out` | `inventory` |
| `41` | 销售出库 | `/bill/sale_out` | `sales` |
| `44` | 财务管理 | `/financial` | `finance` |
| `59` | 进销存统计 | `/report/in_out_stock_report` | `report` |
| `194` | 收支项目 | `/system/in_out_item` | `master` |
| `195` | 结算账户 | `/system/account` | `master` |
| `197` | 收入单 | `/financial/item_in` | `finance` |
| `198` | 报表查询 | `/report` | `report` |
| `199` | 采购退货 | `/bill/purchase_back` | `purchase` |
| `200` | 销售退货 | `/bill/sale_back` | `sales` |
| `201` | 其它入库 | `/bill/other_in` | `inventory` |
| `202` | 其它出库 | `/bill/other_out` | `inventory` |
| `203` | 支出单 | `/financial/item_out` | `finance` |
| `204` | 收款单 | `/financial/money_in` | `finance` |
| `205` | 付款单 | `/financial/money_out` | `finance` |
| `206` | 转账单 | `/financial/giro` | `finance` |
| `207` | 账户统计 | `/report/account_report` | `report` |
| `208` | 采购统计 | `/report/buy_in_report` | `report` |
| `209` | 销售统计 | `/report/sale_out_report` | `report` |
| `210` | 零售出库 | `/bill/retail_out` | `sales` |
| `211` | 零售退货 | `/bill/retail_back` | `sales` |
| `212` | 收预付款 | `/financial/advance_in` | `finance` |
| `217` | 客户信息 | `/system/customer` | `master` |
| `218` | 会员信息 | `/system/member` | `master` |
| `220` | 多单位 | `/system/unit` | `master` |
| `225` | 零售管理 | `/billC` | `—` |
| `226` | 入库明细 | `/report/in_detail` | `report` |
| `227` | 出库明细 | `/report/out_detail` | `report` |
| `228` | 入库汇总 | `/report/in_material_count` | `report` |
| `229` | 出库汇总 | `/report/out_material_count` | `report` |
| `232` | 组装单 | `/bill/assemble` | `inventory` |
| `233` | 拆卸单 | `/bill/disassemble` | `inventory` |
| `234` | 系统配置 | `/system/system_config` | `system` |
| `235` | 客户对账 | `/report/customer_account` | `report` |
| `236` | 商品属性 | `/material/material_property` | `master` |
| `237` | 供应商对账 | `/report/vendor_account` | `report` |
| `239` | 仓库管理 | `/billD` | `—` |
| `241` | 采购订单 | `/bill/purchase_order` | `purchase` |
| `242` | 销售订单 | `/bill/sale_order` | `sales` |
| `243` | 部门管理 | `/system/organization` | `system` |
| `244` | 库存预警 | `/report/stock_warning_report` | `report` |
| `245` | 插件管理 | `/system/plugin` | `system` |
| `246` | 商品库存 | `/report/material_stock` | `report` |
| `247` | 多属性 | `/material/material_attribute` | `master` |
| `248` | 调拨明细 | `/report/allocation_detail` | `report` |
| `258` | 平台配置 | `/system/platform_config` | `system` |
| `259` | 零售统计 | `/report/retail_out_report` | `report` |
| `260` | 字典管理 | `/system/dict` | `system` |
| `261` | 请购单 | `/bill/purchase_apply` | `purchase` |

> 说明：`/bill`、`/billB`、`/billC`、`/billD` 是父级菜单，`domain_of_url()` 返回空串；它们不直接承载按钮权限，`PermissionContext.has_btn()` 在无域精确映射时回落全局 `btn_codes`，与 v5 兼容。`/systemA` 按 `/system` 前缀归 `system`，其下具体主数据子菜单仍按更具体前缀归 `master`。

**按钮权限组合**：`jsh_user_business.Type="RoleFunctions"` 的 `btnStr` 形如 `[{"funId": 23, "btnStr": "1,3"}]`；应用保留 `btn_by_fun`，按 `funId → url → domain` 汇总 `domain_btn_codes`，并保留无 funId 的 `unmapped_btn_codes` 兼容旧 mock。按钮码 `1` 新增/编辑、`2` 审核、`7` 反审核、`3` 导出/打印。

## 6. 官方报表 URL（14 张）

| 报表键 (`report_official`) | 中文名 | URL | 固定参数 |
|---|---|---|---|
| `account_balance_report` | 账户统计 | `GET /account/listWithBalance` | — |
| `allocation_detail` | 调拨明细 | `GET /depotHead/findAllocationDetail` | `subType=调拨` |
| `buy_in` | 采购统计 | `GET /depotItem/buyIn` | — |
| `customer_statement` | 客户对账 | `GET /depotHead/getStatementAccount` | `supplierType=客户` |
| `supplier_statement` | 供应商对账 | `GET /depotHead/getStatementAccount` | `supplierType=供应商` |
| `in_detail` | 入库明细 | `GET /depotHead/findInOutDetail` | `type=入库` |
| `out_detail` | 出库明细 | `GET /depotHead/findInOutDetail` | `type=出库` |
| `in_summary` | 入库汇总 | `GET /depotHead/findInOutMaterialCount` | `type=入库` |
| `out_summary` | 出库汇总 | `GET /depotHead/findInOutMaterialCount` | `type=出库` |
| `in_out_stock` | 进销存统计 | `GET /depotItem/getInOutStock` | — |
| `material_stock` | 商品库存 | `GET /material/getListWithStock` | `zeroStock=0` |
| `retail_out` | 零售统计 | `GET /depotItem/retailOut` | — |
| `sale_out` | 销售统计 | `GET /depotItem/saleOut` | — |
| `stock_warning` | 库存预警 | `GET /depotItem/findStockWarningCount` | `mpList=""`（K6 必传） |

### 6.1 `stock_warning` 的 `mpList` 实测结论（K6）

- **Java 根因**：`jshERP-latest/jshERP-boot/src/main/java/com/jsh/erp/controller/DepotItemController.java` 的
  `findStockWarningCount()` 中，`@RequestParam(value = "mpList", required = false) String mpList`
  在第 911 行直接执行 `String[] mpArr = mpList.split(",");`，没有判空；不传 `mpList` 会触发
  `NullPointerException` 并被 catch 成 `code=500 / data="获取数据失败"`。
- **应用修复**：`app/core/erp.py` 的 `official_report()` 在 `report_key == "stock_warning"` 分支显式写入
  `params["mpList"] = ""`，随后统一 `urlencode` 调用 `/depotItem/findStockWarningCount`；
  空串经 `split(",")` 为 `[""]`，不会 NPE，也不会改变默认扩展属性筛选。
- **实测结论（主控实盘）**：主控在本机 jshERP 实例调用
  `erp.official_report("stock_warning")`，加入 `mpList=""` 后返回 **`ok=True`** 且携带有效行数据；
  该结论来自主控实盘验证，本工作树不重复伪造行数或延迟数字。
- **回归口径**：离线单测覆盖参数构造；实盘回归由主控按发布检查清单执行，任何失败必须如实记录，
  不得通过省略 `mpList` 或放宽断言制造假绿。
