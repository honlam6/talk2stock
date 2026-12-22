#!/usr/bin/env python3
"""声明式工具注册表与分层域路由（ADR-17 / ADR-18 / ADR-24）。

设计原则：
- 工具不再硬编码在 ask._tools() 单函数里，而是分域声明式注册；
- 严格校验命名、JSON Schema、risk（禁止 L4）、read_only / mutates 一致性；
- **路由层严禁用词法正则门控写工具**（AGENTS.md R11）：写工具可见性只由
  「域归属（`for_domain`）+ `step.mode` + `perms.check_tool_allowed`」决定；
- `route()` 保留为**未知域兜底检索**（BM25 优先 + 只读核心工具兜底），
  单域专家模式改用 `REGISTRY.for_domain(...)` 全量注入域内 4–9 个工具。
"""
import copy
import inspect
import json
import re
import threading

from .. import config as cfgmod
from .. import contracts as contractsmod
from .. import perms as permsmod
from .. import retrieve as rmod
from ..toolresult import enveloped, is_error_payload, to_envelope, error_envelope  # noqa: F401

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_VALID_RISKS = ("L0", "L1", "L2", "L3")
_WRITE_RISKS = ("L1", "L2", "L3")
_VALID_DOMAINS = set(contractsmod.DOMAINS)
_ESCAPE_TOOL = "escalate_routing"


class ToolContext(object):
    """一次 Agent 调用传给工具处理器的运行上下文。"""

    def __init__(self, erp=None, on_event=None, images=None, previous_draft=None,
                 attachments=None, perm_ctx=None, operator="", omni_cfg=None):
        self.erp = erp
        self.on_event = on_event
        self.images = images or []
        self.previous_draft = previous_draft
        self.attachments = attachments or []
        self.perm_ctx = perm_ctx
        self.operator = operator or cfgmod.current_username() or ""
        # 挂载期与派发期必须读同一份 omni 配置（否则 write_levels 等配置门会被绕过）
        self.omni_cfg = dict(omni_cfg) if isinstance(omni_cfg, dict) else None


def _schema_to_hint(schema):
    props = (schema or {}).get("properties") or {}
    if not props:
        return "{}"
    sample = {}
    for k, v in props.items():
        if isinstance(v, dict):
            sample[k] = v.get("description") or v.get("type") or ""
        else:
            sample[k] = ""
    return json.dumps(sample, ensure_ascii=False)


class _CompactSchemaShim(object):
    """Make a raw schema dict look like a ToolSpec for compact_args_schema recursion."""

    def __init__(self, d):
        self.args_schema = d
        self.compact_schema = {}

    def compact_args_schema(self, max_desc=48):
        src = self.args_schema or {}
        props = {}
        for k, v in (src.get("properties") or {}).items():
            if not isinstance(v, dict):
                props[k] = v
                continue
            nv = {kk: vv for kk, vv in v.items()
                  if kk in ("type", "enum", "items", "additionalProperties", "default")}
            if isinstance(nv.get("items"), dict):
                it = nv["items"]
                if it.get("type") == "object" and it.get("properties"):
                    nv["items"] = _CompactSchemaShim(it).compact_args_schema(max_desc)
            props[k] = nv
        out = {"type": "object", "properties": props}
        if src.get("required"):
            out["required"] = list(src["required"])
        if src.get("additionalProperties") is True:
            out["additionalProperties"] = True
        return out


