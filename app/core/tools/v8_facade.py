#!/usr/bin/env python3
"""Omni v8 领域门面工具层 —— **从注册表派生**，不再手工复制元数据。

根因修复（v8 手写门面 → 派生门面）：
1. 手写门面把底层工具的**枚举/类型/必填/风险等级/权限**抄了一遍，于是：
   - `draft_finance` 描述写中文「收/付/转账/收入/支出/预付」，底层只认英文码
     `money_in|money_out|item_in|item_out|giro|advance_in` → 模型必然被拒、反复重试烧步；
   - `draft_workflow` 声明 L2 却包着 L3 的作废；`draft_finance`/`draft_master` 声明 L1 却包着 L2；
   - 底层必需参数（`in_out_item_id`/`attachment`/`link_apply`/`pay_type`/`bill_no`…）被吞掉；
   - 未知参数被静默转发，底层忽略，模型误以为生效；
   - `omni.write_levels` 配置门在挂载期被绕过，派发期又读另一份配置。
2. 现在门面的 **schema / 风险 / read_only / mutates / terminal_on_draft / 域** 全部由
   `REGISTRY` 中被映射的底层工具**自动派生**（风险取最大、写属性取并集、参数取并集、
   描述自动附上每个 action 的必填参数），派发时按**目标工具的 schema 严格校验**
   （拒绝未声明参数）并用**同一份 omni 配置**做权限判定。
3. 风险等级混合的门面被拆开（`draft_void` / `draft_finance_update` / `draft_master_update`），
   保证「挂载期门禁」与「派发期门禁」一致，不靠一个撒谎的 risk 字段。
4. 所有 handler 返回统一信封（`core.toolresult`），权限拒绝保留 `PERMISSION_DENIED`，
   不再被误报成 `DIRTY_DATA_ERROR`。
"""
import json

from .. import config as cfgmod
from .. import memory as memmod
from .. import perms as permsmod
from .. import session_search as ssmod
from ..runtime.validator import validate_tool_args
from ..toolresult import error_envelope
from . import ToolSpec, REGISTRY, ensure_loaded

#: 门面工具总 Schema 上限（tokens）。
#: 实测（o200k_base 真实分词器）：当前 18 个派生门面 = 2,993 tok（预算 3,000）；
#: 启发式估算（无 tiktoken 时）作为回归护栏；V8_FACADE_TOKEN_CEILING=3800 不放宽。
#: 旧版手写 13 门面虽只有 1605 tok，但丢失了底层枚举/必填/类型（draft_finance 描述写中文、
#: 底层只认英文码 → 起草必然失败），并把 L3 作废伪装成 L2。正确性优先于 token  diet。
V8_FACADE_TOKEN_CEILING = 3800

_RISK_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

# ---------------------------------------------------------------------------
# 单一事实来源：门面 → (选择器属性名, {选择器取值: 底层工具}, 业务描述)
# 风险等级混合的门面必须拆开，保证声明与实际一致。
# ---------------------------------------------------------------------------
FACADE_TARGETS = {
    "draft_bill": {
        "sel": "kind",
        "base": "起草进销存单据（只出草稿）",
        "map": {
            "order": "draft_order",
            "purchase_order": "draft_purchase_order",
            "sales_order": "draft_sales_order",
            "order_to_bill": "draft_order_to_bill",
            "transfer": "draft_transfer",
            "assemble": "draft_assemble",
            "stocktake": "draft_stocktake",
            "batch": "draft_order",
        },
    },
    "draft_finance": {
        "sel": "action",
        "base": "起草财务单（只出草稿）",
        "map": {"create": "draft_finance"},
    },
    "draft_finance_update": {
        "sel": "action",
        "base": "起草改未审财务单（只出草稿）",
        "map": {"update": "draft_finance_update"},
    },
    "draft_master": {
        "sel": "action",
        "base": "起草建主数据（只出草稿）",
        "map": {"create": "draft_master_create"},
    },
    "draft_master_update": {
        "sel": "action",
        "base": "起草改/启停主数据（只出草稿）",
        "map": {"update": "draft_master_update", "toggle": "draft_master_toggle"},
    },
    "draft_workflow": {
        "sel": "action",
        "base": "起草单据流转（改单/审/反审/结案，只出草稿）",
        "map": {
            "update": "draft_bill_update",
            "audit": "draft_bill_audit",
            "close": "draft_order_close",
        },
    },
    "draft_void": {
        "sel": "action",
        "base": "起草作废未审单据（L3，仅管理员）",
        "map": {"void": "draft_bill_void"},
    },
    "erp_bills": {
        "sel": "action",
        "base": "查单据",
        "map": {
            "query": "query_bills",
            "recent": "recent_bills",
            "detail": "bill_detail",
            "history": "search_history",
            "purchase_orders": "purchase_orders",
            "sales_orders": "sales_orders",
            "fulfillment": "order_fulfillment",
            "ops_summary": "ops_summary",
            "retail": "retail_summary",
        },
    },
    "erp_finance": {
        "sel": "action",
        "base": "查财务",
        "map": {
            "balance": "account_balance",
            "debts": "debts",
            "bills": "financial_bills",
            "unpaid": "unpaid_bills",
            "statement": "party_statement",
        },
    },
    "erp_inventory": {
        "sel": "action",
        "base": "查库存",
        "map": {
            "stock": "stock_query",
            "low_stock": "low_stock",
            "value": "stock_value",
            "warning": "stock_warning_detail",
            "trace": "stock_trace",
            "allocation": "allocation_records",
            "assemble": "assemble_records",
            "restock_suggest": "procurement_suggest",
        },
    },
    "erp_master": {
        "sel": "action",
        "base": "查主数据",
        "map": {"search": "master_search", "count": "master_count"},
    },
    "erp_report": {
        "sel": "action",
        "base": "查报表",
        "map": {
            "today": "today_stats",
            "month": "month_stats",
            "inout": "report_inout_summary",
            "profit": "report_profit",
            "party_rank": "report_party_rank",
            "official": "report_official",
        },
    },
    "erp_sql": {
        "sel": "action",
        "base": "复杂查询兜底（只读 SELECT）",
        "map": {"query": "sql_query", "schema": "db_schema"},
    },
    "erp_system": {
        "sel": "action",
        "base": "系统信息与导出",
        "map": {
            "permissions": "my_permissions",
            "docs": "search_docs",
            "logs": "system_logs",
            "messages": "system_messages",
            "export": "export_report",
        },
    },
}

