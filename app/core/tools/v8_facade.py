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
#: 实测（o200k_base 真实分词器）：16 个派生门面 = 2916 tok；
#: 启发式估算（无 tiktoken 时）= 3259 tok，故上限取 3400（两者都留余量）。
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


def _build_schema(name):
    """由底层工具 schema 派生门面 schema：参数取并集，类型/枚举以底层为准。"""
    cfg = FACADE_TARGETS[name]
    sel = cfg["sel"]
    props, conflicts = {}, []
    for target_name, tsp in zip(cfg["map"].values(), _targets_of(name)):
        if tsp is None:
            continue
        exempt = PARAM_EXEMPTIONS.get((name, target_name), {})
        for k, p in (tsp.args_schema.get("properties") or {}).items():
            if k == sel or k in exempt or not isinstance(p, dict):
                continue
            if k in props:
                old, new = props[k], p
                if old.get("type") != new.get("type"):
                    conflicts.append("%s: %s vs %s" % (k, old.get("type"), new.get("type")))
                # 枚举取并集
                if old.get("enum") or new.get("enum"):
                    merged = list(dict.fromkeys(list(old.get("enum") or []) + list(new.get("enum") or [])))
                    props[k] = dict(old, enum=merged)
                continue
            props[k] = dict(p)
    props[sel] = {"type": "string", "enum": sorted(cfg["map"].keys())}
    if name in ("draft_bill", "draft_finance", "draft_master", "draft_workflow"):
        props["replace_slot"] = {"type": "integer", "description": "原地替换槽位号"}
    if name in ("draft_bill", "draft_finance"):
        props["oper_time"] = {"type": "string", "description": "业务日期YYYY-MM-DD"}
    if name == "draft_bill":
        # v9 统一进销存草稿门面：支持单单 biz+items（无需 kind）和批量 bills[]（1-10张）
        props["pay_amount"] = {"type": "number", "description": "实付/实收金额"}
        if isinstance(props.get("items"), dict) and isinstance(props["items"].get("items"), dict):
            it_props = dict(props["items"]["items"].get("properties") or {})
            it_props["tax_rate"] = {"type": "number", "description": "税率%如13"}
            props["items"] = dict(props["items"], items=dict(props["items"]["items"], properties=it_props))
        if "biz" in props:
            props["biz"] = {
                "type": "string",
                "enum": [
                    "purchase_apply", "purchase_order", "purchase_in", "purchase_return",
                    "sale_order", "sale_out", "sale_return", "retail_out", "retail_back",
                    "other_in", "other_out", "allocation_out", "assemble", "disassemble", "stocktake",
                ],
            }
        props["bills"] = {
            "type": "array",
            "description": "批量1-10张[{biz,party,depot,to_depot,oper_time,pay_amount,items,remark,pay_type,account}]",
            "items": {"type": "object"},
        }
        return {"type": "object", "properties": props}, conflicts
    return {"type": "object", "properties": props, "required": [sel]}, conflicts


def _build_desc(name):
    """业务描述 + 每个 action 的必填参数（模型据此一次写对，不再靠猜）。

    动作名本身已由 schema 枚举给出，描述里只补「各动作必填什么」，避免重复烧 token。
    跨动作乱传参数不在这里展开（冷启动工具预算已贴着上限），由派发期的
    _stray_params 给出可执行纠正——只在模型真的犯错时才付这一轮的钱。
    """
    cfg = FACADE_TARGETS[name]
    sel = cfg["sel"]
    parts = []
    for action, target_name in cfg["map"].items():
        tsp = REGISTRY.get(target_name)
        if tsp is None:
            continue
        if name == "erp_inventory" and action == "stock":
            parts.append("stock=material(或depot/min_stock/top)")
            continue
        if name == "erp_report" and action == "month":
            parts.append("month可选month=YYYY-MM")
            continue
        req = [r for r in (tsp.args_schema.get("required") or []) if r != sel]
        # 无必填参数的动作不进「必填」清单——「action=无」对模型是零信息字节
        if req:
            parts.append("%s=%s" % (action, "/".join(req)))
    if not parts:
        return str(cfg["base"])
    return "%s。必填：%s。" % (cfg["base"], "；".join(parts))