class ToolSpec(object):
    """工具声明（spec/tool-and-action-contract.md §1.1）。

    新增字段：`domains`（可被注入的专家域）、`mutates`（是否产出写草稿，由风险等级推导）、
    `compact_schema`（精简 OpenAI 参数描述）、`terminal_on_draft`（草稿成功后可终止）、
    `aliases`（仅用于 BM25 召回增强，**绝不参与任何权限或门控判定**）。
    """

    def __init__(self, name, domain, desc, args_schema, handler,
                 risk="L0", permission="", read_only=True, core=False,
                 internal=False, terminal=False, examples=None, args_hint="",
                 domains=None, mutates=None, compact_schema=None,
                 terminal_on_draft=False, aliases=None):
        self.name = str(name)
        self.domain = str(domain)
        self.desc = str(desc)
        schema_src = copy.deepcopy(args_schema) if isinstance(args_schema, dict) else {"type": "object", "properties": {}}
        props0 = schema_src.setdefault("properties", {})
        try:
            for _mp in contractsmod.draft_meta_param_names(self.name):
                props0.setdefault(_mp, dict(contractsmod.META_PARAM_SCHEMAS[_mp]))
        except Exception:
            pass
        self.args_schema = schema_src
        # 单一结果信封：无论 handler 返回什么形状，都规范化成 (data, note, extra)。
        # 根因修复：历史上 handler 有 tuple / {"error":...} / {"ok":False,...} 三种约定，
        # 执行器只认 tuple，导致 memory/session_search 永远 DIRTY_DATA_ERROR、
        # 权限拒绝被误报成脏数据、{"ok":False} 元组又被当成成功。
        self.raw_handler = handler
        self.handler = enveloped(handler)
        self.risk = str(risk).upper()
        self.permission = str(permission or "")
        self.read_only = bool(read_only)
        self.core = bool(core)
        self.internal = bool(internal)
        self.terminal = bool(terminal)
        self.examples = list(examples or [])
        self.domains = [str(d) for d in (domains or [])] or [self.domain]
        if self.domain not in self.domains:
            self.domains.insert(0, self.domain)
        self.mutates = (self.risk in _WRITE_RISKS) if mutates is None else bool(mutates)
        self.compact_schema = dict(compact_schema or {})
        self.terminal_on_draft = bool(terminal_on_draft)
        self.aliases = [str(a) for a in (aliases or []) if str(a).strip()]
        self.args_hint = args_hint or _schema_to_hint(self.args_schema)

    def compact_args_schema(self, max_desc=48):
        """精简参数描述（省去冗长说明与示例，用于 Token 预算敏感注入）。"""
        if self.compact_schema:
            return self.compact_schema
        src = self.args_schema or {}
        props = {}
        for k, v in (src.get("properties") or {}).items():
            if not isinstance(v, dict):
                props[k] = v
                continue
            nv = {kk: vv for kk, vv in v.items()
                  if kk in ("type", "enum", "items", "additionalProperties", "default",
                            "anyOf", "oneOf", "x-action-required", "minimum", "maximum")}
            if isinstance(nv.get("items"), dict):
                it = nv["items"]
                if it.get("type") == "object" and it.get("properties"):
                    nv["items"] = _CompactSchemaShim(it).compact_args_schema(max_desc)
            desc = str(v.get("description") or "")
            if desc:
                nv["description"] = desc[:max_desc]
            props[k] = nv
        out = {"type": "object", "properties": props}
        if src.get("required"):
            out["required"] = list(src["required"])
        for kk in ("anyOf", "oneOf", "x-action-required"):
            if src.get(kk):
                out[kk] = copy.deepcopy(src[kk])
        return out

    def to_meta(self):
        """导出为 WP-1 冻结的 contracts.ToolMeta（跨包契约）。"""
        return contractsmod.ToolMeta(
            name=self.name, domain=self.domain, domains=list(self.domains),
            risk=self.risk, read_only=self.read_only, mutates=self.mutates,
            permission=self.permission, terminal_on_draft=self.terminal_on_draft,
            compact_schema=self.compact_args_schema(), examples=list(self.examples),
        )


