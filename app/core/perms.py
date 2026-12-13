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

_LOCK = threading.Lock()
_CACHE = {}   # cache_key -> (ts, PermissionContext)
_CACHE_TTL = 60.0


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


class PermissionContext(object):
    """当前请求用户的有效 ERP 权限视图。"""

    def __init__(self, login="", role="member", uid=None, role_ids=None,
                 allowed_depots=None, allowed_customers=None, btn_codes=None,
                 depot_flag=False, customer_flag=False, degraded=False):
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

    def has_btn(self, code):
        if self.is_admin:
            return True
        if not code:
            return True
        if self.degraded or not self.btn_codes:
            # 成员未显式配置按钮权限时，仅放行 L0/L1，不放行审核/反审核/删除
            return False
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
    for rid in role_ids:
        rf_rows = _fetch_basic_data(erp, rid, "RoleFunctions") or []
        for r in rf_rows:
            btn_codes |= _parse_btn_str(r.get("btnStr") or r.get("btn_str"))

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
    )
    with _LOCK:
        _CACHE[cache_key] = (now, ctx)
    return ctx


def invalidate_permissions():
    with _LOCK:
        _CACHE.clear()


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

    req_perm = getattr(spec, "permission", "") or ""
    if req_perm and not ctx.is_admin:
        # permission 格式可为 "btn:2" 或 "admin"
        if req_perm == "admin":
            return False, "该操作仅管理员可用"
        if req_perm.startswith("btn:") and not ctx.has_btn(req_perm.split(":", 1)[1]):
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
    if risk != "L1" and not ctx.has_btn(need):
        return False, f"当前账号缺少该操作所需的 jshERP 功能权限（按钮 {need}）"

    target = (action_draft or {}).get("target") or {}
    if target.get("depot_id") and not ctx.can_depot(target["depot_id"]):
        return False, f"无权操作仓库 ID {target['depot_id']}"
    if target.get("organ_id") and not ctx.can_customer(target["organ_id"]):
        return False, f"无权操作往来单位 ID {target['organ_id']}"
    return True, ""
