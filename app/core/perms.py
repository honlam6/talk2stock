#!/usr/bin/env python3
"""jshERP 权限映射与动作/工具准入校验（纯标准库）。

映射来源：
- jsh_user_business（/userBusiness/getBasicData）：
  UserRole -> RoleFunctions（含 btnStr） / UserDepot / UserCustomer
- jsh_system_config（/systemConfig/getCurrentInfo）：
  depotFlag / customerFlag 数据权限开关

安全原则：
- L4 永久禁止（任何角色不可开放）；
- 未配置角色或 ERP 不可达时，成员按最小权限降级（仅 L0 只读 + L1 起草），禁止 L2/L3；
- L3（删除/作废/高危批量）仅 admin 角色允许。
"""
import json
import re
import threading
import time

from . import config as cfgmod

VALID_RISKS = ("L0", "L1", "L2", "L3")
FORBIDDEN_RISK = "L4"

# jshERP 按钮权限码语义
BTN_EDIT = "1"       # 新增 / 修改 / 启停
BTN_AUDIT = "2"      # 审核
BTN_UNAUDIT = "7"    # 反审核
BTN_EXPORT = "3"     # 导出 / 打印

ACTION_BTN_REQUIRED = {
    "bill.create": BTN_EDIT, "bill.update": BTN_EDIT,
    "finance.create": BTN_EDIT, "finance.update": BTN_EDIT,
    "master.create": BTN_EDIT, "master.update": BTN_EDIT, "master.toggle": BTN_EDIT,
    "bill.audit": BTN_AUDIT, "finance.audit": BTN_AUDIT, "order.close": BTN_AUDIT,
    "bill.unaudit": BTN_UNAUDIT, "finance.unaudit": BTN_UNAUDIT,
    "bill.void": BTN_EDIT, "finance.void": BTN_EDIT,   # 另外还要求 admin（L3）
}

# T3⑤：受限成员禁止暴露的自由 SQL 工具
FREE_SQL_TOOLS = ("sql_query", "db_schema")

_LOCK = threading.Lock()
_CACHE = {}   # cache_key -> (ts, PermissionContext)
_CACHE_TTL = 15.0   # T3：读缓存 15s（权限回收后最长 15s 生效；L2/L3 提交走 force=True 实时鉴权）

# --------------------------------------------------------------------------
# T3①：基于 jsh_function.url（UNIQUE INDEX）的动态菜单域映射（ADR-28）
# --------------------------------------------------------------------------
# 兜底映射（jsh_erp.sql 默认菜单）；运行时优先用 /function/list 动态覆盖，
# 避免硬编码 funId 在 jshERP 版本/菜单定制后静默失效。
DEFAULT_FUNCTION_URLS = {
    1: "/system", 13: "/system/role", 14: "/system/user", 15: "/system/log",
    16: "/system/function", 18: "/system/tenant", 21: "/material",
    22: "/material/material_category", 23: "/material/material", 24: "/systemA",
    25: "/system/vendor", 26: "/system/depot", 31: "/system/person", 32: "/bill",
    33: "/bill/purchase_in", 38: "/billB", 40: "/bill/allocation_out",
    41: "/bill/sale_out", 44: "/financial", 59: "/report/in_out_stock_report",
    194: "/system/in_out_item", 195: "/system/account", 197: "/financial/item_in",
    198: "/report", 199: "/bill/purchase_back", 200: "/bill/sale_back",
    201: "/bill/other_in", 202: "/bill/other_out", 203: "/financial/item_out",
    204: "/financial/money_in", 205: "/financial/money_out", 206: "/financial/giro",
    207: "/report/account_report", 208: "/report/buy_in_report",
    209: "/report/sale_out_report", 210: "/bill/retail_out", 211: "/bill/retail_back",
    212: "/financial/advance_in", 217: "/system/customer", 218: "/system/member",
    220: "/system/unit", 225: "/billC", 226: "/report/in_detail",
    227: "/report/out_detail", 228: "/report/in_material_count",
    229: "/report/out_material_count", 232: "/bill/assemble", 233: "/bill/disassemble",
    234: "/system/system_config", 235: "/report/customer_account",
    236: "/material/material_property", 237: "/report/vendor_account", 239: "/billD",
    241: "/bill/purchase_order", 242: "/bill/sale_order", 243: "/system/organization",
    244: "/report/stock_warning_report", 245: "/system/plugin",
    246: "/report/material_stock", 247: "/material/material_attribute",
    248: "/report/allocation_detail", 258: "/system/platform_config",
    259: "/report/retail_out_report", 260: "/system/dict", 261: "/bill/purchase_apply",
}