class ToolRegistry(object):
    def __init__(self):
        self._lock = threading.Lock()
        self._tools = {}
        self._bm25 = None
        self._bm25_count = -1

    def register(self, spec):
        if not _NAME_RE.match(spec.name):
            raise ValueError(f"非法工具名：{spec.name}")
        if spec.risk == "L4" or spec.risk not in _VALID_RISKS:
            raise ValueError(f"非法风险等级 {spec.risk}（禁止注册 L4 工具：{spec.name}）")
        if spec.risk == "L0" and not spec.read_only:
            raise ValueError(f"L0 工具必须声明 read_only=True：{spec.name}")
        if spec.risk in _WRITE_RISKS and spec.read_only:
            raise ValueError(f"{spec.risk} 写工具不得声明 read_only=True：{spec.name}")
        if spec.risk in _WRITE_RISKS and not spec.mutates:
            raise ValueError(f"{spec.risk} 写工具必须声明 mutates=True：{spec.name}")
        if spec.risk == "L0" and spec.mutates:
            raise ValueError(f"L0 只读工具不得声明 mutates=True：{spec.name}")
        if not isinstance(spec.args_schema, dict) or spec.args_schema.get("type") != "object":
            raise ValueError(f"工具 {spec.name} 的 args_schema 必须是 type=object 的 dict")
        if not callable(spec.handler):
            raise ValueError(f"工具 {spec.name} 的 handler 不可调用")
        with self._lock:
            if spec.name in self._tools:
                raise ValueError(f"重复注册工具名：{spec.name}")
            self._tools[spec.name] = spec
            self._bm25 = None

    def get(self, name):
        with self._lock:
            return self._tools.get(name)

    def all_specs(self):
        with self._lock:
            return list(self._tools.values())

    def self_check(self):
        """校验全量已注册工具，返回错误消息列表（空列表代表通过）。"""
        errs = []
        specs = self.all_specs()
        if not specs:
            errs.append("注册表为空")
            return errs
        seen = set()
        for sp in specs:
            if sp.name in seen:
                errs.append(f"重复工具名：{sp.name}")
            seen.add(sp.name)
            if not _NAME_RE.match(sp.name):
                errs.append(f"非法工具名：{sp.name}")
            if sp.risk == "L4" or sp.risk not in _VALID_RISKS:
                errs.append(f"非法风险等级：{sp.name} -> {sp.risk}")
            if sp.risk == "L0" and not sp.read_only:
                errs.append(f"L0 工具未标 read_only=True：{sp.name}")
            if sp.risk != "L0" and sp.read_only:
                errs.append(f"写工具错标 read_only=True：{sp.name}")
            if sp.risk in _WRITE_RISKS and not sp.mutates:
                errs.append(f"写工具未标 mutates=True：{sp.name}")
            if sp.risk == "L0" and sp.mutates:
                errs.append(f"L0 只读工具错标 mutates=True：{sp.name}")
            if not isinstance(sp.args_schema, dict) or sp.args_schema.get("type") != "object":
                errs.append(f"无效 args_schema：{sp.name}")
            if not sp.desc.strip():
                errs.append(f"缺少工具描述：{sp.name}")
            if not isinstance(sp.domains, list) or not sp.domains:
                errs.append(f"缺少 domains 域归属：{sp.name}")
            elif sp.domain not in sp.domains:
                errs.append(f"domains 必须包含主域 {sp.domain}：{sp.name}")
            if sp.terminal_on_draft and sp.read_only:
                errs.append(f"只读工具不得声明 terminal_on_draft：{sp.name}")
            if sp.compact_schema and (not isinstance(sp.compact_schema, dict)
                                      or sp.compact_schema.get("type") != "object"):
                errs.append(f"compact_schema 必须是 type=object 的 dict：{sp.name}")
            try:
                sig = inspect.signature(sp.handler)
                pos_params = [
                    p for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                  inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                has_varargs = any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL
                    for p in sig.parameters.values()
                )
                if not has_varargs:
                    if len(pos_params) < 2:
                        errs.append(f"handler 签名至少需要 2 个位置参数 (args, ctx)：{sp.name}")
                    elif pos_params[0].name == "ctx":
                        errs.append(f"handler 参数顺序错误（首参为 ctx，应为 (args, ctx)）：{sp.name}")
            except (TypeError, ValueError):
                pass
        # 跨包契约：逃生元工具签名不得漂移（WP-1 K0 冻结）
        try:
            contractsmod.assert_signature(escalate_routing, "escalate_routing")
        except TypeError as e:
            errs.append(str(e))
        return errs

    def _ensure_index(self):
        with self._lock:
            specs = list(self._tools.values())
            if self._bm25 is not None and self._bm25_count == len(specs):
                return self._bm25
            docs = []
            for i, sp in enumerate(specs):
                text = " ".join([sp.name, sp.domain, sp.desc] + sp.examples + sp.domains + sp.aliases)
                docs.append({"id": i, "title": sp.name, "text": text, "source": sp.domain})
            idx = rmod.BM25(docs)
            self._bm25 = idx
            self._bm25_count = len(specs)
            return idx

    def _allowed(self, perm_ctx, cfg, domains=None, include_core=True):
        allowed = {}
        for sp in self.all_specs():
            if domains and sp.domain not in domains and not (include_core and sp.core):
                continue
            ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
            if ok:
                allowed[sp.name] = sp
        return allowed

    def route(self, query, perm_ctx=None, omni_cfg=None, top_k=10, domains=None,
              include_core=True):
        """未知域兜底检索：BM25 命中优先 + 只读核心工具兜底（签名与返回结构向后兼容）。

        v6 变更（ADR-18/ADR-24、R11）：
        - **彻底废除写意图正则门控**：写工具不再因问句措辞被抹杀，只受权限与域过滤约束；
        - **废除 core=True 写工具永久占坑**：只有只读核心工具作为兜底安全网，且排在
          BM25 命中之后，不再挤占业务工具槽位；
        - 无关问句仍不补位（只返回只读核心工具）。
        """
        cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
        max_total = int(cfg.get("max_tools_injected") or 12)
        q_text = str(query or "")
        allowed = self._allowed(perm_ctx, cfg, domains=domains, include_core=include_core)

        selected, seen = [], set()
        idx = self._ensure_index()
        raw_hits = idx.search(q_text, top_k=max(len(allowed), 30))
        filtered_hits = []
        for h in raw_hits:
            sp = allowed.get(h.get("title"))
            if not sp:
                continue
            # 内部元工具（如 escalate_routing）只由 for_domain 显式注入，不占兜底检索槽位
            if sp.internal and not sp.core:
                continue
            filtered_hits.append((float(h.get("score") or 0.0), sp))
        if filtered_hits:
            max_score = filtered_hits[0][0]
            min_score = max_score * 0.35
            bm25_added = 0
            for score, sp in filtered_hits:
                if score < min_score or bm25_added >= top_k or len(selected) >= max_total:
                    break
                if sp.name not in seen:
                    selected.append(sp)
                    seen.add(sp.name)
                    bm25_added += 1
        if include_core:
            for sp in allowed.values():
                if len(selected) >= max_total:
                    break
                if sp.core and sp.read_only and sp.name not in seen:
                    selected.append(sp)
                    seen.add(sp.name)
        return selected[:max_total]

    def for_domain(self, domain, perm_ctx=None, omni_cfg=None, include_writes=True,
                   include_escape=True):
        """分层域路由：返回该专家域权限允许的**全量**工具（100% 召回，ADR-24）。

        - `include_writes=False`（DAG 只读步）时只给 L0 只读工具；
        - 默认附带轻量逃生元工具 `escalate_routing`（~60 tok，最多触发 1 次重路由）。
        """
        cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
        dom = str(domain or "").strip()
        if dom == "retail":
            dom = "sales"   # retail 归一化为 sales（spec/multi-agent-runtime.md §3.2）
        out = []
        for sp in self.all_specs():
            if dom not in sp.domains:
                continue
            if not include_writes and not sp.read_only:
                continue
            ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
            if not ok:
                continue
            out.append(sp)
        if include_escape:
            esc = self.get(_ESCAPE_TOOL)
            if esc is not None and esc not in out:
                out.append(esc)
        return out


