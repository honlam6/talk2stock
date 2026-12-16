#!/usr/bin/env python3
"""独立测试集 · 共享夹具（harness）。

设计原则（刻意「不拟合」现有实现）：
- 测试从**注册表 / 领域不变量 / 需求**推导，而不是从 v8 门面代码的现状推导；
- 门面到底把哪个 action 派发到哪个底层工具，**用行为探测**（把注册表 handler 换成间谍）
  得出，绝不读私有映射表——否则测试只是在给现状拍照；
- 所有断言失败信息必须点名「违反的不变量」，便于归因到设计缺陷而非改两行代码。
"""
import contextlib
import hashlib
import json
import os
import random
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP = os.path.join(ROOT, "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

from core import config as cfgmod            # noqa: E402
from core import perms as permsmod           # noqa: E402
from core import tools as toolsmod           # noqa: E402
from core.agents import single_core as scmod  # noqa: E402

# ---------------------------------------------------------------------------
# 需求常量（写死的是「要求」，不是现状）
# ---------------------------------------------------------------------------
#: 冷启动工具定义 payload 上限（tokens）。用真实分词器验证（无分词器时退化为保守上界护栏）。
#: 依据：派生门面 16 工具实测 2916 tok（o200k）；旧手写门面 1605 tok 但能力残缺。
TOOL_PAYLOAD_TOKEN_BUDGET = 3000
#: 冷启动「系统+规则+记忆+工具」总注入上限（tokens，记忆为空时）。
COLD_START_TOKEN_BUDGET = 6000
#: 单步 prompt 增长上限（bytes）——观察回喂不得无界膨胀。
PER_STEP_GROWTH_BYTES = 12000

SELECTOR_NAMES = ("action", "kind")

ALL_DOMAINS = ["core", "purchase", "sales", "retail", "inventory", "finance",
               "master", "report", "workflow", "system"]

#: 允许「不通过门面暴露」的注册表工具（必须写明理由，否则完整性测试失败）。
EXEMPT_TOOLS = {
    "escalate_routing": "内部元工具（错域重路由），单核架构下无错域概念，不应暴露给模型",
}

WRITE_VERBS = (
    "create", "update", "delete", "save", "set_", "add", "commit", "audit", "void",
    "close", "write", "post", "insert", "remove", "disable", "enable", "toggle",
    "submit", "approve", "reject", "import", "upload", "reset", "clear", "purge",
    "execute", "run_sql", "modify", "edit", "revoke", "cancel", "merge", "copy",
)


def is_write_call(name):
    n = str(name or "").lower()
    return any(v in n for v in WRITE_VERBS)


def _facade_exemptions():
    """参数豁免的单一事实来源在门面模块；测试只引用，不自己维护一份。"""
    try:
        from core.tools import v8_facade as _f
        return dict(getattr(_f, "PARAM_EXEMPTIONS", {}) or {})
    except Exception:  # noqa: BLE001
        return {}


EXEMPT_PARAMS = _facade_exemptions()


# ---------------------------------------------------------------------------
# 注册表 / 挂载面
# ---------------------------------------------------------------------------
def registry_map():
    toolsmod.ensure_loaded()
    return {s.name: s for s in toolsmod.REGISTRY.all_specs()}


def mounted_specs(text="", perm_ctx=None, omni_cfg=None):
    specs, _want, _doms = scmod.assemble_single_core_tools(
        text, perm_ctx=perm_ctx, omni_cfg=omni_cfg)
    return list(specs)


def permissive_omni_cfg():
    return {
        "enabled": True,
        "architecture": "single_core",
        "domains": list(ALL_DOMAINS),
        "write_levels": ["L1", "L2", "L3"],
        "allow_l3_admin": True,
        "allow_l3_without_auth": True,
        "max_tools_injected": 64,
    }


def admin_ctx():
    return permsmod.PermissionContext(login="admin", role="admin")


def perm_matrix():
    """权限矩阵：覆盖角色 × 行级限制 × 配置开关。"""
    base_cfg = permissive_omni_cfg()
    return [
        ("admin", admin_ctx(), base_cfg),
        ("member_plain", permsmod.PermissionContext(login="m1", role="member"), base_cfg),
        ("member_depot", permsmod.PermissionContext(
            login="m2", role="member", depot_flag=True, allowed_depots={1, 2}), base_cfg),
        ("member_customer", permsmod.PermissionContext(
            login="m3", role="member", customer_flag=True, allowed_customers={10}), base_cfg),
        ("member_both", permsmod.PermissionContext(
            login="m4", role="member", depot_flag=True, customer_flag=True,
            allowed_depots={1}, allowed_customers={10}), base_cfg),
        ("member_degraded", permsmod.PermissionContext(
            login="m5", role="member", degraded=True), base_cfg),
        ("noauth", permsmod.PermissionContext(login="__noauth__", role="member"), base_cfg),
        ("admin_no_l3", admin_ctx(), dict(base_cfg, allow_l3_admin=False)),
        ("admin_no_l2", admin_ctx(), dict(base_cfg, write_levels=["L1"])),
        ("admin_no_writes", admin_ctx(), dict(base_cfg, write_levels=[], allow_l3_admin=False)),
        ("member_no_l3", permsmod.PermissionContext(login="m6", role="member"),
         dict(base_cfg, allow_l3_admin=False)),
    ]


# ---------------------------------------------------------------------------
# Schema 工具
# ---------------------------------------------------------------------------
def props_of(spec):
    return dict((spec.args_schema or {}).get("properties") or {})


def required_of(spec):
    return list((spec.args_schema or {}).get("required") or [])


def selector_of(spec):
    """返回 (选择器属性名, enum 列表)；没有枚举选择器时返回 (None, [])。"""
    props = props_of(spec)
    for name in SELECTOR_NAMES:
        p = props.get(name)
        if isinstance(p, dict) and p.get("enum"):
            return name, list(p["enum"])
    for name, p in props.items():
        if isinstance(p, dict) and p.get("enum"):
            return name, list(p["enum"])
    return None, []


def sample_value(prop, rng=None):
    """按 JSON Schema 生成一个类型正确的样本值（不依赖具体业务）。"""
    rng = rng or random.Random(0)
    if not isinstance(prop, dict):
        return "x"
    if prop.get("enum"):
        return prop["enum"][0]
    t = prop.get("type")
    if isinstance(t, list):
        t = t[0] if t else "string"
    if t == "integer":
        return 7
    if t == "number":
        return 7.5
    if t == "boolean":
        return True
    if t == "array":
        item = prop.get("items") or {}
        return [sample_value(item, rng)] if isinstance(item, dict) else []
    if t == "object":
        # 尽量把 required 子字段填上，避免目标 schema 的 items[].name 之类必填卡住
        out = {}
        sub = prop.get("properties") or {}
        for k in (prop.get("required") or []):
            if k in sub:
                out[k] = sample_value(sub[k], rng)
        return out
    return "样本值"


def build_args(spec, selector_value=None, rng=None, skip=()):
    """用每个属性的样本值构造一次调用参数。"""
    props = props_of(spec)
    sel_name, _ = selector_of(spec)
    args = {}
    for k, p in props.items():
        if k in skip or k == sel_name:
            continue
        args[k] = sample_value(p, rng)
    if sel_name and selector_value is not None:
        args[sel_name] = selector_value
    return args


# ---------------------------------------------------------------------------
# 间谍注册表：行为探测门面派发
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def spy_registry():
    """把所有注册表 handler 换成间谍，返回调用记录列表。"""
    reg = registry_map()
    originals = {n: sp.handler for n, sp in reg.items()}
    calls = []

    def make(nm):
        def spy(args, ctx):
            payload = dict(args or {})
            calls.append({"tool": nm, "args": payload})
            return {"ok": True, "spy": nm, "echo": payload}
        return spy

    for n, sp in reg.items():
        sp.handler = make(n)
    try:
        yield calls
    finally:
        for n, h in originals.items():
            reg[n].handler = h


@contextlib.contextmanager
def patched_omni_cfg(cfg=None):
    """临时替换全局 omni_config()（门面派发时读的是它，而不是调用方传入的 cfg）。"""
    orig = cfgmod.omni_config
    cfgmod.omni_config = lambda *a, **k: dict(cfg or permissive_omni_cfg())
    try:
        yield
    finally:
        cfgmod.omni_config = orig


class Flex(object):
    """万能占位对象：既能当 dict/list/str 用，又不会抛异常。"""

    def __init__(self, depth=0):
        self._depth = depth

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def __bool__(self):
        return False

    def __getitem__(self, k):
        return Flex(self._depth + 1)

    def __contains__(self, k):
        return False

    def __str__(self):
        return ""

    def __repr__(self):
        return "Flex()"

    def get(self, k, default=None):
        return default

    def keys(self):
        return []

    def items(self):
        return []

    def values(self):
        return []

    def __eq__(self, other):
        return isinstance(other, Flex)

    def __hash__(self):
        return 0


class RecordingERP(object):
    """记录所有被调用的 ERP 方法；写操作由调用名判定。"""

    def __init__(self):
        self.calls = []
        self.accessed = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        self.accessed.append(name)

        def f(*a, **kw):
            self.calls.append({"name": name, "args": a, "kwargs": kw})
            return Flex()
        return f

    def mutating_calls(self):
        return [c for c in self.calls if is_write_call(c["name"])]


def make_ctx(perm_ctx=None, erp=None, **kw):
    return toolsmod.ToolContext(
        erp=erp if erp is not None else RecordingERP(),
        on_event=kw.pop("on_event", lambda e: None),
        perm_ctx=perm_ctx,
        **kw
    )


@contextlib.contextmanager
def sandbox_external(omni_cfg=None, user="tester", data_dir=None, erp=None,
                     allow_llm=False):
    """把所有外部依赖换成记录型替身：ERP 客户端、只读 SQL、LLM、当前用户、数据目录。

    用途：在不触网、不写 ERP、不调模型的前提下，行为级判定「只读工具是否真的只读」。
    """
    from core import dbread as dbmod
    from core import erp as erpmod
    from core import llm as llmmod

    erp_obj = erp if erp is not None else RecordingERP()
    undo = []

    def patch(obj, name, value):
        undo.append((obj, name, getattr(obj, name, None)))
        setattr(obj, name, value)

    patch(erpmod, "get_client", lambda *a, **k: erp_obj)
    for nm in dir(dbmod):
        if nm.startswith("_"):
            continue
        val = getattr(dbmod, nm, None)
        if callable(val) and not isinstance(val, type):
            patch(dbmod, nm, (lambda n: (lambda *a, **k: {}))(nm))

    def _no_llm(*a, **k):
        raise RuntimeError("invariant tests: LLM disabled")

    if not allow_llm:
        patch(llmmod, "_chat", _no_llm)
        patch(llmmod, "_chat_with_tools", _no_llm)

    patch(cfgmod, "current_username", lambda: user)
    patch(cfgmod, "current_request_user", lambda: user)
    patch(cfgmod, "omni_config", lambda *a, **k: dict(omni_cfg or permissive_omni_cfg()))
    tmp = data_dir or tempfile.mkdtemp(prefix="t2s-inv-")
    patch(cfgmod, "data_dir", lambda: tmp)
    try:
        yield {"erp": erp_obj, "data_dir": tmp, "user": user}
    finally:
        for obj, name, old in reversed(undo):
            setattr(obj, name, old)


#: 只读工具允许触碰的「索引产物」（建索引不算语义写）
INDEX_ARTIFACTS = {
    "session_index.db", "session_index.db-journal", "session_index.db-wal",
    "session_index.db-shm",
}


@contextlib.contextmanager
def temp_data_dir():
    """临时数据目录（记忆/会话/审计等落盘状态全部隔离，绝不碰真实 app/data）。"""
    orig = cfgmod.data_dir
    tmp = tempfile.mkdtemp(prefix="t2s-inv-")
    cfgmod.data_dir = lambda: tmp
    try:
        yield tmp
    finally:
        cfgmod.data_dir = orig


def file_digests(path):
    out = {}
    if not os.path.isdir(path):
        return out
    for base, _dirs, files in os.walk(path):
        for fn in files:
            full = os.path.join(base, fn)
            rel = os.path.relpath(full, path)
            try:
                with open(full, "rb") as f:
                    out[rel] = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                out[rel] = "<unreadable>"
    return out


def tree_digest(path):
    """目录内容指纹（相对路径 + 内容 sha256）。"""
    h = hashlib.sha256()
    for rel, dig in sorted(file_digests(path).items()):
        h.update(rel.encode("utf-8", "replace"))
        h.update(dig.encode("ascii"))
    return h.hexdigest()


def semantic_changes(before, after, allow=INDEX_ARTIFACTS):
    """返回语义层面的文件变化（排除索引产物）。"""
    changed = []
    for rel in sorted(set(before) | set(after)):
        if os.path.basename(rel) in allow:
            continue
        if rel not in before:
            changed.append("新增文件 %s" % rel)
        elif rel not in after:
            changed.append("删除文件 %s" % rel)
        elif before[rel] != after[rel]:
            changed.append("修改文件 %s" % rel)
    return changed


# ---------------------------------------------------------------------------
# 行为探测门面派发（两阶段）
# ---------------------------------------------------------------------------
def discover_dispatch(spec, perm_ctx=None, omni_cfg=None, rng=None):
    """枚举门面工具的选择器取值，返回 {selector: {target, args, forwarded, result, routed}}。

    不读任何私有映射表；只观察「模型发这个 action 时，哪个底层 handler 被调用、带了什么参数」。
    两阶段：若首轮样本参数被「目标 schema 严格校验」拒绝（错误信封里带 tool），
    则按该目标 schema 补齐必填参数再试一次，以便拿到真实转发内容。
    """
    sel_name, enum = selector_of(spec)
    reg = registry_map()
    out = {}

    def _call(args, calls):
        calls.clear()
        try:
            return spec.handler(dict(args), make_ctx(perm_ctx=perm_ctx))
        except Exception as e:  # noqa: BLE001
            return {"__raised__": "%s: %s" % (type(e).__name__, e)}

    def _target_of(res, calls):
        if calls:
            return calls[0]["tool"]
        if isinstance(res, tuple) and res and isinstance(res[0], dict):
            d0 = res[0]
            if d0.get("error_code") in ("SCHEMA_VALIDATION_ERROR", "PERMISSION_DENIED"):
                return d0.get("tool")
        return None

    with spy_registry() as calls, patched_omni_cfg(omni_cfg or permissive_omni_cfg()):
        for val in (enum or [None]):
            args = build_args(spec, selector_value=val, rng=rng)
            res = _call(args, calls)
            target = _target_of(res, calls)
            routed = bool(calls)
            if target and not routed:
                tsp = reg.get(target)
                if tsp is not None:
                    # 第二阶段：完全按目标 schema 造样本（保证通过严格校验），
                    # 这样 D1 才能比较「调用方传入」与「实际转发」是否逐字一致。
                    args2 = {k: sample_value(p, rng) for k, p in props_of(tsp).items()}
                    if sel_name and val is not None:
                        args2[sel_name] = val      # 门面先 pop 选择器，样本必须带上
                    res = _call(args2, calls)
                    routed = bool(calls)
                    args = args2
            out[val] = {
                "args": args,
                "calls": list(calls),
                "target": target,
                "routed": routed or target is not None,
                "forwarded": dict(calls[0]["args"]) if calls else {},
                "result": res,
            }
    return out


# ---------------------------------------------------------------------------
# 与实现无关的 token 估算
# ---------------------------------------------------------------------------
def payload_text(obj, limit=None):
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if limit is not None and len(s) > limit:
        return s[:limit] + "…"
    return s


def utf8_len(obj):
    return len(payload_text(obj).encode("utf-8")) if not isinstance(obj, str) \
        else len(obj.encode("utf-8"))


#: 校准依据：对 13 个旧门面工具 payload（6486 bytes）实测 o200k=1605 tok、cl100k=1584 tok，
#: 即 0.2475 tok/byte；取 0.35 tok/byte（+40% 余量）作为与实现无关的保守上界。
TOKENS_PER_BYTE_UPPER = 0.35
TOKENS_PER_BYTE_LOWER = 0.18


def upper_bound_tokens(obj):
    """与实现无关的保守 token 上界（0.35 tok/byte + 16）。仅用于「无真实分词器时」的回归护栏。"""
    return int(utf8_len(obj) * TOKENS_PER_BYTE_UPPER) + 16


def lower_bound_tokens(obj):
    return int(utf8_len(obj) * TOKENS_PER_BYTE_LOWER)


def real_tokens(obj, encoding="o200k_base"):
    """用真实 BPE 分词器计数；不可用时返回 None（调用方必须如实标记「未验证」）。"""
    text = obj if isinstance(obj, str) else payload_text(obj)
    try:
        import tiktoken  # type: ignore
        return len(tiktoken.get_encoding(encoding).encode(text))
    except Exception:  # noqa: BLE001
        pass
    venv_py = "/tmp/v8-tok-venv/bin/python"
    if os.path.isfile(venv_py):
        try:
            import subprocess
            code = (
                "import sys,json,tiktoken;"
                "t=sys.stdin.read();"
                "print(len(tiktoken.get_encoding(%r).encode(t)))" % encoding
            )
            out = subprocess.run([venv_py, "-c", code], input=text, capture_output=True,
                                 text=True, timeout=60)
            if out.returncode == 0 and out.stdout.strip().isdigit():
                return int(out.stdout.strip())
        except Exception:  # noqa: BLE001
            pass
    return None


def openai_tools_payload(specs):
    return [
        {
            "type": "function",
            "function": {
                "name": sp.name,
                "description": sp.desc,
                "parameters": sp.compact_args_schema(),
            },
        }
        for sp in specs
    ]


def rng_for(name):
    """确定性随机源：同一测试名永远同一序列。"""
    return random.Random(int(hashlib.sha256(name.encode("utf-8")).hexdigest()[:12], 16))


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def fmt(obj, limit=600):
    try:
        s = payload_text(obj)
    except Exception:  # noqa: BLE001
        s = repr(obj)
    return s if len(s) <= limit else s[:limit] + "…"


def jtype(prop):
    if not isinstance(prop, dict):
        return None
    t = prop.get("type")
    if isinstance(t, list):
        return tuple(t)
    return t
