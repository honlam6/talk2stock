#!/usr/bin/env python3
"""统一配置：ERP 连接 + 多 LLM 模型档案 + 演示口令。纯标准库。

配置来源优先级（后者覆盖前者）：
  1. DEFAULTS（本文件内）
  2. config.json（app/ 目录，**不放密钥**）
  3. 环境变量 / app/.env 文件

密钥一律不进 config.json：
  - ERP 密码   ← T2S_ERP_PASS
  - LLM Key    ← T2S_KEY_<档案名大写>（如 T2S_KEY_WORKBUDDY）
  - 演示口令    ← T2S_DEMO_PASS

config.json 结构：
{
  "erp": {"base": "...", "user": "jsh", "pass": ""},
  "llm": {"active": "workbuddy",
          "profiles": {"workbuddy": {"name":"...","base_url":"...","api_key":"","model":"..."}}},
  "ui": {"default_depot_in": "原料仓", "default_depot_out": "成品仓", "default_account_id": 25}
}
"""
import contextvars
import json
import os
import threading

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
CONFIG_EXAMPLE_PATH = os.path.join(APP_DIR, "config.example.json")
ENV_PATH = os.path.join(APP_DIR, ".env")
#: 数据根目录。默认 app/data；设置 T2S_DATA_DIR 可整体改道（测试/多实例隔离用，
#: 保证测试绝不碰真实会话、记忆、审计与闸门状态）。
DATA_DIR = os.environ.get("T2S_DATA_DIR") or os.path.join(APP_DIR, "data")

# 进程级私密 umask：本进程创建的所有数据文件默认 0600、目录默认 0700
# （memory/oplog/usage/conversations 等不由本模块直接写的落盘方也一并覆盖）。
try:
    os.umask(0o077)
except Exception:
    pass


def _seed_config():
    """config.json 已不入库（含本机网关地址）。首次启动若缺失，从 config.example.json 复制一份，
    让克隆仓库的组员开箱即用；密钥继续走 app/.env。"""
    try:
        if os.path.exists(CONFIG_PATH) or not os.path.exists(CONFIG_EXAMPLE_PATH):
            return
        with open(CONFIG_EXAMPLE_PATH, "r", encoding="utf-8") as f:
            data = f.read()
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(data)
    except Exception:
        pass  # 没模板也能跑：load() 会用 DEFAULTS 兜底

_lock = threading.Lock()

DEFAULTS = {
    "erp": {
        "base": "http://localhost:9999/jshERP-boot",
        "user": "jsh",
        "pass": "",
    },
    "llm": {
        "active": "",
        "profiles": {},
        "agent_model": "",   # 问答 agent 决策专用模型（低延迟）；空 = 沿用档案模型
    },
    "ui": {
        "default_depot_in": "原料仓",
        "default_depot_out": "成品仓",
        "default_account_id": 25,
    },
    "procurement": {
        "days": 30,            # 销量统计窗口（天）
        "cover_days": 30,      # 到货后目标覆盖天数
        "lead_time_days": 7,   # 无历史采购记录时的采购周期（天）
    },
    "omni": {
        "enabled": False,
        "architecture": "single_core",   # "single_core" (v7 单核架构，默认) | "multi_agent" (v6 多域 DAG)
        "single_core_max_steps": 10,
        "single_core_lazy_tools": True,  # v7 单核延迟加载低频只读工具（高频核心常驻 + load_tools 按需扩展）
        "write_levels": ["L1"],
        "allow_l3_admin": False,
        "allow_l3_without_auth": False,
        "domains": [
            "core", "purchase", "sales", "retail", "inventory",
            "finance", "master", "report", "workflow", "system",
        ],
        "native_tools": "auto",      # "auto" | "on" | "off"
        "planner": "llm",            # "llm" | "keyword"
        "plan_confirm": False,
        "scheduler": False,
        "scheduler_jobs": [
            "low_stock_restock",
            "overdue_debt_reminder",
            "daily_brief",
            "monthly_reconcile",
        ],
        "max_tools_injected": 12,
        "l3_batch_threshold": 5,
        "webhooks": [],
        "max_wave_parallel": 6,      # WP-4 M4：DAG 波次并发上限（实测网关 1-12 稳定，硬上限 12）
        "max_request_tokens_single": 24000,   # 单域请求总 token 预算上限（Matrix B 实盘最优：规避 12k/18k 边界触发）
        "max_request_tokens_dag": 36000,      # 跨域 DAG 请求总 token 预算上限（含规划与各子步）
        "max_request_tokens_single_core": 120000,  # v7 单核全工具前缀缓存模式总 token 预算（37+ 只读工具多轮并发不误截断）
        "planner_reasoning_effort": "minimal",  # Matrix A 实盘最优：18/18 (100%) 且 P50 延迟降 41%
        "agent_reasoning_effort": "minimal",    # Matrix A 实盘最优：压缩无谓思考 token（30% vs 72%）
        "analytics_reasoning_effort": "medium", # 复杂自定义 SQL / 跨表分析单独给 medium 推理
        "planner_max_tokens": 0,              # 0 表示沿用默认(1200)并按推理强度自动保底
        "agent_max_tokens": 0,                # 0 表示沿用默认(2000)并按推理强度自动保底
        "wall_timeout_single_s": 60,          # 单域请求总墙钟截止时间（秒）
        "wall_timeout_dag_s": 120,            # 跨域 DAG 请求总墙钟截止时间（秒）
        "tool_timeout_s": 25,                 # 单工具调用超时隔离（秒）
        "tool_max_retries": 2,                # 只读工具瞬态故障最大重试次数（写工具永久为 0）
        "circuit_failure_threshold": 3,       # 单工具连续瞬态失败熔断阈值
        "circuit_reset_s": 30,                # 熔断器半开冷却时间（秒）
    },
}