#: 显式豁免：门面**故意不暴露**的底层参数（必须写理由；其余参数一律自动暴露）
PARAM_EXEMPTIONS = {
    ("draft_workflow", "draft_bill_audit"): {
        "id": "按 ID 流转缺少乐观锁快照，会被拒绝；统一要求单号",
        "ids": "同上，批量按 ID 会被拒绝；统一要求单号列表",
    },
    ("draft_workflow", "draft_order_close"): {
        "id": "按 ID 结案缺少乐观锁快照，会被拒绝；统一要求单号",
        "ids": "同上",
    },
    ("draft_void", "draft_bill_void"): {
        "id": "按 ID 作废缺少乐观锁快照，会被拒绝；统一要求单号",
        "ids": "同上",
    },
}


def _targets_of(name):
    return [REGISTRY.get(t) for t in FACADE_TARGETS[name]["map"].values()]


def _merge_prop_schema(old, new, conflicts, key):
    """递归合并同名属性 schema：枚举取并集、数组对象并集；类型冲突记录但不静默撒谎。"""
    if old.get("type") != new.get("type"):
        conflicts.append("%s: %s vs %s" % (key, old.get("type"), new.get("type")))
    out = dict(old)
    if old.get("enum") or new.get("enum"):
        out["enum"] = list(dict.fromkeys(list(old.get("enum") or []) + list(new.get("enum") or [])))
    if old.get("type") == "array" and new.get("type") == "array":
        oi, ni = old.get("items"), new.get("items")
        if isinstance(oi, dict) and isinstance(ni, dict):
            if oi.get("type") == "object" and ni.get("type") == "object":
                merged_item = _merge_object_schema(oi, ni, conflicts, key + "[]")
                out["items"] = merged_item
    if old.get("type") == "object" and new.get("type") == "object":
        out = _merge_object_schema(old, new, conflicts, key)
    if old.get("additionalProperties") is True or new.get("additionalProperties") is True:
        out["additionalProperties"] = True
    return out


def _merge_object_schema(old, new, conflicts, key):
    out = dict(old)
    props = dict(old.get("properties") or {})
    for k, v in (new.get("properties") or {}).items():
        if not isinstance(v, dict):
            continue
        if k in props and isinstance(props[k], dict):
            props[k] = _merge_prop_schema(props[k], v, conflicts, key + "." + k)
        elif k not in props:
            props[k] = dict(v)
    if props:
        out["properties"] = props
    if old.get("additionalProperties") is True or new.get("additionalProperties") is True:
        out["additionalProperties"] = True
    req = list(dict.fromkeys(list(old.get("required") or []) + list(new.get("required") or [])))
    if req and len(req) == len(old.get("required") or []) and old.get("required"):
        out["required"] = list(old.get("required") or [])
    elif req and not old.get("required") and len(req) == len(new.get("required") or []):
        out["required"] = req
    else:
        # 各目标 required 不同时只保留共同交集，避免并集把可选字段变成必填
        common = [r for r in req if r in (old.get("required") or []) and r in (new.get("required") or [])]
        if common:
            out["required"] = common
        else:
            out.pop("required", None)
    return out


def _build_schema(name):
    """由底层工具 schema 派生门面 schema：单一选择器、参数/嵌套属性并集、按动作必填写入 x-action-required。"""
    cfg = FACADE_TARGETS[name]
    sel = cfg["sel"]
    props, conflicts = {}, []
    action_required = {}
    for action, target_name in cfg["map"].items():
        tsp = REGISTRY.get(target_name)
        if tsp is None:
            continue
        exempt = PARAM_EXEMPTIONS.get((name, target_name), {})
        tprops = tsp.args_schema.get("properties") or {}
        treq = list(tsp.args_schema.get("required") or [])
        if tsp.args_schema.get("x-any-required"):
            action_required[action] = [list(x) for x in tsp.args_schema.get("x-any-required") or []]
        elif treq:
            reqs = [r for r in treq if r != sel]
            if reqs:
                action_required[action] = [reqs]
        for k, p in tprops.items():
            if k == sel or k in exempt or not isinstance(p, dict):
                continue
            if k in props:
                props[k] = _merge_prop_schema(props[k], p, conflicts, k)
            else:
                props[k] = dict(p)
    props[sel] = {"type": "string", "enum": sorted(cfg["map"].keys())}
    if name == "erp_inventory":
        action_required["stock"] = [["material"], ["material_id"], ["depot"], ["min_stock"], ["top"]]
    out = {"type": "object", "properties": props, "required": [sel]}
    if action_required:
        out["x-action-required"] = action_required
    if name == "erp_inventory":
        other_actions = sorted(a for a in cfg["map"].keys() if a != "stock")
        out["anyOf"] = [
            {"anyOf": [{"required": [f]} for f in ("material", "material_id", "depot", "min_stock", "top")]},
            {"properties": {"action": {"enum": other_actions}}, "required": ["action"]},
        ]
    return out, conflicts


_DESC_BY_TOOL = {
    "draft_bill": ("起草进销存单据（只出草稿）。kind=order 传 text 或 biz+items；purchase_order/sales_order 传 party+items；"
                   "transfer 传 depot+to_depot+items；assemble 传 biz+items；stocktake 传 depot+items；"
                   "order_to_bill 传 order_number；batch 传 bills"),
    "erp_inventory": "查库存。stock=商品/按仓Top/阈值（问「还有多少库存」用 stock）；low_stock=预警；value=货值；trace=流水；allocation=调拨记录；assemble=组装记录",
    "erp_report": "查报表。month 传 month；official 传 report_key+开始/结束日期；today/top 按需",
}