# URL 前缀 → 业务域（顺序敏感：先具体后宽泛）
_URL_DOMAIN_RULES = (
    ("/bill/purchase_", "purchase"),
    ("/bill/sale_", "sales"),
    ("/bill/retail_", "sales"),
    ("/bill/allocation_", "inventory"),
    ("/bill/assemble", "inventory"),
    ("/bill/disassemble", "inventory"),
    ("/bill/other_", "inventory"),
    ("/bill/stock_", "inventory"),
    ("/financial", "finance"),
    ("/material", "master"),
    ("/system/vendor", "master"),
    ("/system/customer", "master"),
    ("/system/member", "master"),
    ("/system/depot", "master"),
    ("/system/account", "master"),
    ("/system/person", "master"),
    ("/system/in_out_item", "master"),
    ("/system/unit", "master"),
    ("/report", "report"),
    ("/system", "system"),
)

# 具备菜单按钮权限的域（其余域回落全局 btn_codes，兼容旧行为）
MENU_DOMAINS = ("purchase", "sales", "inventory", "finance", "master")

# biz / sub_type / 单号前缀 → 菜单域（用于动作级精确验权）
BIZ_DOMAIN = {
    "purchase_apply": "purchase", "purchase_order": "purchase",
    "purchase_in": "purchase", "purchase_return": "purchase",
    "sale_order": "sales", "sale_out": "sales", "sale_return": "sales",
    "retail_out": "sales", "retail_back": "sales",
    "other_in": "inventory", "other_out": "inventory",
    "allocation_out": "inventory", "assemble": "inventory",
    "disassemble": "inventory", "stocktake": "inventory",
}
SUBTYPE_DOMAIN = {
    "采购": "purchase", "采购订单": "purchase", "采购退货": "purchase", "请购单": "purchase",
    "销售": "sales", "销售订单": "sales", "销售退货": "sales",
    "零售": "sales", "零售退货": "sales",
    "调拨": "inventory", "组装单": "inventory", "拆卸单": "inventory",
    "其它": "inventory", "盘点录入": "inventory", "盘点复盘": "inventory",
    "收款": "finance", "付款": "finance", "收入": "finance",
    "支出": "finance", "转账": "finance", "收预付款": "finance",
}
NUMBER_PREFIX_DOMAIN = {
    "QGD": "purchase", "CGDD": "purchase", "CGRK": "purchase", "CGTH": "purchase",
    "XSDD": "sales", "XSCK": "sales", "XSTH": "sales", "LSCK": "sales", "LSTH": "sales",
    "QTRK": "inventory", "QTCK": "inventory", "DBCK": "inventory",
    "ZZD": "inventory", "CXD": "inventory", "PDLR": "inventory", "PDFP": "inventory",
    "SK": "finance", "FK": "finance", "SR": "finance", "ZC": "finance",
    "ZZ": "finance", "SYF": "finance",
}

_FUN_CACHE = {"at": 0.0, "map": None}
_FUN_TTL = 300.0


def domain_of_url(url):
    """按 jsh_function.url 前缀确定性归口业务域；无法识别返回空串。"""
    u = str(url or "").strip().lower()
    if not u:
        return ""
    for prefix, dom in _URL_DOMAIN_RULES:
        if u.startswith(prefix):
            return dom
    return ""


def _domain_of_number(number):
    n = str(number or "").strip().upper()
    if not n:
        return ""
    for prefix in sorted(NUMBER_PREFIX_DOMAIN, key=len, reverse=True):
        if n.startswith(prefix):
            return NUMBER_PREFIX_DOMAIN[prefix]
    return ""


