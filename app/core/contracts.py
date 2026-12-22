#!/usr/bin/env python3
"""Omni v6 跨工作包冻结契约（WP-1 / K0）。

本模块是 WP-1~WP-7 共享数据结构的**唯一权威定义**，只允许依赖 Python 3 标准库，
**禁止 import 任何 `core.*` 模块**（保证零循环依赖）。

冻结内容：
- 常量：14 类 ActionDraft kind、风险等级、域、状态枚举、字段来源枚举、合并状态枚举；
- 结构：`ActionDraftV2`、`ClarificationRequest`、`ActionSlot`、`RouteDecision`、
  `StepArtifact`、`ToolMeta`；
- 函数签名约定：`patch_action` / `escalate_routing`（用 `inspect.Signature` 固化，
  下游 WP 用 `assert_signature()` 自检，防止跨包接口漂移）。

向后兼容（AGENTS.md R6）：`ActionDraftV2.to_dict()` 产出的键是 v5 草稿键的**超集**，
旧消费者（tools/server/前端）继续按 v5 键名读取即可。
"""
import inspect
from dataclasses import dataclass, field, fields as _dc_fields

# --------------------------------------------------------------------------
# 常量（与 spec/tool-and-action-contract.md §2、§7 对齐）
# --------------------------------------------------------------------------
ACTION_KINDS = (
    "bill.create",
    "bill.update",
    "bill.audit",
    "bill.unaudit",
    "bill.void",
    "order.close",
    "finance.create",
    "finance.update",
    "finance.audit",
    "finance.unaudit",
    "finance.void",
    "master.create",
    "master.update",
    "master.toggle",
)

RISK_LEVELS = ("L1", "L2", "L3")
FORBIDDEN_RISK = "L4"          # 永久禁止签发与执行（AGENTS.md R7）

DOMAINS = (
    "core", "purchase", "sales", "retail", "inventory",
    "finance", "master", "report", "workflow", "analytics", "system",
)

# ActionSlot.status（spec/editing-and-edge-cases.md §2 场景 2）
SLOT_STATUSES = ("draft", "clarifying", "committed", "dismissed")

# ClarificationRequest.status（spec/tool-and-action-contract.md §2.2）
CLARIFICATION_STATUS = "needs_clarification"

# 并发合并状态（spec/editing-and-edge-cases.md §3）
MERGE_STATUS_CLEAN = "no_concurrent_change"
MERGE_STATUS_AUTO = "auto_merged_disjoint"
MERGE_STATUS_CONFLICT = "conflict_requires_choice"
MERGE_STATUS_OBSOLETE = "obsolete"

# 零信任补丁必须丢弃的客户端字段（ADR-27 / R16）
ZERO_TRUST_DROPPED_KEYS = (
    "before", "before_hash", "risk", "confirm_code", "diff", "errors", "warnings",
)

#: 起草类工具通用动作元参数（一等 schema 契约，由 ToolSpec 自动注入草稿工具并派生到门面）
META_PARAM_SCHEMAS = {
    "replace_slot": {"type": "integer", "minimum": 0, "description": "原地替换槽位号"},
    "oper_time": {"type": "string", "description": "业务日期 YYYY-MM-DD"},
    "pay_amount": {"type": "number", "description": "实付/实收金额"},
}
DRAFT_META_PARAMS = {
    "bill": ("replace_slot", "oper_time", "pay_amount"),
    "finance": ("replace_slot", "oper_time", "pay_amount"),
    "master": ("replace_slot",),
    "workflow": ("replace_slot",),
}
_DRAFT_FAMILY = {
    "draft_order": "bill", "draft_purchase_order": "bill", "draft_sales_order": "bill",
    "draft_order_to_bill": "bill", "draft_transfer": "bill", "draft_assemble": "bill",
    "draft_stocktake": "bill",
    "draft_finance": "finance", "draft_finance_update": "finance",
    "draft_master_create": "master", "draft_master_update": "master", "draft_master_toggle": "master",
    "draft_bill_update": "workflow", "draft_bill_audit": "workflow",
    "draft_order_close": "workflow", "draft_bill_void": "workflow",
}


def draft_meta_param_names(tool_name):
    fam = _DRAFT_FAMILY.get(str(tool_name or ""))
    return DRAFT_META_PARAMS.get(fam, ()) if fam else ()


def _as_dict(v):
    return dict(v) if isinstance(v, dict) else {}


