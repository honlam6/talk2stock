#!/usr/bin/env python3
"""8 大主数据 Java DTO 字段白名单、别名规范化与高危护栏（WP-1 / K1）。

权威依据：`docs/omni/spec/tool-and-action-contract.md` §3（对齐 `jshERP-latest` 实体）。

为什么必须有本模块（R5 / w5_061）：
- jshERP 的 Spring Boot 对未知/错名 JSON 字段**静默忽略**并返回 200，模型传
  `phone_num` 会得到「假成功」——真实生产级写失真；
- 只读汇总字段（`currentAmount`/`allNeedGet`/`allNeedPay`/`advanceIn`）由单据流水
  计算，直接手改等于绕过账务；
- 期初字段（`initialAmount`/`beginNeedGet`/`beginNeedPay`）必须自动升 L3；
- 多单位商品改价缺 `unit`/`barCode` 时静默写默认行 = 24 倍价格事故。

因此所有 `master.create` / `master.update` 的用户字段必须先过
`normalize_master_fields()`：未知字段硬拒、只读字段硬拒、敏感字段升 L3、
多单位改价与序列号/批次/单位组变更走澄清或硬拒。
"""
from ..contracts import ClarificationRequest

# --------------------------------------------------------------------------
# 通用系统禁止字段（所有实体不可写入）
# --------------------------------------------------------------------------
FORBIDDEN_SYSTEM_FIELDS = {
    "id", "tenantId", "tenant_id", "deleteFlag", "delete_flag", "creator",
    "isystem", "createTime", "updateTime",
}

# 商品子表（meList）价格与条码字段：必须按 unit/barCode 精准定位行
MATERIAL_PRICE_FIELDS = {
    "meList.purchaseDecimal": "采购进价",
    "meList.commodityDecimal": "零售价",
    "meList.wholesaleDecimal": "批发价",
    "meList.lowDecimal": "最低售价",
    "meList.barCode": "条码",
}

# 修改前必须查库存与流水的商品属性（有流水硬拒 / 零流水升 L3）
MATERIAL_GUARD_FIELDS = ("enableSerialNumber", "enableBatchNumber", "unitId")

DEPOT_NAME_MAX = 20   # jsh_depot.name varchar(20)


def _norm_key(raw):
    """别名索引键：去空格/下划线/连字符并小写，兼容 phone_num / phoneNum / Phone Num。"""
    s = str(raw or "").strip()
    for ch in (" ", "\t", "_", "-", "　"):
        s = s.replace(ch, "")
    return s.lower()


def _mk(fields, aliases=None, readonly=(), l3=(), structural=(), label="", java=""):
    idx = {}
    for f in fields:
        idx[_norm_key(f)] = f
    for a, canon in (aliases or {}).items():
        idx[_norm_key(a)] = canon
    return {
        "label": label,
        "java": java,
        "fields": tuple(fields),
        "aliases": dict(aliases or {}),
        "readonly": tuple(readonly),
        "l3_fields": tuple(l3),
        "structural": tuple(structural),
        "_index": idx,
    }