def _build_desc(name):
    """业务描述保持精简；必填同时由 schema x-action-required/anyOf 和服务端校验共同保证。"""
    if name in _DESC_BY_TOOL:
        return _DESC_BY_TOOL[name]
    return str(FACADE_TARGETS[name]["base"])


#: 只对这些语义不自明/格式关键的参数保留极短说明，其余仅保留 type/enum/items（K9 冷启动预算）
_DESC_KEEP = {
    "entity", "status", "sql", "oper_time", "replace_slot", "pay_amount",
    "to_status", "min_stock", "material", "depot", "party", "items", "top",
    "ftype", "reason", "number",
}

#: 按 (门面工具, 参数名) 给出「完整且更短」的模型可见说明，替代盲截。
_DESC_SHORT = {
    "entity": "material|supplier|customer|member|depot|account|person|in_out_item|unit|department",
    "status": "0草稿;1已审;2已完成;3部分完成",
    "sql": "SELECT;加delete_flag='0'",
    "oper_time": "YYYY-MM-DD",
    "replace_slot": "槽位号",
    "pay_amount": "实付/实收",
    "to_status": "1审核/0反审核",
    "min_stock": "库存阈值",
    "material": "商品名",
    "depot": "仓库",
    "party": "往来单位",
    "items": "明细",
    "top": "返回条数",
    "ftype": "收款|付款|收入|支出|转账|收预付款",
    "reason": "原因",
    "number": "单号",
}

#: 工具相关的参数说明（同名参数在不同门面工具里语义不同，按工具区分）
_DESC_SHORT_BY_TOOL = {
    ("draft_bill", "text"): "原话",
    ("draft_bill", "party"): "往来单位名",
    ("draft_bill", "account"): "账户名",
    ("draft_bill", "biz"): "子类型码",
    ("draft_finance", "party"): "往来单位(转账可空)",
    ("draft_finance", "number"): "财务单号",
    ("draft_finance_update", "number"): "财务单号",
    ("draft_void", "number"): "单号",
    ("draft_workflow", "number"): "原单号",
    ("erp_bills", "number"): "单号",
    ("erp_bills", "status"): "0草稿;1已审;2已完成;3部分完成",
    ("erp_system", "status"): "1未读;2已读",
}


def _compact_prop(p, tool_name, name, max_desc=48, depth=0):
    if not isinstance(p, dict):
        return p
    nv = {kk: vv for kk, vv in p.items()
          if kk in ("type", "enum", "items", "additionalProperties", "default", "minimum", "maximum")}
    if isinstance(p.get("items"), dict):
        it = p["items"]
        if it.get("type") == "object" and it.get("properties"):
            cprops = {ik: _compact_prop(iv, tool_name, "", max_desc, depth + 1)
                      for ik, iv in it["properties"].items()}
            citems = {"type": "object", "properties": cprops}
            if it.get("required"):
                citems["required"] = list(it["required"])
            if it.get("additionalProperties") is True:
                citems["additionalProperties"] = True
            nv["items"] = citems
        else:
            nv["items"] = {kk: vv for kk, vv in it.items() if kk in ("type", "enum", "additionalProperties")}
    if depth == 0:
        desc = str(p.get("description") or "").strip()
        short = _DESC_SHORT_BY_TOOL.get((tool_name, name)) or _DESC_SHORT.get(name)
        if short and name in _DESC_KEEP and not nv.get("enum"):
            nv["description"] = short
        elif desc and name in _DESC_KEEP and not nv.get("enum"):
            nv["description"] = desc[:max_desc]
    return nv


def _build_compact_schema(schema, max_desc=48, tool_name=""):
    props = {k: _compact_prop(p, tool_name, k, max_desc)
             for k, p in (schema.get("properties") or {}).items()}
    out = {"type": "object", "properties": props}
    if schema.get("required"):
        out["required"] = list(schema["required"])
    if schema.get("anyOf"):
        out["anyOf"] = schema["anyOf"]
    # x-action-required 保留在 args_schema（校验/测试/前端契约）；模型可见面由精简 description 表达，
    # 省出 K9 冷启动预算给关键动作提示。
    return out


def _synthesize_text(payload):
    """目标工具需要 text 而模型给了结构化字段时，拼一段可解析的自然语言。"""
    parts = []
    if payload.get("biz"):
        parts.append(str(payload["biz"]))
    if payload.get("party"):
        parts.append("往来单位：%s" % payload["party"])
    if payload.get("depot"):
        parts.append("仓库：%s" % payload["depot"])
    if payload.get("to_depot"):
        parts.append("转入仓库：%s" % payload["to_depot"])
    if payload.get("account"):
        parts.append("账户：%s" % payload["account"])
    if isinstance(payload.get("items"), list):
        for it in payload["items"]:
            if isinstance(it, dict):
                parts.append("%s 数量%s%s 单价%s" % (
                    it.get("name", ""), it.get("qty", ""), it.get("unit", ""), it.get("price", "")))
    if payload.get("remark"):
        parts.append("备注：%s" % payload["remark"])
    return "，".join(p for p in parts if p)


def _dispatch_underlying(target_name, args, ctx):
    """按目标工具的 schema 严格校验 + 同一份配置做权限判定 + 调用。"""
    sp = REGISTRY.get(target_name)
    if sp is None:
        return error_envelope("未找到底层工具：%s" % target_name, "UNKNOWN_ACTION")
    omni_cfg = getattr(ctx, "omni_cfg", None) or cfgmod.omni_config()
    allowed, reason = permsmod.check_tool_allowed(sp, perm_ctx=ctx.perm_ctx, omni_cfg=omni_cfg)
    if not allowed:
        return error_envelope(reason or ("无权调用 %s" % target_name), "PERMISSION_DENIED",
                              tool=target_name)
    clean = {k: v for k, v in (args or {}).items() if v is not None}
    ok, cleaned, errs = validate_tool_args(sp.args_schema, clean, strict=True)
    if not ok:
        return error_envelope("参数校验失败：" + "；".join(errs[:5]), "SCHEMA_VALIDATION_ERROR",
                              validation_errors=errs, tool=target_name)
    return sp.handler(cleaned, ctx)