def action_menu_domain(action_draft):
    """推导动作所属的菜单域（用于跨菜单域按钮越权拦截）。

    优先级：kind 前缀 → payload/target 的 biz / sub_type → 单号前缀 → 草稿 domain。
    无法确定时返回空串（调用方回落全局 btn_codes，保持 v5 行为）。
    """
    a = action_draft if isinstance(action_draft, dict) else {}
    kind = str(a.get("kind") or "")
    if kind.startswith("finance."):
        return "finance"
    if kind.startswith("master."):
        return "master"
    payload = a.get("payload") if isinstance(a.get("payload"), dict) else {}
    target = a.get("target") if isinstance(a.get("target"), dict) else {}
    before = a.get("before") if isinstance(a.get("before"), dict) else {}
    for src in (payload, target):
        biz = str(src.get("biz") or "").strip()
        if biz in BIZ_DOMAIN:
            return BIZ_DOMAIN[biz]
        st = str(src.get("sub_type") or src.get("subType") or "").strip()
        if st in SUBTYPE_DOMAIN:
            return SUBTYPE_DOMAIN[st]
    numbers = []
    for src in (payload, target, before):
        if not isinstance(src, dict):
            continue
        for key in ("number", "numbers", "bill_no", "billNo"):
            v = src.get(key)
            if isinstance(v, (list, tuple)):
                numbers.extend(str(x) for x in v)
            elif v not in (None, ""):
                numbers.append(str(v))
    for num in numbers:
        dom = _domain_of_number(num)
        if dom:
            return dom
    dom = str(a.get("domain") or "")
    return dom if dom in MENU_DOMAINS else ""


def fetch_function_url_map(erp=None, force=False):
    """动态读取 jsh_function(id, url) → {funId: url}；失败回落 DEFAULT_FUNCTION_URLS。"""
    now = time.time()
    with _LOCK:
        if not force and _FUN_CACHE["map"] is not None and now - _FUN_CACHE["at"] < _FUN_TTL:
            return dict(_FUN_CACHE["map"])
    out = dict(DEFAULT_FUNCTION_URLS)
    rows = []
    if erp is not None and hasattr(erp, "_req"):
        try:
            j = erp._req("/function/list?currentPage=1&pageSize=500")
            data = (j or {}).get("data") if isinstance(j, dict) else None
            if isinstance(data, dict):
                rows = data.get("rows") or data.get("list") or []
            elif isinstance(data, list):
                rows = data
            elif isinstance(j, dict):
                rows = j.get("rows") or []
        except Exception:
            rows = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            fid = int(r.get("id"))
        except (TypeError, ValueError):
            continue
        url = str(r.get("url") or "").strip()
        if url:
            out[fid] = url
    with _LOCK:
        _FUN_CACHE["map"] = dict(out)
        _FUN_CACHE["at"] = now
    return out


def parse_bracket_ids(raw):
    """把 '[1][3][12]' 解析成 int 列表 [1, 3, 12]。"""
    out = []
    for m in re.findall(r"\[(\d+)\]", str(raw or "")):
        try:
            out.append(int(m))
        except ValueError:
            pass
    return out


def _parse_btn_str(raw):
    """解析 RoleFunctions 返回的 btnStr（JSON 数组或逗号串）→ set[str]。"""
    out = set()
    if not raw:
        return out
    if isinstance(raw, list):
        items = raw
    else:
        s = str(raw).strip()
        if s.startswith("["):
            try:
                items = json.loads(s)
            except Exception:
                items = []
        else:
            for tok in re.split(r"[,\s]+", s):
                if tok:
                    out.add(tok)
            return out
    for it in items:
        if isinstance(it, dict):
            bs = str(it.get("btnStr") or "")
            for tok in re.split(r"[,\s]+", bs.strip()):
                if tok:
                    out.add(tok)
        elif it not in (None, ""):
            out.add(str(it))
    return out