MASTER_FIELD_SCHEMAS = {
    "supplier": _mk(
        label="往来单位", java="Supplier.java",
        # beginNeedGet / beginNeedPay 为期初应收/应付：允许写入但强制升 L3（ADR-19）
        fields=("supplier", "type", "contacts", "phoneNum", "telephone", "email", "fax",
                "address", "taxNum", "bankName", "accountNumber", "taxRate", "description",
                "sort", "enabled", "beginNeedGet", "beginNeedPay"),
        aliases={
            "name": "supplier", "单位名称": "supplier", "名称": "supplier",
            "phone_num": "phoneNum", "phone": "phoneNum", "mobile": "phoneNum",
            "手机": "phoneNum", "手机号": "phoneNum",
            "tel": "telephone", "联系电话": "telephone", "座机": "telephone", "电话": "telephone",
            "remark": "description", "note": "description", "备注": "description",
            "bank_name": "bankName", "开户行": "bankName",
            "account_number": "accountNumber", "银行账号": "accountNumber",
            "tax_num": "taxNum", "税号": "taxNum",
            "tax_rate": "taxRate", "税率": "taxRate",
            "联系人": "contacts", "邮箱": "email", "地址": "address", "传真": "fax",
            "期初应收": "beginNeedGet", "期初应付": "beginNeedPay",
            "begin_need_get": "beginNeedGet", "begin_need_pay": "beginNeedPay",
        },
        readonly=("allNeedGet", "allNeedPay", "advanceIn", "currentAmount"),
        l3=("beginNeedGet", "beginNeedPay"),
    ),
    "depot": _mk(
        label="仓库", java="Depot.java",
        fields=("name", "address", "warehousing", "truckage", "type", "sort", "remark",
                "principal", "isDefault", "enabled"),
        aliases={
            "地址": "address",
            "备注": "remark", "desc": "remark", "description": "remark",
            "默认仓": "isDefault", "is_default": "isDefault",
            "搬运费": "truckage", "仓储费": "warehousing",
            "负责人": "principal", "仓库名": "name", "名称": "name",
        },
    ),
    "material": _mk(
        label="商品", java="Material.java + meList",
        fields=("name", "categoryId", "mfrs", "model", "standard", "brand", "mnemonic",
                "color", "unit", "unitId", "expiryNum", "weight", "position", "attribute",
                "remark", "otherField1", "otherField2", "otherField3", "enabled",
                "enableSerialNumber", "enableBatchNumber",
                "meList.purchaseDecimal", "meList.commodityDecimal",
                "meList.wholesaleDecimal", "meList.lowDecimal", "meList.barCode"),
        aliases={
            "category_id": "categoryId", "unit_id": "unitId", "expiry_num": "expiryNum",
            "备注": "remark", "description": "remark", "商品名称": "name", "名称": "name",
            "进价": "meList.purchaseDecimal", "采购价": "meList.purchaseDecimal",
            "purchase_price": "meList.purchaseDecimal", "purchaseDecimal": "meList.purchaseDecimal",
            "零售价": "meList.commodityDecimal", "retail_price": "meList.commodityDecimal",
            "售价": "meList.commodityDecimal", "sale_price": "meList.commodityDecimal",
            "selling_price": "meList.commodityDecimal",
            "commodityDecimal": "meList.commodityDecimal",
            "批发价": "meList.wholesaleDecimal", "wholesale_price": "meList.wholesaleDecimal",
            "wholesaleDecimal": "meList.wholesaleDecimal",
            "最低售价": "meList.lowDecimal", "low_price": "meList.lowDecimal",
            "lowDecimal": "meList.lowDecimal",
            "条码": "meList.barCode", "barcode": "meList.barCode", "barCode": "meList.barCode",
            "制造商": "mfrs", "型号": "model", "规格": "standard", "品牌": "brand",
            "单位": "unit", "保质期": "expiryNum",
        },
        # meList / stock 为结构化透传字段（erp.master_create 依赖），不参与别名与白名单拒绝
        structural=("meList", "stock"),
    ),
    "account": _mk(
        label="结算账户", java="Account.java",
        fields=("name", "serialNo", "remark", "sort", "isDefault", "enabled", "initialAmount"),
        aliases={
            "serial_no": "serialNo", "账号": "serialNo", "卡号": "serialNo",
            "备注": "remark", "description": "remark",
            "is_default": "isDefault", "默认账户": "isDefault",
            "initial_amount": "initialAmount", "期初余额": "initialAmount",
            "账户名称": "name", "名称": "name",
        },
        readonly=("currentAmount",),
        l3=("initialAmount",),
    ),
    "person": _mk(
        label="经手人", java="Person.java",
        fields=("name", "type", "sort", "enabled"),
        aliases={"姓名": "name", "名称": "name", "类型": "type"},
    ),
    "in_out_item": _mk(
        label="收支项目", java="InOutItem.java",
        fields=("name", "type", "remark", "sort", "enabled"),
        aliases={"备注": "remark", "description": "remark", "类型": "type", "名称": "name"},
    ),
    "unit": _mk(
        label="计量单位", java="Unit.java",
        fields=("name", "basicUnit", "otherUnit", "otherUnitTwo", "otherUnitThree",
                "ratio", "ratioTwo", "ratioThree", "enabled"),
        aliases={"basic_unit": "basicUnit", "other_unit": "otherUnit",
                 "other_unit_two": "otherUnitTwo", "other_unit_three": "otherUnitThree",
                 "ratio_two": "ratioTwo", "ratio_three": "ratioThree",
                 "基本单位": "basicUnit", "副单位": "otherUnit", "名称": "name"},
    ),
    "category": _mk(
        label="商品分类", java="MaterialCategory.java",
        fields=("name", "categoryLevel", "parentId", "serialNo", "sort", "remark"),
        aliases={"parent_id": "parentId", "serial_no": "serialNo", "备注": "remark",
                 "description": "remark", "名称": "name"},
    ),
}