#: 只有这些参数保留极短说明（语义不自明或格式有讲究），其余只给 type/enum，省 token
_DESC_KEEP = {
    "ftype", "to_status", "report_key", "date", "month", "begin_date", "end_date", "limit",
    "days", "top", "query", "keyword", "entity", "sub_type", "order_type", "order_number",
    "status", "format", "material", "material_id", "sn_or_batch", "party", "depot", "to_depot",
    "number", "numbers", "reason", "changes", "enabled", "fields", "items", "text", "sql",
    "table", "amount", "account", "account_id", "to_account", "to_account_id", "in_out_item",
    "source_number", "biz", "bills", "replace_slot", "oper_time", "pay_amount", "min_stock",
    "headers", "rows", "filename",
}

#: 按 (门面工具, 参数名) 给出「完整且更短」的模型可见说明，替代盲截。
_DESC_SHORT = {
    "entity": "material|supplier|customer|member|depot|account|person|in_out_item|unit",
    "fields": "字段字典；往来含supplier/type",
    "enabled": "true启用/false停用",
    "changes": "表头变更字段",
    "reason": "必填原因",
    "numbers": "批量单号",
    "date": "YYYY-MM-DD",
    "month": "YYYY-MM",
    "begin_date": "起YYYY-MM-DD",
    "end_date": "止YYYY-MM-DD",
    "status": "0草稿;1已审;空全部",
    "sub_type": "销售/采购/订单/退货等",
    "order_type": "采购订单/销售订单",
    "order_number": "上游订单号",
    "ftype": "收款|付款|收入|支出|转账|收预付款",
    "material": "商品名",
    "material_id": "商品ID",
    "sn_or_batch": "序列号/批次",
    "party": "往来单位",
    "depot": "仓库",
    "to_depot": "调入仓",
    "items": "明细",
    "source_number": "核销源单号",
    "in_out_item": "收支项目名",
    "account_id": "结算账户ID",
    "to_account": "转入账户名",
    "to_account_id": "转入账户ID",
    "limit": "上限",
    "sql": "SELECT;加delete_flag='0'",
    "table": "表名如jsh_supplier",
    "replace_slot": "原地替换槽位号",
    "oper_time": "业务日期YYYY-MM-DD",
    "pay_amount": "实付/实收金额",
    "min_stock": "库存阈值如500",
    "headers": "表头列名数组",
    "rows": "非空二维数据行数组",
    "filename": "文件名如对账表.xlsx",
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


def _build_compact_schema(schema, max_desc=48, tool_name=""):
    """模型可见的精简 schema：保留 type/enum/items；仅对语义不自明的参数保留完整短说明，不盲截。"""
    props = {}
    for k, p in (schema.get("properties") or {}).items():
        if not isinstance(p, dict):
            props[k] = p
            continue
        nv = {kk: vv for kk, vv in p.items() if kk in ("type", "enum", "items")}
        if k == "items" and isinstance(nv.get("items"), dict) and isinstance(nv["items"].get("properties"), dict):
            cprops = {}
            for ik, iv in nv["items"]["properties"].items():
                if isinstance(iv, dict):
                    cprops[ik] = {kk: vv for kk, vv in iv.items() if kk in ("type", "enum")}
                else:
                    cprops[ik] = iv
            citems = {"type": "object", "properties": cprops}
            if nv["items"].get("required"):
                citems["required"] = list(nv["items"]["required"])
            nv["items"] = citems
        desc = str(p.get("description") or "").strip()
        short = _DESC_SHORT_BY_TOOL.get((tool_name, k)) or _DESC_SHORT.get(k)
        if short and k in _DESC_KEEP and not nv.get("enum"):
            nv["description"] = short
        elif desc and k in _DESC_KEEP and not nv.get("enum"):
            # 不再使用 16 字符盲截；保留完整短说明
            nv["description"] = desc[:max_desc]
        props[k] = nv
    out = {"type": "object", "properties": props}
    if schema.get("required"):
        out["required"] = list(schema["required"])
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
        return error_envelope("缺少单据类型 biz", "SCHEMA_VALIDATION_ERROR", tool="draft_bill")
    replace_slot = p.get("replace_slot")
    omni_cfg = getattr(ctx, "omni_cfg", None) or cfgmod.omni_config()
    perm_tool_name = _BIZ_TO_PERM_TOOL.get(biz, "draft_order")
    perm_spec = REGISTRY.get(perm_tool_name)
    if perm_spec is not None:
        allowed, reason = permsmod.check_tool_allowed(perm_spec, perm_ctx=ctx.perm_ctx, omni_cfg=omni_cfg)
        if not allowed:
            return error_envelope(reason or ("无权起草 %s" % biz), "PERMISSION_DENIED", tool=perm_tool_name)
    action = actmod.resolve_action("bill.create", p, ctx.erp, omni_cfg=omni_cfg)
    return _attach_replace_slot(draft_result(action, ctx, action.get("title") or "单据草稿"), replace_slot)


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


def _make_handler(name):
    cfg = FACADE_TARGETS[name]
    sel, mapping = cfg["sel"], cfg["map"]

    def handler(args, ctx):
        payload = dict(args or {})
        if name == "draft_bill":
            raw_bills = payload.pop("bills", None)
            if raw_bills is not None:
                return _draft_bill_batch(raw_bills, ctx, default_replace_slot=payload.get("replace_slot"))
            kind = payload.pop(sel, None)
            # v9 统一结构化直达：有 biz + items 时无需 kind 直接走 bill.create；
            # kind="order" 仅在无 items 且给了 text 时回落 legacy draft_order。
            has_items = isinstance(payload.get("items"), list) and len(payload.get("items")) > 0
            if payload.get("biz") and has_items and (kind is None or str(kind) in ("", "order", "purchase_order", "sales_order", "transfer", "assemble", "stocktake")):
                return _draft_bill_struct(payload, ctx)
            if kind is None:
                if payload.get("order_number"):
                    kind = "order_to_bill"
                elif str(payload.get("text") or "").strip() and not has_items:
                    kind = "order"
                elif has_items:
                    return error_envelope("起草单据需指定 biz（或传 bills 数组），可选：purchase_in/sale_out/purchase_order/sale_order/retail_out/allocation_out 等", "SCHEMA_VALIDATION_ERROR", tool="draft_bill")
                else:
                    return error_envelope("请提供 bills 数组、biz+items 或原话 text", "SCHEMA_VALIDATION_ERROR", tool="draft_bill")
            action = kind
        else:
            action = payload.pop(sel, None)
        if action is None or str(action) not in mapping:
            return error_envelope(
                "不支持的%s：%s，可选：%s" % (sel, action, "、".join(sorted(mapping))),
                "UNKNOWN_ACTION")
        action_s = str(action)
        # 派发前必填参数校验（减少无效调用与模糊报错）
        if name == "erp_bills" and action_s == "detail":
            if not str(payload.get("number") or "").strip():
                return error_envelope(
                    "action=detail 缺少必填参数 number（单据编号）；未知单号请先调 action='query' 或 action='recent'",
                    "SCHEMA_VALIDATION_ERROR", tool="bill_detail",
                )
        if name == "erp_report" and action_s == "official":
            if not str(payload.get("report_key") or "").strip():
                ro_spec = REGISTRY.get("report_official")
                valid_keys = (((ro_spec.args_schema.get("properties") or {}).get("report_key") or {}).get("enum") or []) if ro_spec else []
                return error_envelope(
                    "action=official 缺少必填参数 report_key，可选：" + "、".join(valid_keys),
                    "SCHEMA_VALIDATION_ERROR", tool="report_official",
                )
        if name == "erp_inventory" and action_s == "stock":
            has_any = any([
                str(payload.get("material") or "").strip(),
                payload.get("material_id") not in (None, ""),
                str(payload.get("depot") or "").strip(),
                payload.get("min_stock") not in (None, ""),
                payload.get("top") not in (None, ""),
            ])
            if not has_any:
                return error_envelope(
                    "action=stock 需传 material（商品名）或 depot（按仓查库存Top）或 min_stock（按库存阈值筛选）",
                    "SCHEMA_VALIDATION_ERROR", tool="stock_query",
                )
        # 容错派发：减少模型因门面并集参数误传而陷入 SCHEMA_VALIDATION_ERROR 死循环
        if name == "draft_bill" and action_s in ("sales_order", "purchase_order"):
            has_struct = bool(payload.get("party") or payload.get("items"))
            has_text = bool(str(payload.get("text") or "").strip())
            if has_text and has_struct:
                payload.pop("text", None)
            elif has_text and not has_struct and not payload.get("biz"):
                action_s = "order"
                payload.pop("biz", None)
        if name == "erp_finance" and action_s == "statement":
            if not str(payload.get("party") or "").strip():
                clar = {
                    "question": "请问你要查询哪个客户或供应商的对账单？",
                    "field": "party",
                    "options": [],
                    "allow_custom": True,
                    "multi_select": False,
                    "source": "erp_finance.statement",
                }
                return (
                    {"status": "needs_clarification", "clarification": clar},
                    clar["question"],
                    {"clarification": clar},
                )
        if name == "erp_system" and action_s == "export":
            from .. import export as exportmod
            norm_h, norm_r = exportmod.normalize_export_table(payload)
            for alias_k in ("data", "records", "items"):
                payload.pop(alias_k, None)
            payload["headers"] = [str(h) for h in norm_h]
            payload["rows"] = [
                ["" if v is None else str(v) for v in row]
                for row in norm_r
            ]
        target = mapping[action_s]
        tsp = REGISTRY.get(target)
        replace_slot_to_attach = None
        if tsp is not None:
            tprops = tsp.args_schema.get("properties") or {}
            if name in ("draft_bill", "draft_finance", "draft_master", "draft_workflow"):
                if "replace_slot" in payload:
                    if "replace_slot" in tprops:
                        replace_slot_to_attach = payload.get("replace_slot")
                    else:
                        replace_slot_to_attach = payload.pop("replace_slot")
            if name == "draft_bill":
                for extra_k in ("oper_time", "pay_amount"):
                    if extra_k in payload and extra_k not in tprops:
                        payload.pop(extra_k, None)
            if "text" in tprops:
                # 目标需要自然语言 text：模型给了结构化字段就合成并消费掉，绝不静默丢弃也不误报 stray
                synth = _synthesize_text(payload)
                if synth:
                    cur_text = str(payload.get("text") or "").strip()
                    payload["text"] = (cur_text + "，" + synth) if cur_text else synth
                    for sk in ("biz", "party", "depot", "to_depot", "account", "items", "remark"):
                        if sk not in tprops:
                            payload.pop(sk, None)
            stray = _stray_params(name, action_s, target, payload, tprops)
            if stray:
                # 错误码沿用 SCHEMA_VALIDATION_ERROR（语义没变：参数对该动作非法），
                # 但把「哪个动作才收」写进消息，模型能一次改对而不是反复试。
                return error_envelope(stray["message"], "SCHEMA_VALIDATION_ERROR",
                                      tool=target, unsupported_params=stray["params"],
                                      accepted_by=stray["accepted_by"])
        res = _dispatch_underlying(target, payload, ctx)
        return _attach_replace_slot(res, replace_slot_to_attach)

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