# --------------------------------------------------------------------------
# 环境变量 / .env
# --------------------------------------------------------------------------
def _read_env_file(path=ENV_PATH):
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                out[k.strip()] = v
    except Exception:
        pass
    return out


_FILE_ENV = _read_env_file()


def _write_env_key(env_name, value):
    """把一条密钥写入 app/.env（保持其余行不变），并刷新内存缓存。

    config.json 永远不落密钥；页面里配置的 API Key 的持久化位置就是这里。
    """
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        lines = []
    out, found = [], False
    for ln in lines:
        if ln.strip().startswith(env_name + "="):
            out.append("%s=%s" % (env_name, value))
            found = True
        else:
            out.append(ln)
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.append("%s=%s" % (env_name, value))
    tmp = ENV_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out).rstrip("\n") + "\n")
    _try_chmod(tmp, 0o600)
    os.replace(tmp, ENV_PATH)
    _try_chmod(ENV_PATH, 0o600)
    _FILE_ENV[env_name] = value


def _remove_env_key(env_name):
    """从 app/.env 移除一条密钥（删除模型档案时）。"""
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return
    out = [ln for ln in lines if not ln.strip().startswith(env_name + "=")]
    if len(out) == len(lines):
        return
    tmp = ENV_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out).rstrip("\n") + "\n")
    _try_chmod(tmp, 0o600)
    os.replace(tmp, ENV_PATH)
    _try_chmod(ENV_PATH, 0o600)
    _FILE_ENV.pop(env_name, None)


def env(key, default=""):
    """环境变量优先，其次 app/.env，最后默认值。"""
    v = os.environ.get(key)
    if v is None or v == "":
        v = _FILE_ENV.get(key)
    return v if (v is not None and v != "") else default


def demo_password():
    """静态演示口令。未配置 T2S_DEMO_PASS 时返回空串=静态口令通道关闭（fail-closed），
    不再回落到人人皆知的默认值。"""
    return env("T2S_DEMO_PASS", "")


def require_auth():
    """是否要求鉴权。

    默认**开启**（fail-closed）：公网/局域网演示不再裸奔。
    本地开发在 .env 里显式写 T2S_REQUIRE_AUTH=0 关闭。
    """
    v = str(env("T2S_REQUIRE_AUTH", "")).strip().lower()
    if v == "":
        return True
    return v not in ("0", "false", "no", "off")


def check_pass(given):
    """校验访问口令（与 T2S_DEMO_PASS 比对，常量时间）。"""
    import hmac
    want = demo_password() or ""
    if not want:
        return False
    return hmac.compare_digest(str(given or ""), str(want))


_HARDENED_DIRS = set()


def _try_chmod(path, mode):
    """私密文件/目录权限收口；任何失败（只读卷/竞态删除）静默忽略。"""
    try:
        if os.path.islink(path):
            return
        os.chmod(path, int(mode))
    except OSError:
        pass


def secure_file(path, mode=0o600):
    """公开的写入后 chmod 助手（导出/审计/会话等落盘文件统一调它）。"""
    _try_chmod(path, mode)