ENTITY_LABELS = {k: v["label"] for k, v in MASTER_FIELD_SCHEMAS.items()}

# --------------------------------------------------------------------------
# 主数据实体语义模型（单一事实来源）
# jshERP 中「客户 / 供应商 / 会员」共用 jsh_supplier 存储实体，靠 type 区分。
# 工具 schema、prompt 规则、入参规范化、草稿标题全部从这里派生，禁止各层各写一套。
# --------------------------------------------------------------------------
SUPPLIER_ENTITY = "supplier"
SUPPLIER_TYPE_VALUES = ("供应商", "客户", "会员")
SUPPLIER_TYPE_ALIASES = {
    "supplier": "供应商", "vendor": "供应商", "供应商": "供应商",
    "customer": "客户", "client": "客户", "客户": "客户",
    "member": "会员", "会员": "会员",
}
MASTER_ENTITY_ALIASES = {
    "supplier": (SUPPLIER_ENTITY, None), "供应商": (SUPPLIER_ENTITY, None),
    "往来单位": (SUPPLIER_ENTITY, None),
    "customer": (SUPPLIER_ENTITY, "客户"), "client": (SUPPLIER_ENTITY, "客户"),
    "客户": (SUPPLIER_ENTITY, "客户"),
    "member": (SUPPLIER_ENTITY, "会员"), "会员": (SUPPLIER_ENTITY, "会员"),
}


def canonical_master_entity(raw_entity):
    """把外部实体名规范化为 (存储实体, 强制 type)；未知实体原样返回。"""
    raw = str(raw_entity or "").strip().lower()
    return MASTER_ENTITY_ALIASES.get(raw, (raw, None))


def normalize_supplier_type(value):
    val = str(value or "").strip()
    return SUPPLIER_TYPE_ALIASES.get(val.lower(), val)


def master_display_label(entity, fields):
    """草稿展示用实体标签：往来单位优先展示客户/供应商/会员类型。"""
    if entity == SUPPLIER_ENTITY:
        t = (fields or {}).get("type")
        if t:
            return t
    return ENTITY_LABELS.get(entity, entity)


def validate_master_required(entity, fields):
    """新建主数据必填字段校验（按实体类型统一出口）。"""
    fields = fields or {}
    if entity == SUPPLIER_ENTITY:
        errs = []
        if not fields.get("supplier"):
            errs.append("往来单位必须提供名称（supplier）")
        if not fields.get("type"):
            errs.append(
                "往来单位必须明确类型（type=" + "/".join(SUPPLIER_TYPE_VALUES) +
                "）；新建客户请传 type=客户，供应商传 type=供应商，会员传 type=会员"
            )
        return errs
    if entity in ENTITY_LABELS and not fields.get("name"):
        return [f"{ENTITY_LABELS[entity]}必须提供名称（name）"]
    return []


MASTER_ENTITY_IDS = "material|supplier|depot|account|person|in_out_item|unit|category"
_MASTER_TYPE_ENUM = "/".join(SUPPLIER_TYPE_VALUES)