def _parse_btn_by_fun(raw):
    """解析 RoleFunctions 的 btnStr → ({funId: set[str]}, set[str] 无 funId 的按钮)。"""
    by_fun = {}
    loose = set()
    if not raw:
        return by_fun, loose
    items = raw if isinstance(raw, list) else None
    if items is None:
        s = str(raw).strip()
        if not s.startswith("["):
            for tok in re.split(r"[,\s]+", s):
                if tok:
                    loose.add(tok)
            return by_fun, loose
        try:
            items = json.loads(s)
        except Exception:
            items = []
    for it in items or []:
        if isinstance(it, dict):
            codes = {t for t in re.split(r"[,\s]+", str(it.get("btnStr") or "").strip()) if t}
            fid = it.get("funId")
            try:
                fid = int(fid)
            except (TypeError, ValueError):
                fid = None
            if fid is None:
                loose |= codes
            elif codes:
                by_fun.setdefault(fid, set()).update(codes)
        elif it not in (None, ""):
            loose.add(str(it))
    return by_fun, loose


class PermissionContext(object):
    """当前请求用户的有效 ERP 权限视图。"""

    def __init__(self, login="", role="member", uid=None, role_ids=None,
                 allowed_depots=None, allowed_customers=None, btn_codes=None,
                 depot_flag=False, customer_flag=False, degraded=False,
                 btn_by_fun=None, fun_urls=None):
        self.login = str(login or "")
        self.role = "admin" if role == "admin" else "member"
        self.uid = uid
        self.role_ids = list(role_ids or [])
        # None 表示未限制（不启用数据权限或管理员）；list/set 表示白名单 ID
        self.allowed_depots = set(allowed_depots) if allowed_depots is not None else None
        self.allowed_customers = set(allowed_customers) if allowed_customers is not None else None
        self.btn_codes = set(btn_codes or [])
        self.depot_flag = bool(depot_flag)
        self.customer_flag = bool(customer_flag)
        self.degraded = bool(degraded)
        # T3①：funId 级按钮权限 + 菜单域归属（无 funId 的旧 mock 时保持为空 → 回落 btn_codes）
        self.btn_by_fun = {int(k): set(v) for k, v in (btn_by_fun or {}).items()}
        self.fun_urls = dict(fun_urls or {})
        self.domain_btn_codes = {}
        self.unmapped_btn_codes = set()
        for fid, codes in self.btn_by_fun.items():
            dom = domain_of_url(self.fun_urls.get(fid, ""))
            if dom:
                self.domain_btn_codes.setdefault(dom, set()).update(codes)
            else:
                self.unmapped_btn_codes.update(codes)

    @property
    def restricted(self):
        """是否受仓库/客户行级数据权限限制（非管理员且开关开启且白名单存在）。"""
        if self.is_admin:
            return False
        return bool((self.depot_flag and self.allowed_depots is not None)
                    or (self.customer_flag and self.allowed_customers is not None))

    @property
    def depot_restricted(self):
        return (not self.is_admin) and self.depot_flag and self.allowed_depots is not None

    @property
    def customer_restricted(self):
        return (not self.is_admin) and self.customer_flag and self.allowed_customers is not None

    @property
    def is_admin(self):
        return self.role == "admin"

    def can_depot(self, depot_id):
        if self.is_admin or not self.depot_flag or self.allowed_depots is None:
            return True
        try:
            return int(depot_id) in self.allowed_depots
        except (TypeError, ValueError):
            return False

    def can_customer(self, organ_id):
        if self.is_admin or not self.customer_flag or self.allowed_customers is None:
            return True
        try:
            return int(organ_id) in self.allowed_customers
        except (TypeError, ValueError):
            return False

    def has_btn(self, code, domain=None):
        """按钮权限校验；domain 非空且存在 funId 级数据时按菜单域精确验权（ADR-28）。"""
        if self.is_admin:
            return True
        if not code:
            return True
        if self.degraded or not self.btn_codes:
            # 成员未显式配置按钮权限时，仅放行 L0/L1，不放行审核/反审核/删除
            return False
        if domain and self.btn_by_fun:
            # 精确域验权：只能使用该菜单域的按钮；无法归属菜单的按钮保持 v5 行为
            dom_codes = self.domain_btn_codes.get(str(domain)) or set()
            return str(code) in dom_codes or str(code) in self.unmapped_btn_codes
        return str(code) in self.btn_codes

    def to_dict(self):
        return {
            "login": self.login,
            "role": self.role,
            "uid": self.uid,
            "role_ids": list(self.role_ids),
            "depot_flag": self.depot_flag,
            "customer_flag": self.customer_flag,
            "allowed_depots": sorted(self.allowed_depots) if self.allowed_depots is not None else None,
            "allowed_customers": sorted(self.allowed_customers) if self.allowed_customers is not None else None,
            "btn_codes": sorted(self.btn_codes),
            "btn_by_fun": {str(k): sorted(v) for k, v in sorted(self.btn_by_fun.items())},
            "domain_btn_codes": {k: sorted(v) for k, v in sorted(self.domain_btn_codes.items())},
            "unmapped_btn_codes": sorted(self.unmapped_btn_codes),
            "degraded": self.degraded,
        }