def harden_permissions():
    """启动时安全加固：umask 077 + data/ 与 .env 统一 0700/0600。

    - umask 077 覆盖所有后续新建文件（memory/oplog/usage/conversations 等
      不在本模块内的写入方也自动拿到 0600/0700）；
    - 已有的历史文件在启动时遍历收口，避免升级前的 0644/0755 遗留。
    """
    try:
        os.umask(0o077)
    except Exception:
        pass
    _try_chmod(ENV_PATH, 0o600)
    root = os.path.abspath(DATA_DIR)
    if not os.path.isdir(root):
        return
    _try_chmod(root, 0o700)
    for cur, dirs, files in os.walk(root):
        _try_chmod(cur, 0o700)
        for d in dirs:
            p = os.path.join(cur, d)
            if os.path.isdir(p) and not os.path.islink(p):
                _try_chmod(p, 0o700)
        for fn in files:
            p = os.path.join(cur, fn)
            if os.path.isfile(p) and not os.path.islink(p):
                _try_chmod(p, 0o600)


def data_dir():
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    if DATA_DIR not in _HARDENED_DIRS:
        _try_chmod(DATA_DIR, 0o700)
        _HARDENED_DIRS.add(DATA_DIR)
    return DATA_DIR


# --------------------------------------------------------------------------
# 配置读写
# --------------------------------------------------------------------------
def _deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _apply_env(cfg):
    """把环境变量里的密钥覆盖进配置（不落盘）。

    档案的 base_url 也可用环境变量覆盖（T2S_BASE_<档案名大写>），
    这样公开仓库里的 config.json 只放占位地址，真实网关地址留在 .env。
    """
    erp = cfg.setdefault("erp", {})
    erp["base"] = env("T2S_ERP_BASE", erp.get("base") or DEFAULTS["erp"]["base"])
    erp["user"] = env("T2S_ERP_USER", erp.get("user") or DEFAULTS["erp"]["user"])
    erp["pass"] = env("T2S_ERP_PASS", erp.get("pass") or "")
    for key, prof in (cfg.get("llm", {}).get("profiles") or {}).items():
        if not isinstance(prof, dict):
            continue
        k = env("T2S_KEY_" + key.upper().replace("-", "_"), "")
        if k:
            prof["api_key"] = k
        b = env("T2S_BASE_" + key.upper().replace("-", "_"), "")
        if b:
            prof["base_url"] = b.rstrip("/")
    return cfg


def load():
    """读取配置，缺失字段用默认值补齐，再叠加环境变量密钥。"""
    _seed_config()
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    return _apply_env(_deep_merge(DEFAULTS, raw))


def save(cfg):
    """整体写回配置（**剔除密钥**，只落非敏感字段）。"""
    with _lock:
        merged = _deep_merge(DEFAULTS, cfg)
        merged.setdefault("erp", {})["pass"] = ""
        for prof in (merged.get("llm", {}).get("profiles") or {}).values():
            if isinstance(prof, dict):
                prof["api_key"] = ""
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
    return _apply_env(merged)


def update_section(section, values):
    """局部更新某一节（erp / llm / ui）。"""
    cfg = load()
    cfg[section] = _deep_merge(cfg.get(section, {}), values)
    return save(cfg)