def _stray_params(name, action, target, payload, tprops):
    """找出「本动作不收、但同门面其它动作收」的参数，给出可执行的纠正提示。

    返回 None 表示没有这类参数（真正谁都不收的噪声参数交给严格校验报通用错误）。
    """
    exempt = PARAM_EXEMPTIONS.get((name, target), {})
    unknown = [k for k in payload if k not in tprops and k not in exempt]
    if not unknown:
        return None
    sel = FACADE_TARGETS[name]["sel"]
    owners = {}
    for act, tgt in FACADE_TARGETS[name]["map"].items():
        sp = REGISTRY.get(tgt)
        props = (sp.args_schema.get("properties") or {}) if sp is not None else {}
        for k in unknown:
            if k in props:
                owners.setdefault(k, []).append(act)
    if not owners:
        return None
    hints = ["%s 仅 %s=%s 接受" % (k, sel, "、".join(sorted(acts))) for k, acts in sorted(owners.items())]
    return {
        "params": sorted(owners),
        "accepted_by": {k: sorted(v) for k, v in owners.items()},
        "message": "%s=%s 不接受参数 %s（%s）。改用对应动作，或去掉该参数后重试。"
                   % (sel, action, "、".join(sorted(owners)), "；".join(hints)),
    }


_BIZ_TO_PERM_TOOL = {
    "purchase_apply": "draft_purchase_order",
    "purchase_order": "draft_purchase_order",
    "purchase_in": "draft_order",
    "purchase_return": "draft_order",
    "sale_order": "draft_sales_order",
    "sale_out": "draft_sales_order",
    "sale_return": "draft_order",
    "retail_out": "draft_sales_order",
    "retail_back": "draft_sales_order",
    "other_in": "draft_order",
    "other_out": "draft_order",
    "allocation_out": "draft_transfer",
    "assemble": "draft_assemble",
    "disassemble": "draft_assemble",
    "stocktake": "draft_stocktake",
}


def _bill_total_from_action(act):
    items = ((act or {}).get("payload") or {}).get("items") or []
    total = 0.0
    for it in items:
        if isinstance(it, dict):
            try:
                total += float(it.get("amount") or (float(it.get("qty") or 0) * float(it.get("price") or 0)))
            except (TypeError, ValueError):
                pass
    return round(total, 2)


def _attach_replace_slot(res, replace_slot):
    """确保 replace_slot 透传至 extra 及 action_draft（不破坏严格 schema 校验）。"""
    if replace_slot is None:
        return res
    try:
        slot = int(replace_slot)
    except (TypeError, ValueError):
        return res
    if isinstance(res, tuple) and len(res) == 3:
        obs, note, extra = res
        extra_out = dict(extra) if isinstance(extra, dict) else {}
    elif isinstance(res, tuple) and len(res) == 2:
        obs, note = res
        extra_out = {}
    else:
        return res
    extra_out["replace_slot"] = slot
    act = extra_out.get("action_draft")
    if isinstance(act, dict):
        act["replace_slot"] = slot
        if isinstance(act.get("payload"), dict):
            act["payload"]["replace_slot"] = slot
    return obs, note, extra_out


def _draft_bill_struct(bill_payload, ctx):
    """结构化单据起草：过权限门 → actmod.resolve_action('bill.create', ...) → draft_result。"""
    from .. import actions as actmod
    from . import draft_result
    p = dict(bill_payload or {})
    biz = str(p.get("biz") or "").strip()
    if not biz:
        return error_envelope("缺少单据类型 biz", "SCHEMA_VALIDATION_ERROR", tool="draft_order")
    replace_slot = p.get("replace_slot")
    omni_cfg = getattr(ctx, "omni_cfg", None) or cfgmod.omni_config()
    perm_tool_name = _BIZ_TO_PERM_TOOL.get(biz, "draft_order")
    perm_spec = REGISTRY.get(perm_tool_name)
    if perm_spec is not None:
        allowed, reason = permsmod.check_tool_allowed(perm_spec, perm_ctx=getattr(ctx, "perm_ctx", None), omni_cfg=omni_cfg)
        if not allowed:
            return error_envelope(reason or ("无权起草 %s" % biz), "PERMISSION_DENIED", tool=perm_tool_name)
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=omni_cfg)
    # replace_slot 必须在签名前写入 meta（签名后修改会导致 gate 内容哈希不匹配）
    if isinstance(action, dict) and action.get("kind") and replace_slot is not None:
        try:
            slot = int(replace_slot)
        except (TypeError, ValueError):
            slot = None
        if slot is not None and slot >= 0:
            meta = action.get("meta") if isinstance(action.get("meta"), dict) else {}
            meta.setdefault("replace_slot", slot)
            action["meta"] = meta
    return draft_result(action, ctx, action.get("title") or "单据草稿")


def execute_draft_bill_structured(payload, ctx):
    """draft_order 工具的结构化单张入口（供 legacy handler 复用 draft_bill 既有逻辑）。"""
    return _draft_bill_struct(payload, ctx)


def execute_draft_bill_batch(payload, ctx):
    """draft_order 工具的批量入口（1-10 张 bills）。"""
    return _draft_bill_batch((payload or {}).get("bills"), ctx,
                             default_replace_slot=(payload or {}).get("replace_slot"))