MASTER_CREATE_ARGS_SCHEMA = {
    "type": "object",
    "properties": {
        "entity": {
            "type": "string",
            "description": (
                f"{MASTER_ENTITY_IDS}；客户/供应商/会员都传 entity=supplier，"
                f"并用 fields.type 区分（{_MASTER_TYPE_ENUM}）"
            ),
        },
        "fields": {
            "type": "object",
            "additionalProperties": True,
            "description": (
                f"主数据字段字典；entity=supplier 必须包含 supplier（名称）与 type（{_MASTER_TYPE_ENUM}）；"
                "例如新建客户：{\"supplier\":\"cuhksz\",\"type\":\"客户\"}"
            ),
        },
    },
    "required": ["entity", "fields"],
}
MASTER_CREATE_EXAMPLES = [
    f"新建客户叫天河商贸 → entity=supplier, fields={{supplier:'天河商贸', type:'{SUPPLIER_TYPE_VALUES[1]}'}}",
    f"新建供应商叫宏远包装 → entity=supplier, fields={{supplier:'宏远包装', type:'{SUPPLIER_TYPE_VALUES[0]}'}}",
    "添加一个新仓库叫冷链仓 → entity=depot, fields={name:'冷链仓'}",
]
MASTER_ENTITY_PROMPT_RULE = (
    "支持的主数据实体：商品（material）、往来单位（supplier：客户/供应商/会员）、仓库（depot）、"
    "账户（account）、经手人（person）、收支项目（in_out_item）、计量单位（unit）、商品分类（category）。"
    f"客户/供应商/会员共用往来单位实体，必须用 fields.type 区分（{_MASTER_TYPE_ENUM}）；"
    "用户说客户必须传 entity=supplier, fields.type='客户'，供应商传 type='供应商'，会员传 type='会员'；禁止漏传 type 或把客户建成供应商。"
)

_ENUM_FIELDS = {
    (SUPPLIER_ENTITY, "type"): SUPPLIER_TYPE_VALUES,
    ("person", "type"): ("业务员", "财务员"),
    ("in_out_item", "type"): ("收入", "支出"),
}


def canonical_field(entity, raw_key):
    """把用户/模型给的原始字段名映射为 Java camelCase 规范名；未知返回 None。"""
    schema = MASTER_FIELD_SCHEMAS.get(str(entity or "").strip().lower())
    if not schema:
        return None
    return schema["_index"].get(_norm_key(raw_key))


def is_readonly_field(entity, raw_key):
    schema = MASTER_FIELD_SCHEMAS.get(str(entity or "").strip().lower())
    if not schema:
        return False
    key = str(raw_key or "")
    return key in schema["readonly"] or canonical_field(entity, key) in schema["readonly"]


def _material_flow_count(erp, material_id):
    """查商品历史单据流水条数（jsh_depot_item）。返回 (count, known)。"""
    if erp is None or not material_id:
        return 0, False
    if hasattr(erp, "material_flow_count"):
        try:
            return int(erp.material_flow_count(material_id)), True
        except Exception:
            return 0, False
    try:
        from .. import dbread as dbmod
        from .. import ledger as ledgermod
        sql = (
            "SELECT COUNT(1) AS cnt FROM jsh_depot_item di "
            "JOIN jsh_depot_head h ON h.id = di.header_id "
            f"WHERE di.material_id = {int(material_id)} "
            "AND IFNULL(di.delete_flag,'0')!='1' AND IFNULL(h.delete_flag,'0')!='1' "
            f"AND h.tenant_id = {ledgermod.tenant_subquery()}"
        )
        rows = dbmod._run(sql, limit=1)["rows"]
        return int((rows[0] or {}).get("cnt") or 0) if rows else 0, True
    except Exception:
        return 0, False


def _material_stock(erp, material_id):
    if erp is None or not hasattr(erp, "stock"):
        return None
    try:
        return erp.stock(material_id)
    except Exception:
        return None


def check_material_guard(erp, material_row, changed_fields):
    """序列号/批次/单位组变更护栏：有库存或流水硬拒；零库存零流水升 L3；查不到则 fail-closed 拒绝。"""
    guards = [f for f in (changed_fields or []) if f in MATERIAL_GUARD_FIELDS]
    if not guards:
        return {"errors": [], "l3": False, "l3_fields": []}
    mid = (material_row or {}).get("id")
    stock = _material_stock(erp, mid)
    flows, known = _material_flow_count(erp, mid)
    if stock is None or not known:
        return {
            "errors": [f"无法现查商品库存/单据流水状态，拒绝修改 {'、'.join(guards)}（fail-closed，请稍后重试）"],
            "l3": False, "l3_fields": [],
        }
    try:
        stock_v = float(stock)
    except (TypeError, ValueError):
        return {"errors": [f"商品库存返回值异常（{stock!r}），拒绝修改 {'、'.join(guards)}"],
                "l3": False, "l3_fields": []}
    if abs(stock_v) > 1e-9 or flows > 0:
        return {
            "errors": [f"商品已有库存（{stock_v:g}）或历史单据流水（{flows} 条），"
                       f"禁止修改 {'、'.join(guards)}（会破坏序列号/批次/单位组账实一致性）"],
            "l3": False, "l3_fields": [],
        }
    return {"errors": [], "l3": True, "l3_fields": list(guards)}