def upsert_profile(key, profile):
    """新增/更新一个 LLM 模型档案。api_key 为空表示「不修改」。

    前端填入的新 Key 不落 config.json，而是写入 app/.env 的 T2S_KEY_<档案名大写>，
    这样页面里配置的模型重启后依然生效，而 config.json 始终保持无密钥。
    """
    cfg = load()
    profiles = cfg["llm"].setdefault("profiles", {})
    old = profiles.get(key, {})
    env_name = "T2S_KEY_" + key.upper().replace("-", "_")
    api_key = profile.get("api_key") or ""
    if api_key:
        try:
            _write_env_key(env_name, api_key)
        except Exception:
            pass
    else:
        api_key = old.get("api_key") or env(env_name, "")
    # merge_system / insecure 是网关行为开关（不在表单里），从旧档案继承，
    # 否则 UI 每次保存都会把它们抹掉（实测踩过：保存后网关适配失效）
    prof_new = {
        "name": profile.get("name") or key,
        "base_url": (profile.get("base_url") or "").rstrip("/"),
        "api_key": api_key,
        "model": profile.get("model") or "",
        "temperature": profile.get("temperature", 0),
    }
    for opt in ("merge_system", "insecure"):
        if opt in old:
            prof_new[opt] = old[opt]
        elif opt in profile:
            prof_new[opt] = bool(profile[opt])
    # vision：视觉能力位（设置页勾选）。录入侧图片请求按能力位路由到支持视觉的档案，
    # 生产换模型只是改档案配置，代码零改动。本次携带即以本次为准（同 reasoning_effort）。
    if "vision" in profile:
        prof_new["vision"] = bool(profile["vision"])
    elif "vision" in old:
        prof_new["vision"] = old["vision"]
    # extra_headers 同为网关行为配置（不在表单里）：档案级自定义请求头，
    # 如自建网关的 X-Prompt-Mode 分流（fork 功能），从旧档案原样继承
    if "extra_headers" in old:
        prof_new["extra_headers"] = old["extra_headers"]
    elif isinstance(profile.get("extra_headers"), dict) and profile["extra_headers"]:
        prof_new["extra_headers"] = profile["extra_headers"]
    # reasoning_effort / extra_body：推理强度与厂商私有参数透传（设置页可配）。
    # 本次提交携带该键即以本次为准（空值=清除，表单里改回「默认」要能生效）；
    # 未携带（CLI / 旧客户端）则从旧档案继承。
    if "reasoning_effort" in profile:
        prof_new["reasoning_effort"] = str(profile.get("reasoning_effort") or "").strip()
    elif "reasoning_effort" in old:
        prof_new["reasoning_effort"] = old["reasoning_effort"]
    if isinstance(profile.get("extra_body"), dict):
        eb = {k: v for k, v in profile["extra_body"].items() if v is not None}
        if eb:
            prof_new["extra_body"] = eb
        else:
            prof_new.pop("extra_body", None)
    elif isinstance(old.get("extra_body"), dict):
        prof_new["extra_body"] = old["extra_body"]
    profiles[key] = prof_new
    if not cfg["llm"].get("active"):
        cfg["llm"]["active"] = key
    return save(cfg)


def delete_profile(key):
    cfg = load()
    cfg["llm"].get("profiles", {}).pop(key, None)
    if cfg["llm"].get("active") == key:
        remain = list(cfg["llm"].get("profiles", {}).keys())
        cfg["llm"]["active"] = remain[0] if remain else ""
    try:
        _remove_env_key("T2S_KEY_" + key.upper().replace("-", "_"))
    except Exception:
        pass
    return save(cfg)


def set_active(key):
    cfg = load()
    if key in cfg["llm"].get("profiles", {}):
        cfg["llm"]["active"] = key
        return save(cfg)
    return cfg


def active_profile():
    """返回当前请求生效的 LLM 档案；未配置返回 None。缺 Key 也返回（便于明确提示）。

    回退链：登录者的私有档案（若配了）→ 共享档案。私有档案存在请求上下文里
    （server.py 在每个请求线程开头 set_request_user），CLI / selfcheck 等无登录
    场景上下文为空，行为与之前完全一致。
    """
    u = _request_user.get()
    if u:
        from . import auth
        try:
            mine = auth.user_active_profile(u)
        except Exception:
            mine = None
        if mine:
            return mine
    cfg = load()
    key = cfg["llm"].get("active")
    prof = cfg["llm"].get("profiles", {}).get(key)
    if prof and prof.get("base_url") and prof.get("model"):
        return dict(prof, key=key)
    return None


def agent_profile():
    """问答 agent 的决策档案：登录者显式配过私有模型时尊重其选择；
    否则用共享档案，并可用 llm.agent_model 把决策换到低延迟模型。

    推理模型在 agent loop 里实测会烧掉上万 token 做思考（单步 120s+，
    甚至空输出），而每轮只需一个短 JSON 动作；决策与长文本生成分模型是
    刻意的性能隔离，parse / insight 仍用用户选的档案。
    """
    u = _request_user.get()
    if u:
        from . import auth
        try:
            mine = auth.user_active_profile(u)
        except Exception:
            mine = None
        if mine:
            return mine
    prof = active_profile()
    if not prof:
        return None
    am = (load().get("llm") or {}).get("agent_model") or ""
    return dict(prof, model=am) if am else prof


# --------------------------------------------------------------------------
# 请求级用户上下文（ThreadingHTTPServer 每请求一个线程，ContextVar 线程隔离）
# --------------------------------------------------------------------------
_request_user = contextvars.ContextVar("t2s_request_user", default=None)
_request_role = contextvars.ContextVar("t2s_request_role", default="")
_request_uname = contextvars.ContextVar("t2s_request_uname", default="")
_request_uid = contextvars.ContextVar("t2s_request_uid", default=None)


