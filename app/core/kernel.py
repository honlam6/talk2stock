#!/usr/bin/env python3
"""v9 确定性领域内核（纯标准库、无 core.* 循环依赖、无 I/O）。

单一事实来源：
- 单据业务类型/名称/权限工具映射（15 类）；
- 审核过账口径与状态标签；
- 主数据实体注册表（含部门只读组织表；未知实体 fail-closed，绝不 fallback 成「商品」）；
- 日期解析与安全算式求值（供 RequestFrame / grounding / 工具共用）。
"""
import ast
import datetime as _dt
import re

# ---------------------------------------------------------------------------
# 单据业务类型（15 biz）
# ---------------------------------------------------------------------------
BILL_LABELS = {
    "purchase_apply": "请购单", "purchase_order": "采购订单", "purchase_in": "采购入库",
    "purchase_return": "采购退货", "sale_order": "销售订单", "sale_out": "销售出库",
    "sale_return": "销售退货", "retail_out": "零售出库", "retail_back": "零售退货",
    "other_in": "其他入库", "other_out": "其他出库", "allocation_out": "调拨出库",
    "assemble": "组装单", "disassemble": "拆卸单", "stocktake": "盘点录入单",
}
BIZ_KEYS = tuple(BILL_LABELS.keys())
BIZ_PERM_TOOL = {
    "purchase_apply": "draft_purchase_order", "purchase_order": "draft_purchase_order",
    "purchase_in": "draft_order", "purchase_return": "draft_order",
    "sale_order": "draft_sales_order", "sale_out": "draft_sales_order",
    "sale_return": "draft_order", "retail_out": "draft_sales_order",
    "retail_back": "draft_sales_order", "other_in": "draft_order", "other_out": "draft_order",
    "allocation_out": "draft_transfer", "assemble": "draft_assemble",
    "disassemble": "draft_assemble", "stocktake": "draft_stocktake",
}
RETURN_BIZ = {"purchase_return", "sale_return", "retail_back"}
IN_BIZ = {"purchase_apply", "purchase_order", "purchase_in", "sale_return", "retail_back",
          "other_in", "assemble", "stocktake"}
OUT_BIZ = {"purchase_return", "sale_order", "sale_out", "retail_out", "other_out",
           "allocation_out", "disassemble"}


def resolve_biz(raw):
    s = str(raw or "").strip()
    return s if s in BILL_LABELS else None


# ---------------------------------------------------------------------------
# 审核/过账口径
# ---------------------------------------------------------------------------
STATUS_LABELS = {"0": "草稿", "1": "已审核", "2": "已完成", "3": "部分完成", "9": "审核中"}
POSTED_STATUSES = ("1", "2", "3")


def status_label(raw):
    return STATUS_LABELS.get(str(raw if raw is not None else "").strip(), str(raw or ""))


def is_posted_status(raw, entity="depot_head", force_approval=True):
    s = str(raw if raw is not None else "").strip()
    if entity in ("account_head", "financial"):
        return s == "1"
    return (s in POSTED_STATUSES) if force_approval else (s != "")


def posted_condition(alias="h", force_approval=True, tenant_sql="", entity="depot_head"):
    a = str(alias or "h")
    parts = [f"IFNULL({a}.delete_flag,'0')!='1'"]
    if tenant_sql:
        parts.append(f"{a}.tenant_id={tenant_sql}")
    if force_approval:
        st = "1" if entity in ("account_head", "financial") else "status IN ('1','2','3')"
        parts.append(f"{a}.{st}" if st.startswith("status") else f"{a}.status='{st}'")
    return " AND ".join(parts)