def _draft_bill_batch(raw_bills, ctx, default_replace_slot=None):
    """批量起草 1–10 张进销存单据，返回 extra['action_drafts']。"""
    if not isinstance(raw_bills, list) or not raw_bills:
        return error_envelope("bills 必须是非空数组（1–10 张）", "SCHEMA_VALIDATION_ERROR", tool="draft_bill")
    if len(raw_bills) > 10:
        return error_envelope("单次最多批量起草 10 张单据，请分批调用", "SCHEMA_VALIDATION_ERROR", tool="draft_bill")
    action_drafts = []
    summaries = []
    clarifications = []
    for idx, b in enumerate(raw_bills, 1):
        if not isinstance(b, dict):
            summaries.append({
                "index": idx, "biz": "", "party": "", "total": 0.0,
                "warnings": [], "errors": ["单据条目必须是对象"], "summary": "格式错误",
            })
            continue
        b_pay = dict(b)
        if default_replace_slot is not None and b_pay.get("replace_slot") is None and len(raw_bills) == 1:
            b_pay["replace_slot"] = default_replace_slot
        biz = str(b_pay.get("biz") or "").strip()
        party = str(b_pay.get("party") or "").strip()
        res = _draft_bill_struct(b_pay, ctx)
        if isinstance(res, tuple) and len(res) == 3:
            obs, note, extra = res
        elif isinstance(res, tuple) and len(res) == 2:
            obs, note, extra = res[0], res[1], {}
        else:
            obs, note, extra = (res if isinstance(res, dict) else {"error": str(res)}), "", {}
        if isinstance(extra, dict) and extra.get("action_draft"):
            act = extra["action_draft"]
            tok = extra.get("confirm_token") or ""
            action_drafts.append({
                "action_draft": act,
                "confirm_token": tok,
                "gate": {"confirm_token": tok, "risk": act.get("risk", "L1")},
            })
            summaries.append({
                "index": idx,
                "biz": ((act.get("payload") or {}).get("biz") or biz),
                "party": ((act.get("payload") or {}).get("party") or party),
                "total": _bill_total_from_action(act),
                "warnings": list(act.get("warnings") or []),
                "errors": list(act.get("errors") or []),
                "summary": str(act.get("summary") or note or ""),
            })
        elif isinstance(extra, dict) and extra.get("clarification"):
            clar = extra["clarification"]
            clarifications.append(clar)
            q = str(clar.get("question") or note or "需要补充信息")
            summaries.append({
                "index": idx, "biz": biz, "party": party, "total": 0.0,
                "warnings": [], "errors": [q], "summary": q,
            })
        else:
            err = ""
            errs = []
            if isinstance(obs, dict):
                err = str(obs.get("error") or obs.get("message") or "")
                errs = [str(e) for e in (obs.get("errors") or []) if e]
            if err and err not in errs:
                errs.insert(0, err)
            summaries.append({
                "index": idx, "biz": biz, "party": party, "total": 0.0,
                "warnings": [], "errors": errs or ["起草失败"], "summary": err or "起草失败",
            })
    obs_out = {
        "drafted": bool(action_drafts),
        "count": len(action_drafts),
        "bills": summaries,
    }
    if action_drafts:
        note = "已批量起草 %d 张单据草稿（待人工确认）：%s。" % (
            len(action_drafts),
            "；".join(s["summary"] for s in summaries if s.get("summary"))[:300],
        )
    else:
        note = "批量起草未生成有效草稿：" + "；".join(
            (s["errors"][0] if s["errors"] else s["summary"]) for s in summaries
        )[:300]
    extra_out = {"action_drafts": action_drafts}
    if clarifications and not action_drafts:
        extra_out["clarifications"] = clarifications
        extra_out["clarification"] = clarifications[0]
    return obs_out, note, extra_out


def _resolve_recent_bill_number(ctx, rf):
    """用户用「最近一张[已审核/未审核]的销售/采购单」指代时，确定性解析最新单号。"""
    t = str(getattr(rf, "text", "") or "")
    if not t:
        return ""
    try:
        import re as _re
        m = _re.search(r"最近(?:一?张|一?笔)?\s*(已审核|未审核|草稿)?\s*的?\s*(销售|采购|零售)\s*(?:出库|入库)?单", t)
        if not m:
            return ""
        st = (m.group(1) or "").strip()
        sub = m.group(2) or ""
        args = {"sub_type": sub, "limit": 5}
        if st in ("已审核",):
            args["status"] = "1"
        elif st in ("未审核", "草稿"):
            args["status"] = "0"
        from .. import ask as askmod
        data, _note = askmod._query_bills(args, ctx.erp)
        rows = (data or {}).get("bills") or []
        if rows and isinstance(rows[0], dict) and rows[0].get("number"):
            return str(rows[0]["number"])
    except Exception:
        pass
    return ""


def _build_restock_bills(ctx, count):
    """按“库存最低的 N 个商品”构建补货采购草稿集合（供应商分组；确定性、可复算）。"""
    try:
        from .. import ask as askmod
        from .. import procurement as procmod
        data, _note = askmod._low_stock({}, ctx.erp)
        warn = list((data or {}).get("warn_list") or [])
        warn = sorted(enumerate(warn), key=lambda x: (float(x[1].get("stock") or 0), x[0]))
        lowest = [w for _i, w in warn[:max(1, int(count))]]
        pres = procmod.suggest(ctx.erp) or {}
        by_name = {str(r.get("name") or ""): r for r in (pres.get("rows") or [])}
        groups = {}
        for w in lowest:
            nm = str(w.get("name") or "").strip()
            if not nm:
                continue
            row = by_name.get(nm) or {}
            party = str(row.get("supplier") or "").strip()
            if not party:
                continue
            qty = float(row.get("suggest_qty") or 0)
            if qty <= 0:
                qty = max(1.0, float(w.get("threshold") or 0) - float(w.get("stock") or 0))
            groups.setdefault(party, []).append({
                "name": nm,
                "qty": qty,
                "unit": str(row.get("unit") or w.get("unit") or ""),
                "price": float(row.get("last_price") or 0),
            })
        bills = []
        for party, items in groups.items():
            bills.append({
                "biz": "purchase_in",
                "party": party,
                "depot": "总仓",
                "pay_type": "现付",
                "remark": "AI 补货建议（按当前库存/近30天销量确定性计算）",
                "items": items,
            })
        return bills[:10]
    except Exception:
        return []


