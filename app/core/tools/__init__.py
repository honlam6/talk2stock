#!/usr/bin/env python3
"""声明式工具注册表与 BM25 动态路由（ADR-17, ADR-18）。

设计原则：
- 工具不再硬编码在 ask._tools() 单函数里，而是分域声明式注册；
- 严格校验命名、JSON Schema、risk（禁止 L4）、read_only 一致性；
- 支持按权限裁剪 + BM25 检索 Top-K 注入 + 输出 OpenAI tools Schema 与旧 run_agent 工具字典。
"""
import json
import re
import threading

from .. import config as cfgmod
from .. import perms as permsmod
from .. import retrieve as rmod

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_VALID_RISKS = ("L0", "L1", "L2", "L3")
_WRITE_INTENT_RE = re.compile(
    r"起草|草稿|创建|生成|开|下单|下采购|下销售|补货|录|收款|付款|收.{0,12}(?:货款|预付款)|付.{0,12}货款|转账|记一笔|"
    r"退货|转销售|转采购|转入库|转出库|转单|审核|反审核|作废|删除|删单|结案|新建|修改|改|"
    r"停用|启用|调拨|组装|拆卸|盘点|买|卖|进货|出库|入库|建档|添加"
)


class ToolContext(object):
    """一次 Agent 调用传给工具处理器的运行上下文。"""

    def __init__(self, erp=None, on_event=None, images=None, previous_draft=None,
                 attachments=None, perm_ctx=None, operator=""):
        self.erp = erp
        self.on_event = on_event
        self.images = images or []
        self.previous_draft = previous_draft
        self.attachments = attachments or []
        self.perm_ctx = perm_ctx
        self.operator = operator or cfgmod.current_username() or ""


class ToolSpec(object):
    def __init__(self, name, domain, desc, args_schema, handler,
                 risk="L0", permission="", read_only=True, core=False,
                 internal=False, terminal=False, examples=None, args_hint=""):
        self.name = str(name)
        self.domain = str(domain)
        self.desc = str(desc)
        self.args_schema = args_schema or {"type": "object", "properties": {}}
        self.handler = handler
        self.risk = str(risk).upper()
        self.permission = str(permission or "")
        self.read_only = bool(read_only)
        self.core = bool(core)
        self.internal = bool(internal)
        self.terminal = bool(terminal)
        self.examples = list(examples or [])
        self.args_hint = args_hint or _schema_to_hint(self.args_schema)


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
        if spec.risk in ("L1", "L2", "L3") and spec.read_only:
            raise ValueError(f"{spec.risk} 写工具不得声明 read_only=True：{spec.name}")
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
            if not isinstance(sp.args_schema, dict) or sp.args_schema.get("type") != "object":
                errs.append(f"无效 args_schema：{sp.name}")
            if not sp.desc.strip():
                errs.append(f"缺少工具描述：{sp.name}")
        return errs

    def _ensure_index(self):
        with self._lock:
            specs = list(self._tools.values())
            if self._bm25 is not None and self._bm25_count == len(specs):
                return self._bm25
            docs = []
            for i, sp in enumerate(specs):
                text = " ".join([sp.name, sp.domain, sp.desc] + sp.examples)
                docs.append({"id": i, "title": sp.name, "text": text, "source": sp.domain})
            idx = rmod.BM25(docs)
            self._bm25 = idx
            self._bm25_count = len(specs)
            return idx

    def route(self, query, perm_ctx=None, omni_cfg=None, top_k=10, domains=None,
              include_core=True):
        """按权限 + 业务域过滤，再以 core 工具 + BM25 分数阈值（≥0.35×最高分）返回精简工具子集。

        D1 规则：
        - 不整域全塞（domains 仅作为过滤条件）；
        - 不补位填充（无关问句只返回核心工具）；
        - 写工具（risk != L0）仅在问句含写意图且 BM25 命中时注入；
        - 默认上限 max_tools_injected = 12。
        """
        cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
        max_total = int(cfg.get("max_tools_injected") or 12)
        q_text = str(query or "")
        has_write_intent = bool(_WRITE_INTENT_RE.search(q_text))

        specs = self.all_specs()
        allowed = {}
        for sp in specs:
            if domains and sp.domain not in domains and not (include_core and sp.core):
                continue
            ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=perm_ctx, omni_cfg=cfg)
            if ok:
                allowed[sp.name] = sp

        selected = []
        seen = set()
        if include_core:
            for sp in allowed.values():
                if sp.core and sp.name not in seen:
                    if sp.risk != "L0" and not has_write_intent:
                        continue
                    selected.append(sp)
                    seen.add(sp.name)

        idx = self._ensure_index()
        raw_hits = idx.search(q_text, top_k=max(len(specs), 30))
        filtered_hits = []
        for h in raw_hits:
            name = h.get("title")
            sp = allowed.get(name)
            if not sp:
                continue
            if sp.risk != "L0" and not has_write_intent:
                continue
            filtered_hits.append((float(h.get("score") or 0.0), sp))

        if filtered_hits:
            max_score = filtered_hits[0][0]
            min_score = max_score * 0.35
            bm25_added = 0
            for score, sp in filtered_hits:
                if score < min_score or bm25_added >= top_k:
                    break
                if sp.name not in seen:
                    selected.append(sp)
                    seen.add(sp.name)
                    bm25_added += 1
                    if len(selected) >= max_total:
                        break

        return selected[:max_total]


REGISTRY = ToolRegistry()


def register_tool(name, domain="core", desc="", args_schema=None, risk="L0",
                  permission="", read_only=None, core=False, internal=False,
                  terminal=False, examples=None, args_hint="", registry=None):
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
            "read_only": sp.read_only,
            "risk": sp.risk,
            "args_schema": sp.args_schema,
            "run": (lambda s: lambda args: s.handler(args or {}, ctx))(sp),
        }
    return out


def to_openai_tools(specs):
    """把 ToolSpec 列表转换为 OpenAI Chat Completions tools 参数结构。"""
    out = []
    for sp in specs:
        out.append({
            "type": "function",
            "function": {
                "name": sp.name,
                "description": sp.desc,
                "parameters": sp.args_schema,
            },
        })
    return out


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