def _me_list(material_row):
    rows = (material_row or {}).get("meList")
    return [dict(r) for r in rows] if isinstance(rows, list) else []


def _match_me_row(me_list, unit="", bar_code=""):
    """在多单位 meList 中按 unit / barCode 精准定位行；返回 (index, how)。"""
    u = str(unit or "").strip()
    b = str(bar_code or "").strip()
    if b:
        for i, r in enumerate(me_list):
            if str(r.get("barCode") or "").strip() == b:
                return i, "barCode"
    if u:
        for i, r in enumerate(me_list):
            for k in ("commodityUnit", "unit", "otherUnit", "basicUnit"):
                if str(r.get(k) or "").strip() == u:
                    return i, "unit"
    return None, ""


def _price_clarification(entity, me_list, pending):
    opts = []
    for r in me_list:
        opts.append({
            "unit": str(r.get("commodityUnit") or r.get("unit") or ""),
            "barCode": str(r.get("barCode") or ""),
            "purchaseDecimal": r.get("purchaseDecimal"),
            "commodityDecimal": r.get("commodityDecimal"),
            "wholesaleDecimal": r.get("wholesaleDecimal"),
            "lowDecimal": r.get("lowDecimal"),
            "defaultFlag": str(r.get("defaultFlag") or ""),
        })
    labels = "、".join(sorted({MATERIAL_PRICE_FIELDS.get(k, k) for k in pending}))
    clar = ClarificationRequest(
        kind="master.update",
        domain="master",
        title="多单位商品改价需先选择单位",
        question=(f"该商品存在 {len(me_list)} 个计量单位/条码行，修改{labels}必须先指定 unit 或 barCode，"
                  f"严禁静默改默认行（可能造成整箱价写成单瓶价）。请选择要修改的单位："),
        missing_fields=[{"field": "unit", "label": "计量单位", "reason": "多单位商品改价必须指定 unit 或 barCode",
                         "required": True}],
        candidates=[{"field": "unit", "options": opts}],
        partial_payload={"entity": entity, "pending_price_fields": sorted(pending)},
    )
    return clar.to_dict()