def _make_handler(name):
    cfg = FACADE_TARGETS[name]
    sel, mapping = cfg["sel"], cfg["map"]

    def handler(args, ctx):
        payload = dict(args or {})
        action = payload.pop(sel, None)
        action_s = "" if action is None or isinstance(action, (bool, dict, list)) else str(action).strip()
        if not action_s or action_s not in mapping:
            return error_envelope(
                "缺少或非法选择器 %s=%r，可选：%s" % (sel, action, "、".join(sorted(mapping))),
                "SCHEMA_VALIDATION_ERROR" if not action_s else "UNKNOWN_ACTION",
                tool=name, selector=sel, allowed=sorted(mapping),
            )
        # RequestFrame 确定性补齐缺失参数（单号/日期/审核方向/仓库阈值），只填缺失键
        try:
            from ..request_frame import current_request_frame
            _rf = getattr(ctx, "request_frame", None) or current_request_frame()
            if _rf is not None:
                payload = _rf.fill_tool_args(name, action_s, payload)
        except Exception:
            pass
        # 只读意图纠偏：用户明确问某个商品库存多少，但模型误选了流水/低库存/建议/货值/预警时，
        # 确定性改走 stock（按商品查库存）；泛化清单问题无具体商品名则保持原动作。
        if name == "erp_inventory" and action_s in ("trace", "low_stock", "restock_suggest", "value", "warning"):
            try:
                from ..request_frame import current_request_frame
                _rf = getattr(ctx, "request_frame", None) or current_request_frame()
                if (_rf is not None and not payload.get("sn_or_batch") and _rf.is_stock_intent()):
                    _mat = str(payload.get("material") or "").strip() or _rf.extract_material_hint()
                    if _mat and not any(w in _mat for w in ("安全库存", "低库存", "预警", "货值", "商品")):
                        action_s = "stock"
                        payload["material"] = _mat
            except Exception:
                pass
        # 自然语言指代“最近一张…单”：模型漏传 number 时由服务端按条件解析最新单号
        if name in ("draft_workflow", "draft_bill_update", "draft_void") and not str(payload.get("number") or "").strip():
            if name == "draft_workflow" and action_s not in ("update", "audit", "close", "void"):
                pass
            else:
                try:
                    from ..request_frame import current_request_frame
                    _rfn = getattr(ctx, "request_frame", None) or current_request_frame()
                    _num = _resolve_recent_bill_number(ctx, _rfn)
                    if _num:
                        payload["number"] = _num
                except Exception:
                    pass
        # 确定性补货批量起草：模型只给空 kind=batch/order 时，由服务端从 ERP 真实库存+
        # 采购建议算法生成最低 N 个缺货商品的采购草稿（不依赖模型抄写观察里的长列表）。
        if name == "draft_bill" and action_s in ("batch", "purchase_order", "order"):
            _rf = None
            try:
                from ..request_frame import current_request_frame
                _rf = getattr(ctx, "request_frame", None) or current_request_frame()
            except Exception:
                _rf = None
            _n = _rf.restock_draft_count() if _rf is not None else None
            if _n and not payload.get("bills") and not payload.get("items"):
                _bills = _build_restock_bills(ctx, _n)
                if _bills:
                    return _draft_bill_batch(_bills, ctx)
        # 一句话并列多张单据：由 RequestFrame 逐段确定性解析并批量起草（防止模型只建其中一张）
        if name == "draft_bill" and action_s in ("order", "batch") and not payload.get("bills"):
            try:
                from ..request_frame import current_request_frame
                _rfm = getattr(ctx, "request_frame", None) or current_request_frame()
                _multi = _rfm.multi_drafts_from_text() if _rfm is not None else []
            except Exception:
                _multi = []
            if _multi:
                return _draft_bill_batch(_multi, ctx)
        # 模型只给了选择器而漏传原话中明确字段时，由 RequestFrame 确定性补齐（只填缺失）
        if name == "draft_bill":
            try:
                from ..request_frame import current_request_frame
                _rf = getattr(ctx, "request_frame", None) or current_request_frame()
                _fill = _rf.draft_from_text(action_s) if _rf is not None else {}
                if _fill:
                    for _fk, _fv in _fill.items():
                        if _fk == "items":
                            if not payload.get("items") and not payload.get("text") and not payload.get("bills"):
                                payload["items"] = _fv
                        elif _fk == "biz":
                            if action_s in ("order", "assemble", "disassemble") and not payload.get("biz") and _fv:
                                payload["biz"] = _fv
                        elif _fk in ("party", "depot", "to_depot", "oper_time", "pay_amount"):
                            if payload.get(_fk) in (None, ""):
                                payload[_fk] = _fv
            except Exception:
                pass
        # 组装/拆卸单必须有组合件+普通子件两类明细；只有单一商品时确定性转澄清，不编造 BOM
        if name == "draft_bill" and action_s in ("assemble", "disassemble"):
            _its = payload.get("items") if isinstance(payload.get("items"), list) else []
            _rf_text = ""
            try:
                from ..request_frame import current_request_frame
                _rfx = getattr(ctx, "request_frame", None) or current_request_frame()
                _rf_text = str(getattr(_rfx, "text", "") or "")
            except Exception:
                _rf_text = ""
            import re as _re
            if len(_its) < 2 and _rf_text and _re.search(r"组装|拆卸", _rf_text):
                clar = {
                    "question": "组装/拆卸单需要至少 1 行组合件和 1 行普通子件（含商品与数量），请确认组合件和子件明细。",
                    "field": "items", "options": [], "allow_custom": True,
                    "multi_select": False, "source": "draft_bill.assemble",
                }
                return ({"status": "needs_clarification", "clarification": clar},
                        clar["question"], {"clarification": clar})
        target = mapping[action_s]
        tsp = REGISTRY.get(target)
        if tsp is None:
            return error_envelope("未找到底层工具：%s" % target, "UNKNOWN_ACTION", tool=target)
        tprops = tsp.args_schema.get("properties") or {}
        # 通用动作默认参数：stock 空参时确定性走按仓/阈值 TopN（不是按问句特判）
        if name == "erp_inventory" and action_s == "stock":
            has_any = any([
                str(payload.get("material") or "").strip(),
                payload.get("material_id") not in (None, ""),
                str(payload.get("depot") or "").strip(),
                payload.get("min_stock") not in (None, ""),
                payload.get("top") not in (None, ""),
            ])
            if not has_any:
                payload["top"] = 50
        # 导出兼容归一化（canonical 输入幂等）
        if name == "erp_system" and action_s == "export":
            from .. import export as exportmod
            norm_h, norm_r = exportmod.normalize_export_table(payload)
            for alias_k in ("data", "records", "items"):
                payload.pop(alias_k, None)
            payload["headers"] = [str(h) for h in norm_h]
            payload["rows"] = [["" if v is None else str(v) for v in row] for row in norm_r]
        if name == "erp_finance" and action_s == "statement":
            if not str(payload.get("party") or "").strip():
                clar = {
                    "question": "请问你要查询哪个客户或供应商的对账单？",
                    "field": "party", "options": [], "allow_custom": True,
                    "multi_select": False, "source": "erp_finance.statement",
                }
                return ({"status": "needs_clarification", "clarification": clar},
                        clar["question"], {"clarification": clar})
        # 只拒绝目标 schema 不接受、但同门面其它动作接受的参数；无主未知参数交给 strict 校验统一拒绝
        stray = _stray_params(name, action_s, target, payload, tprops)
        if stray:
            return error_envelope(stray["message"], "SCHEMA_VALIDATION_ERROR",
                                  tool=target, unsupported_params=stray["params"],
                                  accepted_by=stray["accepted_by"])
        res = _dispatch_underlying(target, payload, ctx)
        return res

    return handler