# ---------------------------------------------------------------------------
# 主数据实体注册表（封闭集合 + 部门只读）
# ---------------------------------------------------------------------------
ENTITY_REGISTRY = {
    "商品": {"key": "material", "aliases": ("商品", "产品", "material", "product", "goods"), "unit": "种", "kind": "erp", "method": "materials"},
    "供应商": {"key": "supplier", "aliases": ("供应商", "supplier", "vendor"), "unit": "家", "kind": "erp_party", "party_type": "供应商"},
    "客户": {"key": "customer", "aliases": ("客户", "customer", "client"), "unit": "家", "kind": "erp_party", "party_type": "客户"},
    "会员": {"key": "member", "aliases": ("会员", "member"), "unit": "位", "kind": "erp_party", "party_type": "会员"},
    "仓库": {"key": "depot", "aliases": ("仓库", "depot", "warehouse"), "unit": "个", "kind": "erp", "method": "depots"},
    "账户": {"key": "account", "aliases": ("账户", "结算账户", "account"), "unit": "个", "kind": "erp", "method": "accounts"},
    "经手人": {"key": "person", "aliases": ("经手人", "人员", "person"), "unit": "个", "kind": "erp", "method": "persons"},
    "收支项目": {"key": "in_out_item", "aliases": ("收支项目", "in_out_item"), "unit": "个", "kind": "erp", "method": "in_out_items"},
    "单位": {"key": "unit", "aliases": ("单位", "计量单位", "unit"), "unit": "个", "kind": "erp", "method": "units"},
    "分类": {"key": "category", "aliases": ("分类", "商品分类", "category"), "unit": "类", "kind": "erp", "method": "categories"},
    "部门": {"key": "department", "aliases": ("部门", "组织", "department", "organization", "org"), "unit": "个", "kind": "sql_org"},
}
_ENTITY_ALIAS = {}
for _label, _spec in ENTITY_REGISTRY.items():
    _ENTITY_ALIAS[_label] = _label
    for _a in _spec.get("aliases", ()):
        _ENTITY_ALIAS[str(_a).strip().lower()] = _label


def resolve_query_entity(raw):
    """把外部实体名映射为注册表条目；未知/空返回 None（fail-closed，绝不 fallback 到商品）。"""
    s = str(raw or "").strip()
    if not s:
        return None
    label = _ENTITY_ALIAS.get(s) or _ENTITY_ALIAS.get(s.lower())
    if not label:
        return None
    spec = dict(ENTITY_REGISTRY[label])
    spec["label"] = label
    return spec


# ---------------------------------------------------------------------------
# 日期 / 算式（同一实现）
# ---------------------------------------------------------------------------
def today(now=None):
    if isinstance(now, _dt.datetime):
        return now.date()
    if isinstance(now, _dt.date):
        return now
    return _dt.date.today()


def parse_ymd(raw):
    s = str(raw or "").strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$", s)
    if not m:
        return None
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def normalize_oper_time(raw, now=None, allow_relative=True):
    s = str(raw or "").strip()
    if not s:
        return ""
    d = parse_ymd(s)
    if d:
        return d.isoformat()
    if allow_relative:
        base = today(now)
        rel = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2, "明天": 1}
        if s in rel:
            return (base + _dt.timedelta(days=rel[s])).isoformat()
    return ""


def resolve_relative_day(raw, now=None):
    return normalize_oper_time(raw, now=now, allow_relative=True) or None


# ---------------------------------------------------------------------------
# 安全算式求值（禁止 eval；ast 白名单）
# ---------------------------------------------------------------------------
_ALLOWED_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
}
def _eval_node(node):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _eval_node(node.operand)
        return v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
        a, b = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Div) and abs(b) < 1e-15:
            raise ZeroDivisionError
        return _ALLOWED_BINOPS[type(node.op)](a, b)
    raise ValueError("unsupported")


def _fmt_num(v):
    f = float(v)
    if f == int(f):
        return str(int(f))
    return ("%.4f" % f).rstrip("0").rstrip(".")


def safe_eval_arithmetic(raw):
    """仅支持数字/括号 + - * / 与 × ÷ 加 减 乘 除以；返回 {raw,value,value_text} 或 None。"""
    s = str(raw or "").strip()
    if not s or len(s) > 120:
        return None
    norm = (s.replace("×", "*").replace("÷", "/").replace("（", "(").replace("）", ")")
             .replace("加", "+").replace("减", "-").replace("乘", "*").replace("除以", "/"))
    if not re.match(r"^[\d.\s+\-*/()%]+$", norm):
        return None
    if not any(op in norm for op in ("+", "-", "*", "/")):
        return None
    if sum(1 for ch in norm if ch.isdigit()) < 2:
        return None
    try:
        expr = norm.replace("%", "/100")
        val = _eval_node(ast.parse(expr, mode="eval"))
    except Exception:
        return None
    if val != val or abs(val) > 1e15:
        return None
    val = round(val, 2)
    return {"raw": s, "value": 0.0 if val == 0 else val, "value_text": _fmt_num(val)}


__all__ = [
    "BILL_LABELS", "BIZ_KEYS", "BIZ_PERM_TOOL", "RETURN_BIZ", "IN_BIZ", "OUT_BIZ",
    "resolve_biz", "STATUS_LABELS", "POSTED_STATUSES", "status_label", "is_posted_status",
    "posted_condition", "ENTITY_REGISTRY", "resolve_query_entity", "today", "parse_ymd",
    "normalize_oper_time", "resolve_relative_day", "safe_eval_arithmetic",
]