def normalize_master_fields(entity, raw_changes, erp=None, before=None, for_create=False,
                            unit="", bar_code=""):
    """把用户/模型传入的字段字典规范化为可安全写回 jshERP 的 Java camelCase 字段。

    返回 dict：
      ok            是否可继续生成草稿
      fields        规范化后的字段（商品价格字段折叠为全量 meList）
      errors        硬拦截错误（未知/只读/系统字段、校验失败、护栏拒绝）
      warnings      提示
      l3 / l3_fields  需要自动升 L3 的字段
      clarification 需要澄清时返回 ClarificationRequest dict（此时 ok=False 且无 fields）
      aliases_applied  {原始键: 规范键}

    unit / bar_code：多单位商品改价的**定位符**（来自 payload 顶层，或在改价请求中
    由 changes 里的 unit/barCode 充当），只用于定位 meList 行，绝不写回主表基本单位。
    """
    ent = str(entity or "").strip().lower()
    schema = MASTER_FIELD_SCHEMAS.get(ent)
    out = {"ok": True, "entity": ent, "fields": {}, "errors": [], "warnings": [],
           "l3": False, "l3_fields": [], "clarification": None, "aliases_applied": {}}
    if not schema:
        out["ok"] = False
        out["errors"].append(f"不支持的主数据实体：{entity}")
        return out

    label = schema["label"]
    price_changes = {}
    for raw_key, value in dict(raw_changes or {}).items():
        rk = str(raw_key)
        if rk in FORBIDDEN_SYSTEM_FIELDS or _norm_key(rk) in {_norm_key(x) for x in FORBIDDEN_SYSTEM_FIELDS}:
            out["errors"].append(f"{label}禁止写入系统字段「{rk}」（jshERP 自动注入/维护）")
            continue
        if rk in schema["structural"]:
            out["fields"][rk] = value
            continue
        canon = canonical_field(ent, rk)
        if canon is None:
            if is_readonly_field(ent, rk):
                out["errors"].append(f"只读统计字段禁止直接修改：{rk}")
            else:
                out["errors"].append(f"{label}不支持字段「{rk}」（未知字段会被 jshERP 静默忽略导致假成功，已拦截）")
            continue
        if canon in schema["readonly"]:
            out["errors"].append(f"只读统计字段禁止直接修改：{canon}（由单据流水计算）")
            continue
        if canon != rk:
            out["aliases_applied"][rk] = canon
        if canon in MATERIAL_PRICE_FIELDS:
            price_changes[canon] = value
            continue
        enum = _ENUM_FIELDS.get((ent, canon))
        if enum and str(value).strip():
            val = str(value).strip()
            if (ent, canon) == (SUPPLIER_ENTITY, "type"):
                val = normalize_supplier_type(val)
            if val not in enum:
                out["errors"].append(f"{label}字段 {canon} 取值非法：{value}（仅支持 {'/'.join(enum)}）")
                continue
            value = val
        if canon == "name" and ent == "depot":
            nm = str(value or "").strip()
            if len(nm) > DEPOT_NAME_MAX:
                out["errors"].append(f"仓库名称最多 {DEPOT_NAME_MAX} 个字符（jsh_depot.name 字段上限），当前 {len(nm)}")
                continue
        out["fields"][canon] = value

    if price_changes:
        if "meList" in out["fields"]:
            out["errors"].append("请勿同时传 meList 子表与价格字段（改价请只传价格字段 + unit/barCode 定位）")
        else:
            raw = dict(raw_changes or {})
            # —— 定位符提取：改价请求里的 unit / barCode 只用于定位 meList 行 ——
            if "unit" in raw and "unit" in out["fields"]:
                unit = unit or str(raw.get("unit") or "")
                out["fields"].pop("unit", None)
                out["warnings"].append("改价请求中的 unit 仅作多单位定位符，未写回商品基本单位")
            raw_bar = ""
            for k in ("barCode", "barcode", "bar_code"):
                if k in raw:
                    raw_bar = str(raw.get(k) or "")
                    break
            if raw_bar and len(price_changes) > 1 and "meList.barCode" in price_changes:
                # 同时改价 + 传条码：条码只作定位符，不改写条码本身
                bar_code = bar_code or raw_bar
                price_changes.pop("meList.barCode", None)
            elif raw_bar and "meList.barCode" not in price_changes:
                bar_code = bar_code or raw_bar

            me_list = _me_list(before)
            if for_create and not me_list:
                # 新建商品：由 erp.master_create 用扁平价格键兜底构造默认 meList
                for canon, val in price_changes.items():
                    out["fields"][canon.split(".", 1)[1]] = val
            elif not me_list:
                out["errors"].append("未取到商品多单位子表 meList，无法安全改价（fail-closed）")
            elif len(me_list) <= 1:
                row = me_list[0]
                for canon, val in price_changes.items():
                    row[canon.split(".", 1)[1]] = val
                out["fields"]["meList"] = me_list
            else:
                idx, how = _match_me_row(me_list, unit, bar_code)
                if idx is None:
                    out["ok"] = False
                    out["clarification"] = _price_clarification(ent, me_list, price_changes.keys())
                    out["fields"] = {}
                    return out
                row = me_list[idx]
                for canon, val in price_changes.items():
                    row[canon.split(".", 1)[1]] = val
                out["fields"]["meList"] = me_list
                out["warnings"].append(
                    f"已按{('条码' if how == 'barCode' else '单位')}「{bar_code or unit}」定位多单位价格行")

    if ent == "material":
        guard = check_material_guard(erp, before, list(out["fields"].keys()))
        out["errors"].extend(guard["errors"])
        if guard["l3"]:
            out["l3"] = True
            out["l3_fields"].extend(guard["l3_fields"])

    l3_hit = [f for f in out["fields"] if f in schema["l3_fields"]]
    if l3_hit:
        out["l3"] = True
        out["l3_fields"].extend(l3_hit)
        out["warnings"].append(f"修改期初/敏感字段 {'、'.join(sorted(set(l3_hit)))} 已自动升为 L3 高危（需管理员 + 确认码）")

    out["ok"] = not out["errors"] and out["clarification"] is None
    return out