def _h_memory(args, ctx):
    return memmod.memory_manage(
        action=args.get("action"),
        target=args.get("target") or "business",
        content=args.get("content") or "",
        old_text=args.get("old_text") or "",
        perm_ctx=getattr(ctx, "perm_ctx", None),
        operator=getattr(ctx, "operator", "") or cfgmod.current_username() or "",
    )


def _h_session_search(args, ctx):
    pctx = getattr(ctx, "perm_ctx", None)
    login = (getattr(pctx, "login", "") or "") or cfgmod.current_request_user() or "local"
    return ssmod.search_sessions(query=args.get("query") or "", login=login,
                                 limit=args.get("limit") or 5)


def _normalize_clar(raw):
    a = raw if isinstance(raw, dict) else {}
    question = str(a.get("question") or "").strip() or "请补充关键信息？"
    field = str(a.get("field") or "").strip()
    raw_opts = a.get("options") if isinstance(a.get("options"), list) else []
    options = []
    for o in raw_opts:
        if isinstance(o, dict):
            label = str(o.get("label") or o.get("value") or "").strip()
            value = str(o.get("value") if o.get("value") not in (None, "") else label).strip()
            if not label and not value:
                continue
            item = {"label": label or value, "value": value or label}
            hint = str(o.get("hint") or "").strip()
            if hint:
                item["hint"] = hint
            options.append(item)
        elif isinstance(o, str) and o.strip():
            s = o.strip()
            options.append({"label": s, "value": s})
    allow_custom = True if a.get("allow_custom") is None else bool(a.get("allow_custom"))
    multi_select = bool(a.get("multi_select"))
    return {
        "question": question,
        "field": field,
        "options": options,
        "allow_custom": allow_custom,
        "multi_select": multi_select,
        "source": "ask_user",
    }


def _h_ask_user(args, ctx):
    a = args or {}
    raw_qs = a.get("questions")
    if isinstance(raw_qs, list) and raw_qs:
        qs = [_normalize_clar(q) for q in raw_qs if isinstance(q, dict)]
        if not qs:
            qs = [_normalize_clar(a)]
    else:
        qs = [_normalize_clar(a)]
    obs = {
        "recorded": True,
        "count": len(qs),
        "hint": "交互选择卡片已附在回复下方。请立刻用简洁中文给出最终回答：先完整汇报你已查到的所有数据与结论，再用一句话引导用户点击下方选项继续，不要再调用工具。",
    }
    note = "；".join(q["question"] for q in qs)
    labels = []
    for q in qs:
        for op in (q.get("options") or []):
            if isinstance(op, dict) and op.get("label"):
                labels.append(str(op["label"]))
            elif isinstance(op, str):
                labels.append(op)
    if labels:
        note += "（可选：" + " / ".join(labels[:5]) + "）"
    return obs, note, {"clarifications": qs, "clarification": qs[0]}


def _build_native_specs():
    return [
        ToolSpec(
            name="ask_user",
            domain="core",
            domains=["core"],
            desc="信息缺失或歧义时发起单条/多条结构化追问卡（可附选项）。",
            args_schema={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "中文追问"},
                    "field": {"type": "string", "description": "缺失字段"},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "value": {"type": "string"},
                                "hint": {"type": "string"},
                            },
                            "required": ["label", "value"],
                        },
                    },
                    "allow_custom": {"type": "boolean"},
                    "multi_select": {"type": "boolean"},
                    "questions": {
                        "type": "array",
                        "description": "多问数组",
                        "items": {"type": "object"},
                    },
                },
            },
            handler=_h_ask_user,
            read_only=True,
            mutates=False,
            risk="L0",
            core=True,
            terminal_on_draft=False,
        ),
        ToolSpec(
            name="memory",
            domain="core",
            domains=["core"],
            desc="维护长期规则记忆：user个人偏好，business企业规则（仅管理员可写）。",
            args_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                    "target": {"type": "string", "enum": ["user", "business"]},
                    "content": {"type": "string", "description": "完整条目"},
                    "old_text": {"type": "string", "description": "定位子串"},
                },
                "required": ["action", "target"],
            },
            handler=_h_memory,
            read_only=False,
            mutates=True,
            risk="L1",
            core=True,
            terminal_on_draft=False,
        ),
        ToolSpec(
            name="cancel_draft",
            domain="core",
            domains=["core"],
            desc="取消待确认草稿槽位（按槽位号或全部取消）。",
            args_schema={
                "type": "object",
                "properties": {
                    "slot_index": {"type": "integer", "description": "要取消的槽位号，空则取消全部"},
                    "all": {"type": "boolean", "description": "是否取消全部待确认草稿"},
                },
            },
            handler=lambda args, ctx: _dispatch_underlying("cancel_draft", args, ctx),
            read_only=True,
            mutates=False,
            risk="L0",
            core=True,
            terminal_on_draft=False,
        ),
        ToolSpec(
            name="session_search",
            domain="core",
            domains=["core"],
            desc="按关键词检索本人历史对话。",
            args_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
            handler=_h_session_search,
            read_only=True,
            risk="L0",
            core=True,
        ),
    ]