def _fetch_basic_data(erp, key_id, ub_type):
    if erp is None or not hasattr(erp, "_req"):
        return None
    try:
        j = erp._req(f"/userBusiness/getBasicData?KeyId={key_id}&Type={ub_type}")
        if isinstance(j, dict) and j.get("code") == 200:
            rows = j.get("data")
            if isinstance(rows, dict) and isinstance(rows.get("userBusinessList"), list):
                return rows["userBusinessList"]
            if isinstance(rows, list):
                return rows
            if isinstance(rows, dict):
                return [rows]
    except Exception:
        pass
    return None


def _fetch_sys_flags(erp):
    if erp is None or not hasattr(erp, "_req"):
        return False, False
    try:
        j = erp._req("/systemConfig/getCurrentInfo")
        d = (j or {}).get("data") or {}
        if isinstance(d, dict):
            return (
                str(d.get("depotFlag") or "0") == "1",
                str(d.get("customerFlag") or "0") == "1",
            )
    except Exception:
        pass
    return False, False


def resolve_permissions(erp=None, login=None, uid=None, role=None, force=False):
    """解析当前用户权限上下文；默认使用 ContextVar 请求用户信息。"""
    if login is None:
        login = cfgmod.current_request_user() or ""
    if uid is None:
        uid = cfgmod.current_erp_uid()
    if role is None:
        role = cfgmod.current_role() or ("admin" if not login else "member")
    if role == "admin":
        eff_login = login if login else "__noauth__"
        return PermissionContext(login=eff_login, role="admin", uid=uid)

    cache_key = (str(login), str(uid or ""), str(role))
    now = time.time()
    if not force:
        with _LOCK:
            hit = _CACHE.get(cache_key)
            if hit and now - hit[0] < _CACHE_TTL:
                return hit[1]

    if not uid or erp is None:
        ctx = PermissionContext(login=login, role="member", uid=uid, degraded=True)
        with _LOCK:
            _CACHE[cache_key] = (now, ctx)
        return ctx

    depot_flag, customer_flag = _fetch_sys_flags(erp)
    role_rows = _fetch_basic_data(erp, uid, "UserRole")
    if role_rows is None:
        ctx = PermissionContext(login=login, role="member", uid=uid,
                                depot_flag=depot_flag, customer_flag=customer_flag,
                                degraded=True)
        with _LOCK:
            _CACHE[cache_key] = (now, ctx)
        return ctx

    role_ids = []
    for r in role_rows:
        role_ids.extend(parse_bracket_ids(r.get("value")))

    btn_codes = set()
    btn_by_fun = {}
    for rid in role_ids:
        rf_rows = _fetch_basic_data(erp, rid, "RoleFunctions") or []
        for r in rf_rows:
            raw_btn = r.get("btnStr") or r.get("btn_str")
            btn_codes |= _parse_btn_str(raw_btn)
            by_fun, loose = _parse_btn_by_fun(raw_btn)
            for fid, codes in by_fun.items():
                btn_by_fun.setdefault(fid, set()).update(codes)
            if loose:
                # 无 funId 的按钮：记入未归属集合（has_btn 回落 v5 行为）
                btn_by_fun.setdefault(-1, set()).update(loose)
    fun_urls = fetch_function_url_map(erp) if btn_by_fun else {}

    allowed_depots = None
    if depot_flag:
        dep_rows = _fetch_basic_data(erp, uid, "UserDepot") or []
        dids = []
        for r in dep_rows:
            dids.extend(parse_bracket_ids(r.get("value")))
        allowed_depots = set(dids)

    allowed_customers = None
    if customer_flag:
        cus_rows = _fetch_basic_data(erp, uid, "UserCustomer") or []
        cids = []
        for r in cus_rows:
            cids.extend(parse_bracket_ids(r.get("value")))
        allowed_customers = set(cids)

    ctx = PermissionContext(
        login=login,
        role="member",
        uid=uid,
        role_ids=role_ids,
        allowed_depots=allowed_depots,
        allowed_customers=allowed_customers,
        btn_codes=btn_codes,
        depot_flag=depot_flag,
        customer_flag=customer_flag,
        degraded=not bool(role_ids),
        btn_by_fun={k: v for k, v in btn_by_fun.items() if k != -1},
        fun_urls=fun_urls,
    )
    if -1 in btn_by_fun:
        ctx.unmapped_btn_codes |= btn_by_fun[-1]
    with _LOCK:
        _CACHE[cache_key] = (now, ctx)
    return ctx


