#!/usr/bin/env python3
"""登录鉴权 + 用户级模型档案。纯标准库。

设计（为什么不用自建密码库、也不用 JWT 库）：
- 账号体系直接联动 ERP：登录时服务端把账号密码转发给 jshERP /user/login 校验
  （MD5 在服务端做，密码不落盘、不进日志）。ERP 返回 ismanager/tenantId，
  角色判定不用自己造；tenantId 必须与服务账号同租户，防止登到别的租户实例。
- 会话令牌复用写入闸门（gate.py）的 HMAC 无状态机制：base64(payload).sig，
  默认 30 天过期，服务重启不失效；payload 只含登录名/显示名/角色/过期时间。
- 管理员 = ERP ismanager=1，或 T2S_ADMINS 名单（逗号分隔登录名）兜底；
  其余登录者一律 member。
- 用户级模型档案：每个登录者可配自己的档案（密钥存 data/user_profiles.json，
  0600，不出仓库），请求线程内 config.active_profile() 自动回退：
  我的档案 → 共享档案。成员永远看不到共享档案的 base_url / key。

被拒的登录不写审计（避免密码进日志），只返回统一错误文案。
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request

from . import config as cfgmod
from .gate import _hmac_key

DEFAULT_TTL_DAYS = 30

_pf_lock = threading.Lock()


# --------------------------------------------------------------------------
# ERP 登录校验（联动账号体系）
# --------------------------------------------------------------------------
def _erp_base():
    return (cfgmod.load().get("erp", {}).get("base")
            or "http://localhost:9999/jshERP-boot").rstrip("/")


def erp_login(login_name, password):
    """用 ERP 校验账号密码。返回 (user_dict, "") 或 (None, 错误文案)。

    user_dict 含 id/loginName/username/ismanager/tenantId（密码字段丢弃）。
    """
    if not login_name or not password:
        return None, "请输入账号和密码"
    pwd = hashlib.md5(str(password).encode()).hexdigest()
    body = json.dumps({"loginName": str(login_name).strip(), "password": pwd}).encode()
    req = urllib.request.Request(
        _erp_base() + "/user/login", body,
        {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            j = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return None, "ERP 登录失败（HTTP %d）" % e.code
    except Exception as e:
        return None, "连不上 ERP：%s" % str(e)[:100]
    if not (j.get("code") == 200 and isinstance(j.get("data"), dict)):
        # 统一文案，不区分「账号不存在/密码错误」，避免帮猜号
        return None, "账号或密码不对"
    d = j["data"]
    u = d.get("user") or {}
    if not isinstance(u, dict) or not u.get("loginName"):
        # jshERP 实测：密码错误/账号不存在也回 HTTP 200 + code=200，错误信号只在
        # data.msgTip（"user password error" / "user is not exist"）——不认 msgTip
        # 会把一切凭据被拒说成「ERP 返回异常」。走到这里说明 code=200 但没有合法
        # user：msgTip 非空 = ERP 明确拒绝（统一文案不帮猜号）；空 = 怪形态才算异常。
        if str(d.get("msgTip") or "").strip():
            return None, "账号或密码不对"
        return None, "ERP 返回异常，请稍后再试"
    # 租户绑定：只认与服务账号同租户的账号（防止登进同机其他租户实例）
    # 服务账号本身的登录响应可以确认服务租户；其余账号必须由
    # _service_tenant_id() 从服务账号会话读取——读不到一律 fail-closed 拒绝。
    _remember_service_login_tenant(u.get("loginName"), u.get("tenantId"))
    try:
        my_tenant = _service_tenant_id()
    except Exception as e:
        return None, "无法确认服务租户（%s），已拒绝登录" % str(e)[:80]
    if my_tenant is None or str(my_tenant).strip() == "":
        return None, "无法确认服务租户（ERP 租户信息不可用），已拒绝登录"
    try:
        my_tenant = int(my_tenant)
        user_tenant = int(u.get("tenantId"))
    except (TypeError, ValueError):
        return None, "无法确认账号所属租户，已拒绝登录"
    if user_tenant != my_tenant:
        return None, "账号或密码不对"
    u.pop("password", None)
    return u, ""


_SVC_TENANT = {"_v": None}
_SVC_TENANT_LOCK = threading.Lock()
_KNOWN_SERVICE_TENANT = {"v": None}


def _configured_service_login():
    try:
        return str((cfgmod.load().get("erp") or {}).get("user") or "").strip()
    except Exception:
        return ""


def _remember_service_login_tenant(login_name, tenant_id):
    """记录服务账号自身登录时 ERP 返回的租户（仅用于绕过测试/瞬时故障下的
    服务账号自校；其他账号绝不使用该缓存）。"""
    if str(login_name or "").strip() != _configured_service_login():
        return
    try:
        if tenant_id is not None and str(tenant_id).strip() != "":
            _KNOWN_SERVICE_TENANT["v"] = int(tenant_id)
    except (TypeError, ValueError):
        pass


def invalidate_service_tenant():
    """ERP 连接配置变更后清空服务租户缓存，避免旧租户绑定继续生效。"""
    with _SVC_TENANT_LOCK:
        _SVC_TENANT["_v"] = None
        _KNOWN_SERVICE_TENANT["v"] = None


def _service_tenant_id():
    """服务账号的 tenantId（进程内缓存）：登录校验的租户绑定基准。

    返回 None = 无法确认服务租户（调用方必须 fail-closed 拒绝登录）。
    """
    with _SVC_TENANT_LOCK:
        if _SVC_TENANT["_v"] is not None:
            return _SVC_TENANT["_v"]
        try:
            from . import erp as erpmod
            cl = erpmod.get_client()
            info = cl._req("/user/getUserSession")
            v = ((info or {}).get("data", {}).get("user") or {}).get("tenantId")
            if v is not None and str(v).strip() != "":
                _SVC_TENANT["_v"] = int(v)
                _KNOWN_SERVICE_TENANT["v"] = _SVC_TENANT["_v"]
                return _SVC_TENANT["_v"]
        except Exception:
            pass
        if _KNOWN_SERVICE_TENANT["v"] is not None:
            return _KNOWN_SERVICE_TENANT["v"]
        return None


# --------------------------------------------------------------------------
# 角色判定
# --------------------------------------------------------------------------
def admins():
    """T2S_ADMINS 名单（逗号分隔登录名），环境变量优先。"""
    raw = cfgmod.env("T2S_ADMINS", "")
    return {x.strip() for x in str(raw).split(",") if x.strip()}


_ROLE_MAP_TS = [0.0, None]   # [上次拉取时间, {loginName: roleName}]（进程内缓存）
_ROLE_MAP_LOCK = threading.Lock()
_ROLE_MAP_FAIL_AT = [0.0]    # ERP 不可用时的负缓存时间（避免每个会话重试打满超时）
_ROLE_MAP_KEY = [None]       # ERP client 身份；切换配置/测试桩后自动失效缓存
_USER_STATUS = {"at": 0.0, "map": None}   # 与 role_map 同源拉取：loginName -> enabled


def _row_enabled(row):
    """jshERP /user/list 行 → 是否启用（status: 0 启用 / 2 禁用）。"""
    if not isinstance(row, dict):
        return True
    for k in ("deleteFlag", "delete_flag"):
        v = str(row.get(k) or "").strip().lower()
        if v in ("1", "true"):
            return False
    if "enabled" in row and row.get("enabled") not in (None, ""):
        v = row.get("enabled")
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() not in ("0", "false", "no", "off", "disabled")
    if "status" in row and row.get("status") not in (None, ""):
        v = str(row.get("status")).strip().lower()
        if v in ("2", "banned", "disabled", "false", "no", "off"):
            return False
        if v in ("0", "1", "normal", "enabled", "true", "ok"):
            return True
        return False
    return True


_ROLE_MAP_REFRESHING = [False]   # 后台刷新进行中（避免并发请求重复起线程）
_ROLE_MAP_FETCH_LOCK = threading.Lock()   # 串行化 ERP 拉取；读缓存的请求不碰这把锁


def _fetch_role_map():
    """拉 ERP /user/list → (loginName→roleName, loginName→enabled)。无锁，失败抛异常。"""
    from . import erp as erpmod
    rows = erpmod.get_client().list("/user/list", page_size=500)
    m, sm = {}, {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        login = str(r.get("loginName") or "")
        if not login:
            continue
        m[login] = str(r.get("roleName") or "")
        sm[login] = _row_enabled(r)
    return m, sm


def _store_role_map(m, sm):
    with _ROLE_MAP_LOCK:
        now = time.time()
        _ROLE_MAP_TS[0], _ROLE_MAP_TS[1] = now, m
        _USER_STATUS["at"], _USER_STATUS["map"] = now, sm
        _ROLE_MAP_FAIL_AT[0] = 0.0


def _refresh_role_map_bg():
    """后台刷新：请求路径不再同步等 ERP（ERP 慢/挂时不能让全站请求跟着卡）。"""
    try:
        with _ROLE_MAP_FETCH_LOCK:
            m, sm = _fetch_role_map()
        _store_role_map(m, sm)
    except Exception:
        with _ROLE_MAP_LOCK:
            _ROLE_MAP_FAIL_AT[0] = time.time()
    finally:
        with _ROLE_MAP_LOCK:
            _ROLE_MAP_REFRESHING[0] = False


def role_map(max_age=60, force=False):
    """loginName → roleName 映射（服务账号查 /user/list，进程内缓存 60s）。

    为什么不用登录响应里的 ismanager：实测 jshERP 给租户内所有用户都写
    ismanager=1（admin 与 test1 无差别），该字段没有区分度——用它判定导致
    test1 拿到管理员会话（失败案例 C11）。roleName 才是 ERP 侧的真实角色。

    缓存过期后**不让请求同步等 ERP**：有旧值就立刻返回旧值并起后台线程刷新
    （陈旧度上限 = max_age + 一次拉取耗时）；只有冷启动、显式失效或 force
    （登录时取最新角色）才同步拉一次。
    """
    try:
        from . import erp as erpmod
        map_key = (id(getattr(erpmod, "get_client", None)),
                   id(getattr(erpmod, "_client", None)))
    except Exception:
        erpmod = None
        map_key = None
    with _ROLE_MAP_LOCK:
        now = time.time()
        if map_key is not None and _ROLE_MAP_KEY[0] != map_key:
            _ROLE_MAP_TS[0], _ROLE_MAP_TS[1] = 0.0, None
            _USER_STATUS["at"], _USER_STATUS["map"] = 0.0, None
            _ROLE_MAP_FAIL_AT[0] = 0.0
            _ROLE_MAP_KEY[0] = map_key
        cached = _ROLE_MAP_TS[1]
        if not force:
            if cached is not None and now - _ROLE_MAP_TS[0] < max_age:
                return cached
            if cached is None and _ROLE_MAP_FAIL_AT[0] and now - _ROLE_MAP_FAIL_AT[0] < 10:
                return {}
            if cached is not None:
                if not _ROLE_MAP_REFRESHING[0]:
                    _ROLE_MAP_REFRESHING[0] = True
                    try:
                        threading.Thread(target=_refresh_role_map_bg, daemon=True).start()
                    except Exception:
                        _ROLE_MAP_REFRESHING[0] = False
                return cached
    # 冷启动 / 显式失效 / force：同步拉一次（拉取期间不持有读锁，缓存命中者不受影响）
    try:
        with _ROLE_MAP_FETCH_LOCK:
            m, sm = _fetch_role_map()
        _store_role_map(m, sm)
    except Exception:
        with _ROLE_MAP_LOCK:
            _ROLE_MAP_FAIL_AT[0] = time.time()
            return _ROLE_MAP_TS[1] or {}   # ERP 抖动时用旧缓存；从未拿到过则空
    with _ROLE_MAP_LOCK:
        return _ROLE_MAP_TS[1] or {}


def _user_enabled(login_name):
    """登录名当前是否启用（未知/缓存未拉取时返回 True，不误伤离线场景）。"""
    login = str(login_name or "")
    with _ROLE_MAP_LOCK:
        m = _USER_STATUS["map"]
        if isinstance(m, dict) and login in m:
            return bool(m[login])
    return True


def is_user_enabled(login_name):
    """公开别名：供请求复核/测试替换 ERP 启用状态查询。"""
    return _user_enabled(login_name)


def decide_role(login_name, role_name=None):
    """admin：T2S_ADMINS 名单，或 ERP 角色名含「管理员」；其余一律 member。

    role_name 缺省时查 role_map；查不到（ERP 不可用且无缓存）按 member 处理——
    宁可降权也不提权，admin 还有静态口令后备通道。
    """
    login_name = str(login_name or "")
    if login_name in admins():
        return "admin"
    if role_name is None:
        role_name = role_map().get(login_name, "")
    if "管理员" in str(role_name):
        return "admin"
    return "member"


def invalidate_role_map():
    with _ROLE_MAP_LOCK:
        _ROLE_MAP_TS[0], _ROLE_MAP_TS[1] = 0.0, None
        _ROLE_MAP_FAIL_AT[0] = 0.0
        _ROLE_MAP_KEY[0] = None
        _USER_STATUS["at"], _USER_STATUS["map"] = 0.0, None


# --------------------------------------------------------------------------
# 会话令牌（HMAC 无状态，复用 gate 的签名密钥）
# --------------------------------------------------------------------------
# 吊销机制：令牌 payload 带 ep（该登录名当前的吊销代数）。登出或管理员踢人
# 时把代数 +1（落盘 data/session_epoch.json），所有旧令牌的 ep 小于当前代数
# → verify_session 直接拒绝。无状态签名因此获得「被动吊销」能力，
# 且不需要在服务端保存每一枚令牌。
_epoch_lock = threading.Lock()
_epoch_cache = {"at": 0.0, "data": {}}


def _epoch_path():
    # 不缓存路径：单测与多租户部署会切换 data_dir
    return os.path.join(cfgmod.data_dir(), "session_epoch.json")


def _epochs():
    now = time.time()
    if now - _epoch_cache["at"] < 1.0:
        return _epoch_cache["data"]
    try:
        with open(_epoch_path(), encoding="utf-8") as f:
            d = json.load(f)
        data = d if isinstance(d, dict) else {}
    except Exception:
        data = {}
    _epoch_cache.update({"at": now, "data": data})
    return data


def _epoch(login_name):
    try:
        return int(_epochs().get(str(login_name or "")) or 0)
    except (TypeError, ValueError):
        return 0


def bump_epoch(login_name):
    """吊销某登录名的全部会话：代数 +1 并落盘。返回新代数（0 表示参数为空）。"""
    login = str(login_name or "").strip()
    if not login:
        return 0
    with _epoch_lock:
        data = dict(_epochs())
        try:
            cur = int(data.get(login) or 0)
        except (TypeError, ValueError):
            cur = 0
        data[login] = cur + 1
        os.makedirs(cfgmod.data_dir(), exist_ok=True)
        tmp = _epoch_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _epoch_path())
        _epoch_cache.update({"at": time.time(), "data": data})
        return data[login]


def issue_session(login_name, username, role, uid=None, ttl_days=None):
    days = ttl_days
    if days is None:
        try:
            days = float(cfgmod.env("T2S_SESSION_TTL_DAYS", DEFAULT_TTL_DAYS))
        except ValueError:
            days = DEFAULT_TTL_DAYS
    payload = {"v": 2, "u": str(login_name), "n": str(username or login_name),
               "r": role if role in ("admin", "member") else "member",
               "e": int(time.time() + days * 86400),
               "ep": _epoch(login_name)}
    if uid:
        payload["uid"] = int(uid)   # ERP 侧 userId：录单时用于 ERP 操作日志归因
    body = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode().rstrip("=")
    sig = hmac.new(_hmac_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return body + "." + sig


def _recheck_session_identity(login, token_role):
    """请求时复核 ERP 侧当前角色与启用状态。

    返回当前有效角色（'admin'/'member'），被停用返回 None。
    ERP 不可用且无缓存时保留令牌角色（离线/降级可用性）；一旦 role_map
    拉到该登录名的记录，角色/禁用状态以 ERP 实时目录为准。
    """
    login = str(login or "")
    try:
        roles = role_map()
    except Exception:
        roles = {}
    raw = roles.get(login) if isinstance(roles, dict) else None
    if isinstance(raw, dict):
        role_name = str(raw.get("role") or raw.get("roleName") or "")
        enabled = raw.get("enabled")
        if enabled is None:
            enabled = is_user_enabled(login)
    else:
        role_name = raw if raw is not None else None
        enabled = is_user_enabled(login)
    if enabled is False:
        return None
    if raw is not None:
        try:
            return decide_role(login, role_name or "")
        except Exception:
            return "member"
    if login in admins():
        return "admin"
    return "admin" if token_role == "admin" else "member"


def verify_session(token):
    """校验会话令牌。有效返回 payload {u, n, r, e, uid?, ep?}，否则 None（不消费，可重复用）。

    除签名/过期/吊销代数外，还会按 TTL 缓存复核 ERP 角色与启用状态：
    被降权账号返回新角色，被停用账号直接失效。
    """
    token = (token or "").strip()
    if not token or "." not in token:
        return None
    try:
        body, sig = token.split(".", 1)
        expect = hmac.new(_hmac_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expect):
            return None
        pad = "=" * (-len(body) % 4)
        p = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
    except Exception:
        return None
    if int(p.get("e") or 0) < time.time():
        return None
    if p.get("v") != 2:   # 令牌版本：角色判定逻辑变更时 +1，旧令牌整体失效
        return None
    if p.get("r") not in ("admin", "member") or not p.get("u"):
        return None
    if int(p.get("ep") or 0) < _epoch(p.get("u")):
        return None       # 已登出 / 被管理员踢下线
    try:
        eff_role = _recheck_session_identity(p.get("u"), p.get("r"))
    except Exception:
        eff_role = None
    if eff_role not in ("admin", "member"):
        return None       # ERP 侧已停用 / 删除：会话立即失效
    if eff_role != p.get("r"):
        p = dict(p)
        p["r"] = eff_role
    return p


# ---- 登录防爆破：同账号连错 N 次锁一段时间（进程内，重启即清，够用且零依赖） ----
_FAIL_MAX = 5
_FAIL_LOCK_SECONDS = 60
_fails = {}          # {login: [fail_count, lock_until_ts]}
_fails_lock = threading.Lock()


def _login_throttled(login_name):
    with _fails_lock:
        rec = _fails.get(str(login_name))
        if rec and rec[1] > time.time():
            return int(rec[1] - time.time()) + 1
    return 0


def _login_fail(login_name):
    with _fails_lock:
        rec = _fails.setdefault(str(login_name), [0, 0.0])
        rec[0] += 1
        if rec[0] >= _FAIL_MAX:
            rec[1] = time.time() + _FAIL_LOCK_SECONDS
            rec[0] = 0


def _login_ok(login_name):
    with _fails_lock:
        _fails.pop(str(login_name), None)


# —— 按客户端 IP 的横向撞库限制（多账号轮试）——
_CLIENT_FAIL_MAX = 20
_CLIENT_LOCK_SECONDS = 300
_client_fails = {}
_client_lock = threading.Lock()


def _client_throttled(client_key):
    key = str(client_key or "").strip()
    if not key:
        return 0
    with _client_lock:
        rec = _client_fails.get(key)
        if rec and rec[1] > time.time():
            return int(rec[1] - time.time()) + 1
    return 0


def _client_fail(client_key):
    key = str(client_key or "").strip()
    if not key:
        return
    with _client_lock:
        rec = _client_fails.setdefault(key, [0, 0.0])
        rec[0] += 1
        if rec[0] >= _CLIENT_FAIL_MAX:
            rec[1] = time.time() + _CLIENT_LOCK_SECONDS
            rec[0] = 0


def _client_ok(client_key):
    key = str(client_key or "").strip()
    if not key:
        return
    with _client_lock:
        _client_fails.pop(key, None)


def login_and_issue(login_name, password, client_key=None):
    """完整登录流：限速 → ERP 校验 → 角色 → 签发会话。返回 {ok, ...}。"""
    login_name = str(login_name or "").strip()
    wait = _login_throttled(login_name) or _client_throttled(client_key)
    if wait:
        return {"ok": False, "message": "失败次数过多，请 %d 秒后再试" % wait}
    u, err = erp_login(login_name, password)
    if err:
        _login_fail(login_name)
        _client_fail(client_key)
        return {"ok": False, "message": err}
    _login_ok(login_name)
    _client_ok(client_key)
    # 登录是低频且安全关键路径：角色按 ERP 实时目录取，不吃 60s 缓存
    # （请求路径的复核走后台刷新，见 role_map；这里要的是「此刻」的角色）。
    try:
        fresh_role = role_map(force=True).get(str(u.get("loginName") or ""), None)
    except Exception:
        fresh_role = None
    role = decide_role(u.get("loginName"), fresh_role)
    token = issue_session(u.get("loginName"), u.get("username"), role, uid=u.get("id"))
    return {"ok": True, "token": token, "role": role,
            "login": u.get("loginName"), "username": u.get("username") or u.get("loginName")}


# ---- 静态口令防爆破：同来源 IP 连错 N 次锁一段时间 ----
_STATIC_FAIL_MAX = 5
_STATIC_LOCK_SECONDS = 60
_static_fails = {}   # {client_key: [fail_count, lock_until_ts]}
_static_lock = threading.Lock()


def static_pass_throttled(client_key="local"):
    key = str(client_key or "local")
    with _static_lock:
        rec = _static_fails.get(key)
        if rec and rec[1] > time.time():
            return int(rec[1] - time.time()) + 1
    return 0


def static_pass_check(given, client_key="local"):
    """静态口令校验（带失败限速）。返回 (ok, wait_seconds)。"""
    key = str(client_key or "local")
    wait = static_pass_throttled(key)
    if wait:
        return False, wait
    if cfgmod.check_pass(given):
        with _static_lock:
            _static_fails.pop(key, None)
        return True, 0
    with _static_lock:
        rec = _static_fails.setdefault(key, [0, 0.0])
        rec[0] += 1
        if rec[0] >= _STATIC_FAIL_MAX:
            rec[1] = time.time() + _STATIC_LOCK_SECONDS
            rec[0] = 0
    return False, 0


# --------------------------------------------------------------------------
# 用户级模型档案（data/user_profiles.json，0600）
# 结构：{login: {"profiles": {key: {...}}, "active": key}}
# --------------------------------------------------------------------------
def _pf_path():
    return os.path.join(cfgmod.data_dir(), "user_profiles.json")


def _pf_load():
    try:
        with open(_pf_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _pf_save(d):
    tmp = _pf_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, _pf_path())
    try:
        os.chmod(_pf_path(), 0o600)
    except OSError:
        pass


def _norm_prof(key, profile, old=None):
    """用户档案的字段规范化（与共享档案 upsert 同口径）。"""
    old = old or {}
    api_key = profile.get("api_key") or ""
    if not api_key or "****" in api_key:   # 空 / 前端回传的脱敏串 → 不修改
        api_key = old.get("api_key") or ""
    prof = {
        "name": profile.get("name") or key,
        "base_url": (profile.get("base_url") or "").rstrip("/"),
        "api_key": api_key,
        "model": profile.get("model") or "",
        "temperature": profile.get("temperature", 0),
    }
    for opt in ("merge_system", "insecure", "extra_headers"):
        if opt in old:
            prof[opt] = old[opt]
        elif profile.get(opt):
            prof[opt] = profile[opt]
    # vision：视觉能力位（与共享档案同口径）
    if "vision" in profile:
        prof["vision"] = bool(profile["vision"])
    elif "vision" in old:
        prof["vision"] = old["vision"]
    # reasoning_effort / extra_body 在「我的模型」表单里可编辑：本次提交携带该键
    # 即以本次为准（空值=清除），未携带（旧客户端）才从旧档案继承
    if "reasoning_effort" in profile:
        prof["reasoning_effort"] = str(profile.get("reasoning_effort") or "").strip()
    elif "reasoning_effort" in old:
        prof["reasoning_effort"] = old["reasoning_effort"]
    if isinstance(profile.get("extra_body"), dict):
        eb = {k: v for k, v in profile["extra_body"].items() if v is not None}
        if eb:
            prof["extra_body"] = eb
        else:
            prof.pop("extra_body", None)
    elif isinstance(old.get("extra_body"), dict):
        prof["extra_body"] = old["extra_body"]
    return prof


def user_profiles(login):
    """某用户的全部档案 + 激活键。返回 ({profiles: {...}, active: key})。"""
    d = _pf_load().get(str(login)) or {}
    return {"profiles": d.get("profiles") or {}, "active": d.get("active") or ""}


def save_user_profile(login, key, profile):
    key = _pf_key(key)
    if not key:
        return False, "档案名无效"
    with _pf_lock:
        d = _pf_load()
        rec = d.setdefault(str(login), {"profiles": {}, "active": ""})
        rec["profiles"][key] = _norm_prof(key, profile, rec["profiles"].get(key))
        if not rec.get("active"):
            rec["active"] = key
        _pf_save(d)
    return True, ""


def delete_user_profile(login, key):
    with _pf_lock:
        d = _pf_load()
        rec = d.get(str(login))
        if not rec or key not in rec.get("profiles", {}):
            return False, "没有这个档案"
        rec["profiles"].pop(key, None)
        if rec.get("active") == key:
            rec["active"] = next(iter(rec["profiles"]), "")
        _pf_save(d)
    return True, ""


def set_user_active(login, key):
    with _pf_lock:
        d = _pf_load()
        rec = d.get(str(login))
        if not rec or key not in rec.get("profiles", {}):
            return False
        rec["active"] = key
        _pf_save(d)
        return True


def user_active_profile(login):
    """该用户当前生效的私有档案；没有则 None（调用方回退共享档案）。"""
    rec = user_profiles(login)
    prof = (rec.get("profiles") or {}).get(rec.get("active") or "")
    if prof and prof.get("base_url") and prof.get("model"):
        return dict(prof, key=rec["active"])
    return None


def mask_key(k):
    k = k or ""
    if not k:
        return ""
    return (k[:5] + "****" + k[-4:]) if len(k) > 12 else "******"


def masked_user_profiles(login):
    """给前端的用户档案副本（key 脱敏，带 has_key）。"""
    rec = user_profiles(login)
    out = {}
    for k, p in (rec.get("profiles") or {}).items():
        q = dict(p)
        q["api_key"] = mask_key(p.get("api_key"))
        q["has_key"] = bool(p.get("api_key"))
        out[k] = q
    return {"profiles": out, "active": rec.get("active") or ""}


def _pf_key(raw):
    """档案键规范化：小写 + 仅 ASCII 字母数字与 -_（中文等替换为 -）。"""
    import re as _re
    k = _re.sub(r"[^a-z0-9\-_]", "-", str(raw or "").strip().lower())
    k = _re.sub(r"-{2,}", "-", k).strip("-")
    return k[:40]
