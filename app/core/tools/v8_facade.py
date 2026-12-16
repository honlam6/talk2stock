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
V8_FACADE_TOKEN_CEILING = 3400

_RISK_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

# ---------------------------------------------------------------------------
# 单一事实来源：门面 → (选择器属性名, {选择器取值: 底层工具}, 业务描述)
# 风险等级混合的门面必须拆开，保证声明与实际一致。
# ---------------------------------------------------------------------------
FACADE_TARGETS = {
    "draft_bill": {
        "sel": "kind",
        "base": "起草进销存单据（只出待人工确认草稿，绝不写库）",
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
        "base": "起草财务单（只出待人工确认草稿）",
        "map": {"create": "draft_finance"},
    },
    "draft_finance_update": {
        "sel": "action",
        "base": "起草修改未审核财务单（只出待人工确认草稿）",
        "map": {"update": "draft_finance_update"},
    },
    "draft_master": {
        "sel": "action",
        "base": "起草新建主数据（客户/供应商/商品/仓库/账户/会员，只出草稿）",
        "map": {"create": "draft_master_create"},
    },
    "draft_master_update": {
        "sel": "action",
        "base": "起草修改/启停主数据（只出待人工确认草稿）",
        "map": {"update": "draft_master_update", "toggle": "draft_master_toggle"},
    },
    "draft_workflow": {
        "sel": "action",
        "base": "起草单据流转（改单/审核/反审核/结案，只出待人工确认草稿）",
        "map": {
            "update": "draft_bill_update",
            "audit": "draft_bill_audit",
            "close": "draft_order_close",
        },
    },
    "draft_void": {
        "sel": "action",
        "base": "起草作废未审核单据（L3 高危，仅管理员，只出草稿）",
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
            "export": "export_report",
        },
    },
    "erp_sql": {
        "sel": "action",
        "base": "复杂查询兜底（只读 SELECT）",
        "map": {"query": "sql_query", "schema": "db_schema"},
    },
    "erp_system": {
        "sel": "action",
        "base": "系统信息",
        "map": {
            "permissions": "my_permissions",
            "docs": "search_docs",
            "logs": "system_logs",
            "messages": "system_messages",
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
        req = [r for r in (tsp.args_schema.get("required") or []) if r != sel]
        # 无必填参数的动作不进「必填」清单——「action=无」对模型是零信息字节
        if req:
            parts.append("%s=%s" % (action, "/".join(req)))
    if not parts:
        return str(cfg["base"])
    return "%s。必填：%s。" % (cfg["base"], "；".join(parts))


#: 只有这些参数保留极短说明（语义不自明或格式有讲究），其余只给 type/enum，省 ~700 tok
_DESC_KEEP = {
    "ftype", "to_status", "report_key", "date", "begin_date", "end_date", "limit",
    "days", "top", "query", "keyword", "entity", "sub_type", "order_type", "status",
    "format", "material", "party", "depot", "number", "numbers", "reason", "changes",
    "enabled", "fields", "items", "text", "sql", "table", "amount", "account",
}

#: 按 (门面工具, 参数名) 给出「完整且更短」的模型可见说明，替代旧的 16 字符盲截——
#: 盲截会把「material|supplier|…」「delete_flag='0'」这类关键信息截成半句话，
#: 模型甚至可能照着截断值传参（如 entity="supplie"）。
#: 未命中的参数仍按参数名级 _DESC_SHORT 兜底，再退回 max_desc 截断。
_DESC_SHORT = {
    "entity": "material|supplier|customer|member|depot|account|person|in_out_item|unit",
    "fields": "字段字典；entity=supplier 需含 supplier（名称）与 type（客户/供应商/会员）",
    "enabled": "true=启用，false=停用",
    "changes": "要修改的表头字段",
    "reason": "修改/变更/作废原因，必填",
    "numbers": "批量单据编号，可空",
    "date": "YYYY-MM-DD，可空",
    "status": "0=草稿；1=已审核；空=全部",
    "sub_type": "销售/采购/销售订单/采购订单/销售退货/采购退货，可空",
    "order_type": "采购订单 或 销售订单",
    "ftype": "收款|付款|收入|支出|转账|收预付款",
    "begin_date": "开始日期 YYYY-MM-DD",
    "end_date": "结束日期 YYYY-MM-DD",
    "material": "商品名，可带型号",
    "limit": "返回条数上限",
    "sql": "单条 SELECT；软删除表加 delete_flag='0'",
    "table": "表名，如 jsh_supplier",
}

#: 工具相关的参数说明（同名参数在不同门面工具里语义不同，必须按工具区分）
_DESC_SHORT_BY_TOOL = {
    ("draft_bill", "text"): "业务原话，代词按会话补全",
    ("draft_bill", "party"): "供应商名称；采购订单必填",
    ("draft_bill", "account"): "收款账户名称（零售/销售可选）",
    ("draft_finance", "party"): "客户/供应商/会员名称（转账可空）",
    ("draft_finance", "number"): "财务单编号，如 SK001",
    ("draft_finance_update", "number"): "财务单编号，如 SK001",
    ("draft_void", "number"): "单据编号；可唯一定位并生成乐观锁快照",
    ("draft_workflow", "number"): "原单据编号，无需先查 ID",
    ("erp_bills", "number"): "单据编号，如 XSCK001",
}


def _build_compact_schema(schema, max_desc=16, tool_name=""):
    """模型可见的精简 schema：保留 type/enum/items；仅对语义不自明的参数保留极短说明。"""
    props = {}
    for k, p in (schema.get("properties") or {}).items():
        if not isinstance(p, dict):
            props[k] = p
            continue
        nv = {kk: vv for kk, vv in p.items() if kk in ("type", "enum", "items")}
        desc = str(p.get("description") or "").strip()
        if desc and not nv.get("enum") and k in _DESC_KEEP:
            short = _DESC_SHORT_BY_TOOL.get((tool_name, k)) or _DESC_SHORT.get(k)
            nv["description"] = short or desc[:max_desc]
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


def _make_handler(name):
    cfg = FACADE_TARGETS[name]
    sel, mapping = cfg["sel"], cfg["map"]

    def handler(args, ctx):
        payload = dict(args or {})
        action = payload.pop(sel, None)
        if action is None or str(action) not in mapping:
            return error_envelope(
                "不支持的%s：%s，可选：%s" % (sel, action, "、".join(sorted(mapping))),
                "UNKNOWN_ACTION")
        target = mapping[str(action)]
        tsp = REGISTRY.get(target)
        if tsp is not None:
            tprops = tsp.args_schema.get("properties") or {}
            if "text" in tprops and payload.get("text") is None:
                # 目标需要自然语言 text：模型给了结构化字段就合成，绝不静默丢弃
                synth = _synthesize_text(payload)
                if synth:
                    payload["text"] = synth
            stray = _stray_params(name, str(action), target, payload, tprops)
            if stray:
                # 错误码沿用 SCHEMA_VALIDATION_ERROR（语义没变：参数对该动作非法），
                # 但把「哪个动作才收」写进消息，模型能一次改对而不是反复试。
                return error_envelope(stray["message"], "SCHEMA_VALIDATION_ERROR",
                                      tool=target, unsupported_params=stray["params"],
                                      accepted_by=stray["accepted_by"])
        return _dispatch_underlying(target, payload, ctx)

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


def _build_native_specs():
    return [
        ToolSpec(
            name="memory",
            domain="core",
            domains=["core"],
            desc="维护持久记忆（已全量注入上下文）：add 新增、replace 更新、remove 删除。"
                 "user=个人偏好（仅本人可见）；business=企业规则（仅管理员可写，全程留痕）。"
                 "只记长期规则/偏好，不记单次流水或事实数据。",
            args_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                    "target": {"type": "string", "enum": ["user", "business"]},
                    "content": {"type": "string", "description": "新增/替换后的完整条目"},
                    "old_text": {"type": "string", "description": "replace/remove 时定位条目的唯一子串"},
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
            name="session_search",
            domain="core",
            domains=["core"],
            desc="按关键词检索本人历史对话（仅在用户提到「上次/之前/之前聊过」时使用）。",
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