REGISTRY = ToolRegistry()


def register_tool(name, domain="core", desc="", args_schema=None, risk="L0",
                  permission="", read_only=None, core=False, internal=False,
                  terminal=False, examples=None, args_hint="", registry=None,
                  domains=None, mutates=None, compact_schema=None,
                  terminal_on_draft=False, aliases=None):
    """装饰器：将函数注册为 ToolRegistry 中的标准工具。"""
    ro = (risk.upper() == "L0") if read_only is None else bool(read_only)
    schema = args_schema or {"type": "object", "properties": {}}
    reg = registry or REGISTRY

    def deco(fn):
        spec = ToolSpec(
            name=name, domain=domain, desc=desc, args_schema=schema,
            handler=fn, risk=risk, permission=permission, read_only=ro,
            core=core, internal=internal, terminal=terminal,
            examples=examples, args_hint=args_hint,
            domains=domains, mutates=mutates, compact_schema=compact_schema,
            terminal_on_draft=terminal_on_draft, aliases=aliases,
        )
        reg.register(spec)
        return fn

    return deco


def to_agent_tools(specs, ctx):
    """把 ToolSpec 列表转换为 agent.run_agent 接受的 {name: {...}} 字典。"""
    out = {}
    for sp in specs:
        out[sp.name] = {
            "desc": sp.desc,
            "args_hint": sp.args_hint,
            "internal": sp.internal,
            "terminal": sp.terminal,
            "terminal_on_draft": bool(sp.terminal_on_draft),
            "read_only": sp.read_only,
            "risk": sp.risk,
            "args_schema": sp.args_schema,
            "compact_schema": sp.compact_args_schema(),
            "run": (lambda s: lambda args: s.handler(args or {}, ctx))(sp),
        }
    return out