def invalidate_permissions():
    """清空权限读缓存与菜单域映射缓存（登录/登出/管理员改角色配置时调用）。"""
    with _LOCK:
        _CACHE.clear()
        _FUN_CACHE["map"] = None
        _FUN_CACHE["at"] = 0.0


def _effective_ctx(perm_ctx):
    if perm_ctx is not None:
        return perm_ctx
    if cfgmod.current_request_user():
        return PermissionContext(role=cfgmod.current_role())
    # 无认证的单机模式：可以做 L1/L2，但不是"认证过的管理员"
    return PermissionContext(role="admin", login="__noauth__")


def check_tool_allowed(spec, perm_ctx=None, omni_cfg=None):
    """判定工具是否允许对当前用户暴露。返回 (allowed: bool, reason: str)。"""
    cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
    risk = str(getattr(spec, "risk", "L0") or "L0").upper()
    if risk == FORBIDDEN_RISK or risk not in VALID_RISKS:
        return False, "L4 高危能力禁止暴露给 Agent"

    domains = cfg.get("domains") or []
    domain = getattr(spec, "domain", "core")
    if domains and domain not in domains and domain != "core":
        return False, f"业务域 {domain} 未开启"

    if risk != "L0":
        levels = {str(x).upper() for x in (cfg.get("write_levels") or [])}
        if risk == "L3" and cfg.get("allow_l3_admin"):
            levels.add("L3")
        if risk not in levels:
            return False, f"当前配置未启用 {risk} 写入等级"

    ctx = _effective_ctx(perm_ctx)
    if risk == "L3" and not ctx.is_admin:
        return False, "L3 高危操作仅管理员可用"
    if risk == "L3" and (ctx.login == "__noauth__" and not cfg.get("allow_l3_without_auth")):
        return False, "L3 高危操作要求已登录的管理员（当前为免登录模式）"
    if risk == "L2" and not ctx.is_admin and ctx.degraded:
        return False, "当前用户未配置细粒度变更权限，不允许 L2 变更"

    # T3⑤：受仓库/客户数据权限限制的成员禁止自由 SQL 与表结构探查
    if getattr(spec, "name", "") in FREE_SQL_TOOLS and not ctx.is_admin \
            and (ctx.depot_flag or ctx.customer_flag):
        return False, "当前账号受仓库/客户数据权限限制，禁止使用自由 SQL 与表结构探查"

    req_perm = getattr(spec, "permission", "") or ""
    if req_perm and not ctx.is_admin:
        # permission 格式可为 "btn:2" 或 "admin"
        if req_perm == "admin":
            return False, "该操作仅管理员可用"
        if req_perm.startswith("btn:"):
            code = req_perm.split(":", 1)[1]
            dom = str(getattr(spec, "domain", "") or "")
            if not ctx.has_btn(code, domain=dom if dom in MENU_DOMAINS else None):
                return False, f"缺少 jshERP 按钮权限（{req_perm}）"
    return True, ""