def set_request_user(login, role="", username="", uid=None):
    """请求处理开头调用：标记当前登录者（None = 未登录 / 本地模式）。

    uid 是登录者的 ERP userId（签在会话令牌里），写 ERP 操作日志归因用。
    静态口令通道 login 为空但 role 仍要生效（= admin 后备）。
    """
    _request_user.set(str(login) if login else None)
    _request_role.set(str(role) or "")
    _request_uname.set(str(username) or "")
    _request_uid.set(int(uid) if uid else None)


def current_request_user():
    return _request_user.get()


def current_role():
    """当前请求的角色（'admin' / 'member'）。server 端每个请求开头都会显式设置。"""
    return _request_role.get() or ""


def current_username():
    return _request_uname.get() or _request_user.get() or ""


def current_erp_uid():
    """当前登录者的 ERP userId（未登录 / 本地模式 / 静态口令 = None）。"""
    return _request_uid.get()


def public(cfg=None):
    """给前端的安全副本：api_key / 密码脱敏。"""
    cfg = cfg or load()
    out = json.loads(json.dumps(cfg, default=str))
    out["erp"]["pass"] = "******" if out["erp"].get("pass") else ""
    for k, p in out.get("llm", {}).get("profiles", {}).items():
        key = p.get("api_key") or ""
        p["api_key"] = (key[:5] + "****" + key[-4:]) if len(key) > 12 else ("******" if key else "")
        p["has_key"] = bool(key)
    return out


def omni_config(cfg=None):
    """返回合并后的全能 ERP Agent 配置段。"""
    c = cfg if cfg is not None else load()
    base = dict(DEFAULTS["omni"])
    raw = c.get("omni") if isinstance(c, dict) else None
    if isinstance(raw, dict):
        base.update(raw)
    ev = str(env("T2S_OMNI_ENABLED", "")).strip().lower()
    if ev in ("1", "true", "yes", "on"):
        base["enabled"] = True
    elif ev in ("0", "false", "no", "off"):
        base["enabled"] = False
    arch_v = str(env("T2S_OMNI_ARCH", "")).strip().lower()
    if arch_v in ("single_core", "multi_agent"):
        base["architecture"] = arch_v
    lazy_v = str(env("T2S_SINGLE_CORE_LAZY_TOOLS", "")).strip().lower()
    if lazy_v in ("1", "true", "yes", "on"):
        base["single_core_lazy_tools"] = True
    elif lazy_v in ("0", "false", "no", "off"):
        base["single_core_lazy_tools"] = False
    shared_eff = str(env("T2S_REASONING_EFFORT", "")).strip()
    pe = str(env("T2S_PLANNER_REASONING_EFFORT", "")).strip() or shared_eff
    ae = str(env("T2S_AGENT_REASONING_EFFORT", "")).strip() or shared_eff
    ane = str(env("T2S_ANALYTICS_REASONING_EFFORT", "")).strip() or shared_eff
    if pe:
        base["planner_reasoning_effort"] = pe
    if ae:
        base["agent_reasoning_effort"] = ae
    if ane:
        base["analytics_reasoning_effort"] = ane
    for env_k, cfg_k in (
        ("T2S_PLANNER_MAX_TOKENS", "planner_max_tokens"),
        ("T2S_AGENT_MAX_TOKENS", "agent_max_tokens"),
        ("T2S_MAX_REQUEST_TOKENS_SINGLE", "max_request_tokens_single"),
        ("T2S_MAX_REQUEST_TOKENS_DAG", "max_request_tokens_dag"),
        ("T2S_OMNI_WALL_TIMEOUT_SINGLE", "wall_timeout_single_s"),
        ("T2S_OMNI_WALL_TIMEOUT_DAG", "wall_timeout_dag_s"),
        ("T2S_OMNI_TOOL_TIMEOUT", "tool_timeout_s"),
        ("T2S_OMNI_TOOL_MAX_RETRIES", "tool_max_retries"),
    ):
        raw_v = str(env(env_k, "")).strip()
        if raw_v:
            try:
                base[cfg_k] = int(raw_v)
            except ValueError:
                pass
    return base


def omni_enabled(cfg=None):
    """是否开启全能 ERP Agent 主循环（默认 False，保持向后兼容）。"""
    return bool(omni_config(cfg).get("enabled"))