def to_openai_tools(specs, compact=False):
    """把 ToolSpec 列表转换为 OpenAI Chat Completions tools 参数结构。"""
    out = []
    for sp in specs:
        out.append({
            "type": "function",
            "function": {
                "name": sp.name,
                "description": sp.desc,
                "parameters": sp.compact_args_schema() if compact else sp.args_schema,
            },
        })
    return out


# --------------------------------------------------------------------------
# WP-2 T2：写工具统一返回（ClarificationRequest 包装）与 REST 权限双层过滤助手
# --------------------------------------------------------------------------
def draft_result(action, ctx, desc_word="草稿", obs_extra=None):
    """写工具统一出口。

    - `resolve_*` 返回 ClarificationRequest（status="needs_clarification"）时：
      返回 `(obs, question, {"clarification": clar})`，**extra 绝不含 action_draft / confirm_token**；
    - 正常草稿：返回 `(obs, note, {"action_draft": ..., "confirm_token": ...})`；
    - 校验失败：返回 `(obs_with_error, None)`。
    """
    from .. import actions as actmod
    if actmod.is_clarification(action):
        clar = dict(action or {})
        question = str(clar.get("question") or clar.get("summary") or "需要补充关键信息")
        obs = {
            "needs_clarification": True,
            "status": "needs_clarification",
            "kind": clar.get("kind") or "",
            "question": question,
            "missing_fields": clar.get("missing_fields") or [],
            "candidates": clar.get("candidates") or [],
            "suggestions": clar.get("suggestions") or [],
        }
        return obs, question, {"clarification": clar}
    prep = actmod.prepare_action(
        action, meta={"source": "omni_tool", "operator": getattr(ctx, "operator", "")},
        perm_ctx=getattr(ctx, "perm_ctx", None),
        omni_cfg=getattr(ctx, "omni_cfg", None),
    )
    if not prep.get("ok"):
        return {"error": prep.get("message") or "起草校验失败",
                "errors": prep.get("errors") or []}, None
    act = prep["action"]
    extra = {"action_draft": act, "confirm_token": prep["confirm_token"]}
    rev_hint = str(act.get("reverse_hint") or "").strip()
    warns = [str(w).strip().rstrip("。；;") for w in (act.get("warnings") or []) if str(w).strip()]
    obs = {"drafted": True, "kind": act["kind"], "risk": act["risk"],
           "summary": act["summary"], "warnings": act.get("warnings") or [],
           "needs_user_confirm": True}
    if rev_hint:
        obs["reverse_hint"] = rev_hint
    if obs_extra:
        obs.update(obs_extra)
    note = f"已生成{desc_word}（待人工确认）：{act['summary']}。"
    if warns:
        note += " 注意：" + "；".join(warns[:3]) + "。"
    if rev_hint and (act.get("risk") == "L3" or act.get("kind") in ("order.close", "bill.void", "finance.void")):
        note += f" 风险提示：{rev_hint}。"
    return obs, note, extra


def clamp_rest_args(ctx, depot="", party="", is_customer=False):
    """REST 请求前参数钳制：把仓库/往来单位名称解析成 ID 后校验是否越权。"""
    pctx = getattr(ctx, "perm_ctx", None)
    if pctx is None or pctx.is_admin:
        return True, ""
    erp = getattr(ctx, "erp", None)
    depot_id = organ_id = None
    if depot and erp is not None and hasattr(erp, "find_depot"):
        try:
            row, _ = erp.find_depot(str(depot))
            depot_id = (row or {}).get("id")
        except Exception:
            depot_id = None
    if party and erp is not None and hasattr(erp, "find_party"):
        for ptype in (("客户", "会员") if is_customer else ("供应商", "客户", "会员")):
            try:
                row, _ = erp.find_party(str(party), ptype)
            except Exception:
                row = None
            if row and row.get("id"):
                organ_id = row.get("id")
                break
    return permsmod.check_rest_params(pctx, depot_id=depot_id, organ_id=organ_id,
                                      is_customer=is_customer)