def check_action_allowed(action_draft, perm_ctx=None, omni_cfg=None):
    """在 Gate 签发或提交前，校验当前用户是否有权执行该 ActionDraft。"""
    cfg = omni_cfg if omni_cfg is not None else cfgmod.omni_config()
    risk = str((action_draft or {}).get("risk") or "L1").upper()
    if risk == FORBIDDEN_RISK or risk not in VALID_RISKS:
        return False, "L4 操作永久禁止"

    if risk != "L0":
        levels = {str(x).upper() for x in (cfg.get("write_levels") or [])}
        if risk == "L3" and cfg.get("allow_l3_admin"):
            levels.add("L3")
        if risk not in levels:
            return False, f"当前系统开关未开放 {risk} 写操作"

    ctx = _effective_ctx(perm_ctx)
    if risk == "L3" and not ctx.is_admin:
        return False, "L3 高危操作仅限管理员执行"
    if risk == "L3" and (ctx.login == "__noauth__" and not cfg.get("allow_l3_without_auth")):
        return False, "L3 高危操作要求已登录的管理员（当前为免登录模式）"
    if risk == "L2" and not ctx.is_admin and ctx.degraded:
        return False, "当前成员权限不足，无法执行 L2 变更操作"

    kind = str((action_draft or {}).get("kind") or "")
    need = ACTION_BTN_REQUIRED.get(kind)
    if need is None:
        return False, f"未登记权限映射的操作类型：{kind}"
    menu_domain = action_menu_domain(action_draft)
    if risk != "L1" and not ctx.has_btn(need, domain=menu_domain or None):
        dom_note = f"（{menu_domain} 域）" if menu_domain else ""
        return False, f"当前账号缺少该操作所需的 jshERP 功能权限（按钮 {need}）{dom_note}"

    target = (action_draft or {}).get("target") or {}
    if target.get("depot_id") and not ctx.can_depot(target["depot_id"]):
        return False, f"无权操作仓库 ID {target['depot_id']}"
    if target.get("organ_id") and not ctx.can_customer(target["organ_id"]):
        return False, f"无权操作往来单位 ID {target['organ_id']}"
    return True, ""


# --------------------------------------------------------------------------
# T3③：L0 只读 SQL 行级数据权限 3 个精确维度构造器（严格对齐 jsh_erp.sql 表结构）
# --------------------------------------------------------------------------
def _in_list(ids):
    vals = sorted({int(x) for x in (ids or [])})
    return "(" + ",".join(str(v) for v in vals) + ")"


def sql_depot_item_clause(perm_ctx, item_alias="di", include_another=False):
    """明细行仓库维度过滤（jsh_depot_item.depot_id；调拨含 another_depot_id）。

    返回以 " AND " 开头的 SQL 片段；不受限返回空串；白名单为空返回 " AND 1=0"。
    """
    ctx = _effective_ctx(perm_ctx)
    if ctx.is_admin or not ctx.depot_flag or ctx.allowed_depots is None:
        return ""
    if not ctx.allowed_depots:
        return " AND 1=0"
    ids = _in_list(ctx.allowed_depots)
    if include_another:
        return (" AND {a}.depot_id IN {ids}"
                " AND ({a}.another_depot_id IS NULL OR {a}.another_depot_id IN {ids})"
                ).format(a=item_alias, ids=ids)
    return " AND {a}.depot_id IN {ids}".format(a=item_alias, ids=ids)