def _as_list(v):
    return list(v) if isinstance(v, (list, tuple)) else []


def _as_str(v):
    return "" if v is None else str(v)


# --------------------------------------------------------------------------
# ActionDraft v2
# --------------------------------------------------------------------------
@dataclass
class ActionDraftV2:
    """统一 ActionDraft v2（spec/tool-and-action-contract.md §2.1）。"""

    id: str = ""
    kind: str = ""
    domain: str = "core"
    risk: str = "L1"
    title: str = ""
    semantic_key: str = ""
    target: dict = field(default_factory=dict)
    payload: dict = field(default_factory=dict)
    before: dict = None
    diff: list = field(default_factory=list)
    reason: str = ""
    summary: str = ""
    editable_fields: list = field(default_factory=list)
    field_provenance: dict = field(default_factory=dict)
    suggestions: list = field(default_factory=list)
    dedupe_hits: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    confirm_code: str = ""
    reverse_hint: str = ""
    ops: dict = field(default_factory=dict)          # header_ops / item_ops / base_items（K4）

    def to_dict(self):
        return {
            "id": _as_str(self.id),
            "kind": _as_str(self.kind),
            "domain": _as_str(self.domain),
            "risk": _as_str(self.risk).upper(),
            "title": _as_str(self.title),
            "semantic_key": _as_str(self.semantic_key),
            "target": _as_dict(self.target),
            "payload": _as_dict(self.payload),
            "before": dict(self.before) if isinstance(self.before, dict) else None,
            "diff": _as_list(self.diff),
            "reason": _as_str(self.reason),
            "summary": _as_str(self.summary),
            "editable_fields": _as_list(self.editable_fields),
            "field_provenance": _as_dict(self.field_provenance),
            "suggestions": _as_list(self.suggestions),
            "dedupe_hits": _as_list(self.dedupe_hits),
            "warnings": _as_list(self.warnings),
            "errors": _as_list(self.errors),
            "confirm_code": _as_str(self.confirm_code),
            "reverse_hint": _as_str(self.reverse_hint),
            "ops": _as_dict(self.ops),
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        """与 actions.base.validate_action_draft 同口径的字段合法性校验。"""
        errs = []
        if self.kind not in ACTION_KINDS:
            errs.append(f"未知操作类型：{self.kind}")
        r = _as_str(self.risk).upper()
        if r == FORBIDDEN_RISK or r not in RISK_LEVELS:
            errs.append(f"非法风险等级：{r}")
        if r in ("L2", "L3") and not _as_str(self.reason).strip():
            errs.append("L2/L3 变更或高危操作必须填写原因（reason）")
        if r in ("L2", "L3") and (not isinstance(self.before, dict) or not self.before):
            errs.append("L2/L3 操作缺少 before 快照")
        if r == "L3" and not _as_str(self.confirm_code).strip():
            errs.append("L3 高危操作缺少二次确认码（confirm_code）")
        errs.extend(_as_str(e) for e in _as_list(self.errors) if e)
        return errs


# --------------------------------------------------------------------------
# ClarificationRequest（ADR-16 贯通）
# --------------------------------------------------------------------------
@dataclass
class ClarificationRequest:
    """强制澄清对象：缺 HARD_REQUIRED 或实体歧义时返回，绝不出草稿与令牌。"""

    kind: str = ""
    domain: str = "core"
    question: str = ""
    missing_fields: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    suggestions: list = field(default_factory=list)
    partial_payload: dict = field(default_factory=dict)
    title: str = ""

    def to_dict(self):
        """返回兼容 v5 消费者（tools 读 title/summary/warnings/errors）的澄清对象。

        关键不变量：`status == "needs_clarification"` 且 `confirm_token == ""`，
        绝不携带可提交的 `before` / `confirm_code`。
        """
        q = _as_str(self.question)
        missing = _as_list(self.missing_fields)
        return {
            "status": CLARIFICATION_STATUS,
            "id": "",
            "kind": _as_str(self.kind),
            "domain": _as_str(self.domain),
            "risk": "L1",
            "title": _as_str(self.title) or q[:40] or "需要补充信息",
            "question": q,
            "summary": q,
            "missing_fields": missing,
            "candidates": _as_list(self.candidates),
            "suggestions": _as_list(self.suggestions),
            "partial_payload": _as_dict(self.partial_payload),
            # —— 以下为 v5 草稿形状兼容键（值全部为空/中性，杜绝被误当可提交草稿）——
            "semantic_key": "",
            "target": {},
            "payload": _as_dict(self.partial_payload),
            "before": None,
            "diff": [],
            "reason": "",
            "editable_fields": [],
            "field_provenance": {},
            "dedupe_hits": [],
            "warnings": [],
            "errors": [_as_str(m.get("reason") or m.get("label") or m.get("field"))
                       for m in missing if isinstance(m, dict)],
            "confirm_code": "",
            "confirm_token": "",
            "reverse_hint": "",
            "ops": {},
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        errs = []
        if not _as_str(self.question).strip():
            errs.append("ClarificationRequest 必须给出 question")
        if not _as_list(self.missing_fields) and not _as_list(self.candidates):
            errs.append("ClarificationRequest 必须给出 missing_fields 或 candidates")
        return errs


def is_clarification(obj):
    """判定 resolve_action 返回的是澄清对象而非可提交草稿。"""
    return isinstance(obj, dict) and _as_str(obj.get("status")) == CLARIFICATION_STATUS


# --------------------------------------------------------------------------
# ActionSlot / RouteDecision / StepArtifact / ToolMeta
# --------------------------------------------------------------------------
@dataclass
class ActionSlot:
    """会话多草稿槽位（spec/editing-and-edge-cases.md §2 场景 2）。"""

    slot_index: int = 0
    kind: str = ""
    domain: str = "core"
    status: str = "draft"
    action_draft: dict = field(default_factory=dict)
    clarification: dict = field(default_factory=dict)
    partial_failures: list = field(default_factory=list)

    def to_dict(self):
        return {
            "slot_index": int(self.slot_index or 0),
            "kind": _as_str(self.kind),
            "domain": _as_str(self.domain),
            "status": _as_str(self.status) or "draft",
            "action_draft": _as_dict(self.action_draft),
            "clarification": _as_dict(self.clarification),
            "partial_failures": _as_list(self.partial_failures),
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        errs = []
        if self.status not in SLOT_STATUSES:
            errs.append(f"非法槽位状态：{self.status}")
        if self.kind and self.kind not in ACTION_KINDS:
            errs.append(f"未知操作类型：{self.kind}")
        if self.status == "draft" and not _as_dict(self.action_draft):
            errs.append("draft 槽位必须携带 action_draft")
        if self.status == "clarifying" and not _as_dict(self.clarification):
            errs.append("clarifying 槽位必须携带 clarification")
        return errs


@dataclass
class RouteDecision:
    """路由决策输出（spec/multi-agent-runtime.md §3.1）。"""

    mode: str = "single"
    domain: str = ""
    domains: list = field(default_factory=list)
    plan: dict = None
    active_action_revision: bool = False
    target_slot_index: int = None
    escalated_from: str = ""
    source: str = "fast_rule"
    router_ms: int = 0
    router_tokens: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0})
    reason: str = ""
    reject_code: str = ""
    confidence: float = 1.0

    def to_dict(self):
        return {
            "mode": _as_str(self.mode),
            "domain": _as_str(self.domain),
            "domains": _as_list(self.domains),
            "plan": dict(self.plan) if isinstance(self.plan, dict) else None,
            "active_action_revision": bool(self.active_action_revision),
            "target_slot_index": self.target_slot_index,
            "escalated_from": _as_str(self.escalated_from),
            "source": _as_str(self.source),
            "router_ms": int(self.router_ms or 0),
            "router_tokens": _as_dict(self.router_tokens),
            "reason": _as_str(self.reason),
            "reject_code": _as_str(self.reject_code),
            "confidence": float(self.confidence if self.confidence is not None else 1.0),
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        errs = []
        if self.mode not in ("single", "analytics", "dag", "revision", "out_of_scope", "reject", "clarify"):
            errs.append(f"非法路由模态：{self.mode}")
        if self.mode in ("single", "analytics", "revision") and not _as_str(self.domain):
            errs.append(f"{self.mode} 模态必须给出 domain")
        if self.mode == "dag" and not isinstance(self.plan, dict):
            errs.append("dag 模态必须给出 plan")
        if self.active_action_revision and self.target_slot_index is None:
            errs.append("修订快路径必须锁定 target_slot_index")
        return errs


@dataclass
class StepArtifact:
    """DAG 子步骤类型化产物（spec/multi-agent-runtime.md §3.3）。"""

    step: int = 0
    domain: str = ""
    mode: str = "read"
    ok: bool = False
    answer: str = ""
    notes: list = field(default_factory=list)
    structured_facts: list = field(default_factory=list)
    resolved_entities: dict = field(default_factory=dict)
    drafts: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    clarifications: list = field(default_factory=list)
    grounding_observations: list = field(default_factory=list)

    def to_dict(self):
        return {
            "step": int(self.step or 0),
            "domain": _as_str(self.domain),
            "mode": _as_str(self.mode) or "read",
            "ok": bool(self.ok),
            "answer": _as_str(self.answer),
            "notes": _as_list(self.notes),
            "structured_facts": _as_list(self.structured_facts),
            "resolved_entities": _as_dict(self.resolved_entities),
            "drafts": _as_list(self.drafts),
            "actions": _as_list(self.actions),
            "clarifications": _as_list(self.clarifications),
            "grounding_observations": _as_list(self.grounding_observations),
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        errs = []
        if int(self.step or 0) <= 0:
            errs.append("StepArtifact.step 必须为正整数")
        if self.mode not in ("read", "write"):
            errs.append(f"非法步骤模式：{self.mode}")
        if self.mode == "write" and self.domain in ("report", "analytics", "system"):
            errs.append(f"只读域 {self.domain} 不允许写步骤")
        return errs


@dataclass
class ToolMeta:
    """声明式工具元数据（spec/tool-and-action-contract.md §1.1）。"""

    name: str = ""
    domain: str = ""
    domains: list = field(default_factory=list)
    risk: str = "L0"
    read_only: bool = True
    mutates: bool = False
    permission: str = ""
    terminal_on_draft: bool = False
    compact_schema: dict = field(default_factory=dict)
    examples: list = field(default_factory=list)

    def to_dict(self):
        return {
            "name": _as_str(self.name),
            "domain": _as_str(self.domain),
            "domains": _as_list(self.domains),
            "risk": _as_str(self.risk).upper(),
            "read_only": bool(self.read_only),
            "mutates": bool(self.mutates),
            "permission": _as_str(self.permission),
            "terminal_on_draft": bool(self.terminal_on_draft),
            "compact_schema": _as_dict(self.compact_schema),
            "examples": _as_list(self.examples),
        }

    @classmethod
    def from_dict(cls, d):
        d = _as_dict(d)
        known = {f.name for f in _dc_fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def validate(self):
        errs = []
        if not _as_str(self.name):
            errs.append("ToolMeta.name 不能为空")
        r = _as_str(self.risk).upper()
        if r == FORBIDDEN_RISK:
            errs.append("L4 永久禁止注册为工具")
        elif r not in ("L0", "L1", "L2", "L3"):
            errs.append(f"非法工具风险等级：{r}")
        if r == "L0" and not self.read_only:
            errs.append("L0 工具必须 read_only=True")
        if r in ("L1", "L2", "L3") and self.read_only:
            errs.append(f"{r} 写工具必须 read_only=False")
        if r in ("L1", "L2", "L3") and not self.mutates:
            errs.append(f"{r} 写工具必须 mutates=True")
        return errs


# --------------------------------------------------------------------------
# 跨包函数签名约定（防接口漂移）
# --------------------------------------------------------------------------
PATCH_ACTION_SIGNATURE = inspect.Signature([
    inspect.Parameter("action_draft", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    inspect.Parameter("edits", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    inspect.Parameter("erp", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None),
    inspect.Parameter("omni_cfg", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None),
])

ESCALATE_ROUTING_SIGNATURE = inspect.Signature([
    inspect.Parameter("reason", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    inspect.Parameter("suggested_domains", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None),
    inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None),
])

SIGNATURE_CONVENTIONS = {
    "patch_action": PATCH_ACTION_SIGNATURE,
    "escalate_routing": ESCALATE_ROUTING_SIGNATURE,
}


def assert_signature(fn, expected):
    """校验实现函数与冻结签名一致；不一致抛 TypeError（供各 WP 自检）。"""
    got = inspect.signature(fn)
    want = expected if isinstance(expected, inspect.Signature) else SIGNATURE_CONVENTIONS[expected]
    if list(got.parameters) != list(want.parameters):
        raise TypeError(f"{getattr(fn, '__name__', fn)} 签名漂移：{got} != {want}")
    for name, p in want.parameters.items():
        gp = got.parameters[name]
        if gp.kind != p.kind or gp.default is not p.default:
            raise TypeError(f"{getattr(fn, '__name__', fn)} 参数 {name} 与冻结契约不一致")
    return True