def _build_specs():
    ensure_loaded()
    specs = []
    for name in FACADE_TARGETS:
        targets = [t for t in _targets_of(name) if t is not None]
        if not targets:
            continue
        schema, _conflicts = _build_schema(name)
        max_risk = max((t.risk for t in targets), key=lambda r: _RISK_ORDER.get(r, 9))
        domains = []
        for t in targets:
            for d in (t.domains or [t.domain]):
                if d not in domains:
                    domains.append(d)
        specs.append(ToolSpec(
            name=name,
            domain=targets[0].domain,
            domains=domains,
            desc=_build_desc(name),
            args_schema=schema,
            compact_schema=_build_compact_schema(schema, tool_name=name),
            handler=_make_handler(name),
            read_only=all(t.read_only for t in targets),
            mutates=any(t.mutates for t in targets),
            risk=max_risk,
            core=True,
            terminal_on_draft=any(t.terminal_on_draft for t in targets),
        ))
    specs.extend(_build_native_specs())
    return sorted(specs, key=lambda s: s.name)


V8_FACADE_SPECS = _build_specs()


def get_v8_facade_specs(perm_ctx=None, omni_cfg=None):
    """返回权限过滤后、按工具名严格排序的 v8 门面工具列表。

    挂载期用**调用方传入的** omni_cfg 做门禁（与派发期同一份配置），
    不再只对 erp_sql 做特判——否则 write_levels / domains 等配置门会被绕过。
    """
    cfg = omni_cfg if isinstance(omni_cfg, dict) else cfgmod.omni_config()
    out = []
    for sp in V8_FACADE_SPECS:
        ok, _reason = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
        if not ok:
            continue
        entry = FACADE_TARGETS.get(sp.name)
        if entry:
            # 门面的底层目标必须至少有一个对该用户可用才挂载：
            # 行级受限用户两个 SQL 目标都被拒 → erp_sql 整体不挂载（不靠名字特判）。
            targets = [REGISTRY.get(t) for t in entry["map"].values()]
            usable = [t for t in targets if t is not None
                      and permsmod.check_tool_allowed(t, perm_ctx=perm_ctx, omni_cfg=cfg)[0]]
            if not usable:
                continue
        out.append(sp)
    return out



#: 18 门面的视觉域与中文标签（单一事实来源，供 /api/v2/tools 与舞台/设置派生）
FACADE_VISUAL = {
    "erp_inventory": ("inventory", "库存与仓储"), "erp_bills": ("bills", "单据与查询"),
    "erp_finance": ("finance", "财务与往来"), "erp_master": ("master", "主数据"),
    "erp_report": ("report", "经营报表"), "erp_sql": ("report", "深度查询"),
    "erp_system": ("system", "系统与导出"), "draft_bill": ("draft", "单据起草"),
    "draft_finance": ("finance", "财务起草"), "draft_finance_update": ("finance", "财务改单"),
    "draft_master": ("master", "主数据新建"), "draft_master_update": ("master", "主数据维护"),
    "draft_workflow": ("workflow", "单据流转"), "draft_void": ("workflow", "单据作废"),
    "memory": ("memory", "长期记忆"), "session_search": ("memory", "历史会话"),
    "ask_user": ("clarify", "澄清确认"), "cancel_draft": ("draft", "取消草稿"),
}


def facade_directory(perm_ctx=None, omni_cfg=None):
    """返回模型可见门面目录（含视觉域/动作/按动作必填），供 /api/v2/tools 与前端同源派生。"""
    specs = get_v8_facade_specs(perm_ctx=perm_ctx, omni_cfg=omni_cfg)
    items = []
    vdomains = {}
    for sp in specs:
        vid, vlabel = FACADE_VISUAL.get(sp.name, ("core", "核心"))
        entry = FACADE_TARGETS.get(sp.name) or {}
        sel = entry.get("sel") or ""
        acts = sorted((entry.get("map") or {}).keys())
        xreq = (sp.args_schema or {}).get("x-action-required") or {}
        items.append({
            "name": sp.name, "domain": sp.domain, "visual_domain": vid, "label": vlabel,
            "desc": sp.desc, "risk": sp.risk, "read_only": bool(sp.read_only),
            "mutates": bool(sp.mutates), "allowed": True, "reason": "",
            "selector": sel, "actions": acts, "required_by_action": xreq,
        })
        vdomains.setdefault(vid, {"id": vid, "label": vlabel, "tool_count": 0})
        vdomains[vid]["tool_count"] += 1
    return {
        "version": "v9",
        "facade_count": len(items),
        "registry_count": len(REGISTRY.all_specs()) if REGISTRY is not None else 0,
        "visual_domains": sorted(vdomains.values(), key=lambda x: x["id"]),
        "facade_tools": sorted(items, key=lambda x: x["name"]),
    }

def estimate_schema_tokens(specs=None):
    """工具定义 payload 的 token 数。

    优先用真实 BPE 分词器（tiktoken，o200k_base）；装不上时退回启发式
    （中文 1.4 字/tok、ASCII 3.8 字符/tok、+10% 余量），并在返回值里标明。
    """
    items = specs if specs is not None else V8_FACADE_SPECS
    payload = [
        {
            "type": "function",
            "function": {
                "name": sp.name,
                "description": sp.desc,
                "parameters": sp.compact_args_schema(),
            },
        }
        for sp in items
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        import tiktoken  # type: ignore
        return len(tiktoken.get_encoding("o200k_base").encode(raw)), len(raw)
    except Exception:  # noqa: BLE001
        pass
    cjk = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
    other = len(raw) - cjk
    est = int((cjk / 1.4 + other / 3.8) * 1.1)
    return est, len(raw)