def scope_rows(rows, ctx, depot_key="depotId", organ_key="organId", customer_only=False):
    """REST 返回后行级过滤（受限成员 fail-closed：缺维度键的行一律丢弃）。"""
    return permsmod.filter_rest_rows(rows, getattr(ctx, "perm_ctx", None),
                                     depot_key=depot_key, organ_key=organ_key,
                                     customer_only=customer_only)


def aggregate_denied(ctx, what=""):
    """聚合型接口无法按行拆分权限范围时，受限成员直接拒绝（spec §6.2b）。"""
    return permsmod.rest_aggregate_denied(getattr(ctx, "perm_ctx", None), what)


def scoped(ctx):
    """当前上下文是否受仓库/客户行级数据权限限制。"""
    pctx = getattr(ctx, "perm_ctx", None)
    return bool(pctx is not None and not pctx.is_admin
                and (pctx.depot_flag or pctx.customer_flag))


# --------------------------------------------------------------------------
# Mode A 单域逃生出口（spec/multi-agent-runtime.md §2.1；签名由 WP-1 K0 冻结）
# --------------------------------------------------------------------------
def escalate_routing(reason, suggested_domains=None, ctx=None):
    """声明当前专家域无法覆盖需求，请求重路由（每轮最多 1 次）。"""
    doms = [str(d).strip() for d in (suggested_domains or []) if str(d).strip()]
    doms = [d for d in doms if d in _VALID_DOMAINS]
    note = "已声明错域并请求重路由"
    if doms:
        note += "（建议域：%s）" % "、".join(doms)
    return ({"escalated": True, "reason": str(reason or ""), "suggested_domains": doms},
            note + "。")


@register_tool(
    name=_ESCAPE_TOOL, domain="core", risk="L0", read_only=True, internal=True,
    desc="当前专家域无法覆盖用户需求时，声明错域并请求重路由（每轮最多 1 次）",
    args_schema={
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "为什么当前域无法回答（简述）"},
            "suggested_domains": {
                "type": "array", "items": {"type": "string"},
                "description": "建议改派的业务域，可空",
            },
        },
        "required": ["reason"],
    },
    examples=[
        "这个问题不属于采购域，请重新路由",
        "当前域没有对应工具，申请换域处理",
        "发现跨域需求，请求重路由到其他专家域",
    ],
)
def _t_escalate_routing(args, ctx):
    return escalate_routing(str((args or {}).get("reason") or ""),
                            (args or {}).get("suggested_domains"), ctx)


_LOADED = False
_LOAD_LOCK = threading.Lock()


def ensure_loaded():
    """惰性导入所有域工具模块完成注册（幂等、线程安全）。"""
    global _LOADED
    if _LOADED:
        return REGISTRY
    with _LOAD_LOCK:
        if _LOADED:
            return REGISTRY
        from . import legacy    # noqa: F401
        from . import purchase  # noqa: F401
        from . import sales     # noqa: F401
        from . import inventory # noqa: F401
        from . import finance   # noqa: F401
        from . import master    # noqa: F401
        from . import report    # noqa: F401
        from . import workflow  # noqa: F401
        from . import system    # noqa: F401
        _LOADED = True
    return REGISTRY


def capability_catalog(max_per_domain=12):
    """从工具注册表自动生成「各域只读工具能力目录」，供规划器做职责路由（单一事实来源）。

    不再在 planner prompt 里手写工具清单：工具新增/改名/改描述后目录自动同步；
    跨多个业务域复用的只读工具（如 procurement_suggest 同时挂在 purchase 与 inventory）
    会在其声明的所有 domains 下展示，避免规划器误以为某域缺少该能力而强行拆步。
    """
    ensure_loaded()
    groups = {}
    for sp in REGISTRY.all_specs():
        if sp.internal or not sp.read_only:
            continue
        desc = str(sp.desc or "").strip()
        desc = re.split(r"[（(，。；;]", desc)[0][:36]
        entry = f"{sp.name}（{desc}）" if desc else sp.name
        doms = list(sp.domains or [sp.domain or "core"])
        for dom in doms:
            if not dom or (dom == "core" and len(doms) > 1):
                continue
            items = groups.setdefault(dom, [])
            if entry in items or len(items) >= max_per_domain:
                continue
            items.append(entry)
    return "\n".join(f"- {dom}: " + "；".join(items) for dom, items in groups.items())