def sql_depot_head_clause(perm_ctx, head_alias="h"):
    """表头维度仓库过滤（jsh_depot_head 无 depot_id，用 EXISTS 子查询约束明细行）。"""
    ctx = _effective_ctx(perm_ctx)
    if ctx.is_admin or not ctx.depot_flag or ctx.allowed_depots is None:
        return ""
    if not ctx.allowed_depots:
        return " AND 1=0"
    ids = _in_list(ctx.allowed_depots)
    return (" AND EXISTS (SELECT 1 FROM jsh_depot_item _di WHERE _di.header_id={h}.id"
            " AND IFNULL(_di.delete_flag,'0')!='1' AND _di.depot_id IN {ids})"
            ).format(h=head_alias, ids=ids)


def sql_customer_clause(perm_ctx, organ_col, kind_expr, mode="depot_head"):
    """客户维度过滤（严格只约束客户，绝不误杀供应商/采购单）。

    mode: "supplier"（jsh_supplier.type）/ "depot_head"（单据 sub_type）/
          "account_head"（财务单 type）。
    """
    ctx = _effective_ctx(perm_ctx)
    if ctx.is_admin or not ctx.customer_flag or ctx.allowed_customers is None:
        return ""
    if not ctx.allowed_customers:
        return " AND 1=0"
    ids = _in_list(ctx.allowed_customers)
    if mode == "supplier":
        return " AND ({k} != '客户' OR {c} IN {ids})".format(k=kind_expr, c=organ_col, ids=ids)
    if mode == "account_head":
        return (" AND ({k} NOT IN ('收款','收入','收预付款') OR {c} IN {ids})"
                ).format(k=kind_expr, c=organ_col, ids=ids)
    return (" AND ({k} NOT IN ('销售','销售订单','销售退货','零售','零售退货') OR {c} IN {ids})"
            ).format(k=kind_expr, c=organ_col, ids=ids)


# --------------------------------------------------------------------------
# T3④：REST 旁路行级数据权限双层过滤（erp.py 共享后台会话，后台不会替前端过滤）
# --------------------------------------------------------------------------
def check_rest_params(perm_ctx, depot_id=None, organ_id=None, is_customer=False):
    """请求前参数钳制：显式查询无权仓库/客户时直接拒绝。返回 (ok, reason)。"""
    ctx = _effective_ctx(perm_ctx)
    if ctx.is_admin:
        return True, ""
    if depot_id not in (None, "") and not ctx.can_depot(depot_id):
        return False, "无权查询该仓库数据"
    if organ_id not in (None, "") and is_customer and not ctx.can_customer(organ_id):
        return False, "无权查询该客户数据"
    return True, ""


def filter_rest_rows(rows, perm_ctx, depot_key="depotId", organ_key="organId", customer_only=False):
    """返回后行级过滤：逐行按仓库/客户白名单裁剪。

    - 不受限（管理员/未开启数据权限）→ 原样返回；
    - 行缺少对应维度键 → fail-closed 丢弃（无法证明归属即不可见）；
    - customer_only=True 或 depot_key/organ_key 传空 → 跳过对应维度。
    """
    ctx = _effective_ctx(perm_ctx)
    out = list(rows or [])
    if ctx.is_admin:
        return out
    use_depot = bool(depot_key) and not customer_only and ctx.depot_flag and ctx.allowed_depots is not None
    use_organ = bool(organ_key) and ctx.customer_flag and ctx.allowed_customers is not None
    if not use_depot and not use_organ:
        return out
    kept = []
    for r in out:
        if not isinstance(r, dict):
            continue
        if use_depot:
            dv = r.get(depot_key)
            if dv in (None, "") or not ctx.can_depot(dv):
                continue
        if use_organ:
            ov = r.get(organ_key)
            if ov in (None, "") or not ctx.can_customer(ov):
                continue
        kept.append(r)
    return kept


def rest_aggregate_denied(perm_ctx, what=""):
    """聚合型 REST 接口无法按行拆分权限范围时，受限成员直接拒绝（spec §6.2b）。"""
    ctx = _effective_ctx(perm_ctx)
    if ctx.is_admin or not (ctx.depot_flag or ctx.customer_flag):
        return ""
    return ("当前账号受仓库/客户数据权限限制，无法查看全量汇总"
            + (f"（{what}）" if what else "")
            + "；请改用已授权范围的明细工具或联系管理员。")
