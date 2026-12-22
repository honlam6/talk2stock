#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Talk2Stock 对话式进销存智能体 —— 统一 HTTP 服务（纯标准库 http.server，无第三方依赖）。

启动：
    python3 app/server.py            # 默认 0.0.0.0:8090
    PORT=8099 python3 app/server.py

路由：
    GET    /                      → 302 智能助手（/ask；原工作台保留 /home）
    GET    /new                   → 录单页（对话/表单双模式；/ai /form 跳转到这里）
    GET    /ask                   → 问一问（只读问答）
    GET    /dashboard             → 经营看板
    GET    /settings              → 设置（ERP 连接 + 模型档案）
    GET    /static/*              → 静态文件（app/web/ 下）
    GET    /api/config            → 读配置（脱敏；仅管理员）
    POST   /api/config/erp        → 保存 ERP 连接（仅管理员）
    GET    /api/config/llm        → 共享 LLM 档案列表（仅管理员）
    POST   /api/config/llm        → 新增/更新/切换启用（action=save|activate|delete；仅管理员）
    DELETE /api/config/llm?key=x  → 删除档案（仅管理员）
    POST   /api/config/llm/test   → 测试档案连通性（仅管理员）
    POST   /api/auth/login        → ERP 账号登录 → 会话令牌（无需凭证）
    POST   /api/auth/logout       → 吊销当前登录名全部令牌（登出即失效）
    POST   /api/auth/revoke       → 管理员吊销指定登录名（员工离职/设备丢失）
    GET    /api/auth/me           → 当前登录者与角色
    GET    /api/my/model          → 我的模型档案（私有，key 脱敏）+ 共享档案只读状态
    POST   /api/my/model          → 我的模型管理（action=save|activate|delete|test）
    POST   /api/parse             → 自然语言 → bills[] 草稿 + 逐单预览 + 独立确认令牌
    POST   /api/parse/image       → 单据照片（multipart）→ 视觉解析 → bills[]
    POST   /api/resolve           → draft → 预览（只读）+ 确认令牌
    POST   /api/bill/reverse      → 已写入单据 → 反向草稿（退货/冲销）+ 令牌
    POST   /api/commit            → draft + 确认令牌 → 真正写入 ERP（无令牌一律拒绝）
    POST   /api/commit/batch      → items[{draft,confirm_token}] → 逐单过闸门写入（batch_id 串联审计）
    POST   /api/sheet/inspect     → Excel/CSV（multipart）→ 工作表清单 + 前 8 行预览
    POST   /api/sheet/map         → AI 表头映射（≤2 轮有界修复）+ 试变换结果
    POST   /api/sheet/transform   → 人工修正映射后确定性重变换（零 LLM）
    POST   /api/sheet/resolve     → 导入草稿逐行预览 + 令牌
    GET    /api/master            → 主数据（供应商/客户/商品/仓库/账户/单位）
    GET    /api/dashboard         → 经营看板全量数据（?lite=1 为工作台 KPI 精简版）
    GET    /api/history           → 最近录单（审计日志 commit_ok 的只读视图）
    POST   /api/ask               → 只读问答（选工具 → 查数 → 依数据作答）
    POST   /api/upload            → 附件上传代理
    GET    /api/procurement/suggest → 智能采购建议（确定性算法，只读、零 LLM）
    POST   /api/procurement/draft   → 采购建议 → 采购入库单草稿（逐单令牌，不写库）
    POST   /api/diagnose          → AI 经营诊断（多步调查 + 调查链接地）
    POST   /api/diagnose/stream   → 诊断 SSE：调查步骤逐推，done 带完整结论

所有 /api 响应均为 UTF-8 JSON；任何异常都被捕获成
{"ok": false, "message": "中文提示"}，不会向客户端抛栈。
"""
import base64
import gzip
import json
import os
import re
import sys
import tempfile
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod          # noqa: E402
from core import auth as authmod           # noqa: E402
from core import dedupe as dedupemod       # noqa: E402
from core import draft as draftmod          # noqa: E402
from core import erp as erpmod              # noqa: E402
from core import gate as gatemod            # noqa: E402
from core import llm as llmmod              # noqa: E402
from core import oplog as oplogmod          # noqa: E402
from core import reverse as reversemod      # noqa: E402
from core import sheet as sheetmod          # noqa: E402
from core.sheet import SheetError           # noqa: E402

PORT = int(os.environ.get("PORT", "8090"))
HOST = os.environ.get("HOST", "0.0.0.0")

# 请求体大小上限（超出在读取前直接 413，防止无上限读入打爆内存）
MAX_JSON_BYTES = 2 * 1024 * 1024          # JSON API：2MB
MAX_MULTIPART_BYTES = 20 * 1024 * 1024    # multipart 总请求体：20MB
MAX_UPLOAD_BYTES = 10 * 1024 * 1024       # /api/upload 单文件：10MB

# 允许内联图片（base64 data URL）的 JSON 端点：与 multipart 共用同一上限。
# 前端契约是「≤6 个附件、图片压到 1600px JPEG」，6 张 base64 约 2~5MB，
# 用 2MB 的通用 JSON 门会把多图问答/解析误杀（同一份附件不该因传输方式不同而被拒）。
_INLINE_IMAGE_PATHS = frozenset((
    "/api/ask", "/api/ask/stream", "/api/parse", "/api/parse/stream",
))


def _json_limit_for(path):
    """按路由给 JSON 请求体上限：带图端点走附件级上限，其余一律 2MB。"""
    return MAX_MULTIPART_BYTES if str(path or "").split("?", 1)[0] in _INLINE_IMAGE_PATHS else MAX_JSON_BYTES


def _sse_writer(handler):
    """SSE 事件写入器：客户端断开后停止写入，并通知 agent 取消（不再空烧 token）。

    旧写法是写失败抛异常、由调用方 try/except 吞掉——请求照跑到底，
    一个已经没人看的回答会继续花掉整轮 token。
    """
    state = {"gone": False}

    def ev(obj):
        if state["gone"]:
            return
        try:
            data = json.dumps(obj, ensure_ascii=False, default=str)
            handler.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
            handler.wfile.flush()
        except Exception:
            state["gone"] = True
            try:
                from core.runtime.budget import cancel_current
                cancel_current("sse_client_gone")
            except Exception:
                pass

    ev.gone = lambda: state["gone"]
    return ev


def _sse_compact_result(r, obs_limit=1200):
    """SSE done 载荷瘦身：去掉 trace 全量（按 trace_id 可回查），步骤观察截到 UI 展示长度。

    前端只读 answer/drafts/actions/evidence/clarifications/steps/trace_id；trace 全量走 /api/v2/traces/<id>。
    """
    if not isinstance(r, dict):
        return r
    out = dict(r)
    out.pop("trace", None)
    if "evidence" in r:
        out["evidence"] = r["evidence"]
    if "clarifications" in r:
        out["clarifications"] = r["clarifications"]
    steps = out.get("steps")
    if isinstance(steps, list):
        slim = []
        for s in steps:
            if not isinstance(s, dict):
                slim.append(s)
                continue
            s2 = dict(s)
            obs = s2.get("observation")
            if isinstance(obs, str) and len(obs) > obs_limit:
                s2["observation"] = obs[:obs_limit] + "\n…（截断，全量见 trace）"
            slim.append(s2)
        out["steps"] = slim
    return out


class PayloadTooLarge(Exception):
    """请求体超过全局上限：调用方应回 413 且不再读入剩余数据。"""


class V1PermissionDenied(Exception):
    """v1 写路径权限门拒绝（用于解析/起草管线逐单预检）。"""


# /api/upload 白名单（按扩展名 + 内容嗅探双重校验；拒绝 html/svg/可执行/脚本）
UPLOAD_ALLOWED_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".pdf", ".txt", ".md", ".csv",
    ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx",
}
_IMAGE_MAGICS = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8", "jpg"),
    (b"GIF87a", "gif"), (b"GIF89a", "gif"),
    (b"BM", "bmp"),
)
_TEXT_DANGEROUS_HEADS = (b"<html", b"<!doctype", b"<svg", b"<script", b"<?xml")


def _validate_upload(filename, data):
    """校验上传文件：返回 (ok, http_code, message)。"""
    name = os.path.basename(str(filename or "").strip())
    if not name:
        return False, 400, "缺少文件名"
    ext = os.path.splitext(name)[1].lower()
    if ext not in UPLOAD_ALLOWED_EXTS:
        return False, 400, "不支持的文件类型「%s」；仅允许图片/PDF/Office/文本表格" % (ext or "无扩展名")
    if not data:
        return False, 400, "文件内容为空"
    if len(data) > MAX_UPLOAD_BYTES:
        return False, 413, "文件超过 %dMB 上限" % (MAX_UPLOAD_BYTES // (1024 * 1024))
    head = data[:64]
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        ok = any(head.startswith(magic) for magic, _ in _IMAGE_MAGICS) or (
            head.startswith(b"RIFF") and data[8:12] == b"WEBP")
        if not ok:
            return False, 400, "图片内容与扩展名不匹配（已拒绝伪造文件）"
    elif ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            return False, 400, "PDF 内容与扩展名不匹配（已拒绝伪造文件）"
    elif ext in (".docx", ".xlsx", ".xlsm", ".pptx"):
        if not data.startswith(b"PK\x03\x04"):
            return False, 400, "Office 文件内容与扩展名不匹配（已拒绝伪造文件）"
    elif ext in (".doc", ".xls", ".ppt"):
        if not data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return False, 400, "Office 文件内容与扩展名不匹配（已拒绝伪造文件）"
    elif ext in (".txt", ".md", ".csv"):
        if b"\x00" in data[:4096] or head.lstrip().lower().startswith(_TEXT_DANGEROUS_HEADS):
            return False, 400, "文本文件包含 HTML/SVG/脚本或二进制内容，已拒绝"
    return True, 200, ""

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def friendly(e):
    """把异常转成给非技术用户看的中文提示。"""
    msg = str(e) or e.__class__.__name__
    low = msg.lower()
    if isinstance(e, erpmod.ErpError):
        return msg
    if "urlopen error" in low or "connection refused" in low or "timed out" in low:
        return "无法连接 ERP 服务（%s），请确认 Docker 容器已启动。" % cfgmod.load()["erp"]["base"]
    return msg


def _log_api_call(path, t0, body, res, login):
    """基线实验埋点：记服务端耗时与结果元数据，不记原话（原话在 audit.jsonl）。"""
    try:
        fields = {
            "path": path,
            "user": login or "",
            "duration_ms": int((time.time() - t0) * 1000),
        }
        if isinstance(res, dict):
            fields["ok"] = bool(res.get("ok"))
            fields["message"] = str(res.get("message") or "")[:200]
            fields["clarify"] = bool(res.get("need_clarification"))
            if res.get("number"):
                fields["bill_no"] = res.get("number")
        if isinstance(body, dict):
            text = body.get("text")
            if isinstance(text, str):
                fields["text_len"] = len(text)
            d = body.get("draft")
            if isinstance(d, dict):
                fields["biz"] = d.get("biz") or ""
                fields["party"] = d.get("party") or ""
            if body.get("source"):
                fields["source"] = str(body.get("source"))[:20]
        fields = gatemod.scrub_sensitive(fields)
        oplogmod.append("api", **fields)
    except Exception:
        pass


def _erp():
    """取 ERP 客户端；连不上时抛出中文异常。"""
    return erpmod.get_client()


def _pick_draft(body):
    """请求体可能是 draft 本身，也可能是 {"draft": {...}}。"""
    if isinstance(body, dict) and isinstance(body.get("draft"), dict):
        return body["draft"]
    return body if isinstance(body, dict) else {}


# --------------------------------------------------------------------------
# API 实现（每个函数返回 dict，异常统一由 dispatch 捕获）
# --------------------------------------------------------------------------
def api_config_get(_q, _body):
    return {"ok": True, "config": cfgmod.public()}


def api_config_erp(_q, body):
    base = (body.get("base") or "").strip().rstrip("/")
    user = (body.get("user") or "").strip()
    pwd = body.get("pass")
    if not base or not user:
        return {"ok": False, "message": "ERP 地址和用户名不能为空"}
    cur = cfgmod.load()["erp"]
    # 密码留空或仍是脱敏串 → 不修改
    if not pwd or pwd == "******":
        pwd = cur.get("pass") or ""
    cfgmod.update_section("erp", {"base": base, "user": user, "pass": pwd})
    try:
        authmod.invalidate_service_tenant()
        authmod.invalidate_role_map()
    except Exception:
        pass
    try:
        erpmod.get_client(force=True)
        return {"ok": True, "message": "ERP 连接已保存，登录测试通过", "config": cfgmod.public()}
    except Exception as e:
        return {"ok": False, "message": "已保存，但连接测试失败：%s" % friendly(e),
                "config": cfgmod.public()}


def api_llm_get(_q, _body):
    pub = cfgmod.public()
    return {"ok": True, "active": pub["llm"].get("active", ""),
            "profiles": pub["llm"].get("profiles", {})}


def _effort_xbody(prof):
    """校验推理强度与高级参数（共享档案 / 我的模型两个保存口共用）。"""
    # 推理强度：OpenAI 系 minimal/low/medium/high（事实标准名）；留空 = 跟随模型默认
    effort = str(prof.get("reasoning_effort") or "").strip()
    if effort and effort not in ("minimal", "low", "medium", "high"):
        return None, None, "推理强度只支持 minimal/low/medium/high 或留空"
    # 高级参数：厂商私有参数透传口（Qwen enable_thinking / Claude thinking 等开关式参数）
    xbody = prof.get("extra_body") or {}
    if isinstance(xbody, str):
        xbody = xbody.strip()
        if not xbody:
            xbody = {}
        else:
            try:
                xbody = json.loads(xbody)
            except Exception:
                return None, None, '高级参数必须是合法 JSON 对象，如 {"enable_thinking": false}'
    if not isinstance(xbody, dict):
        return None, None, "高级参数必须是 JSON 对象（键值对）"
    return effort, xbody, ""


def api_llm_post(_q, body):
    action = (body.get("action") or "save").strip()
    key = (body.get("key") or "").strip()
    if action == "activate":
        if not key:
            return {"ok": False, "message": "缺少要启用的模型档案"}
        cfgmod.set_active(key)
        return {"ok": True, "message": "已切换启用模型", **api_llm_get(None, None)}
    if action == "delete":
        if not key:
            return {"ok": False, "message": "缺少要删除的模型档案"}
        cfgmod.delete_profile(key)
        return {"ok": True, "message": "已删除模型档案", **api_llm_get(None, None)}
    return api_llm_save(key, body)


def api_llm_save(key, body):
    prof = body.get("profile") if isinstance(body.get("profile"), dict) else body
    name = (prof.get("name") or "").strip()
    base_url = (prof.get("base_url") or "").strip()
    model = (prof.get("model") or "").strip()
    if not key:
        key = name or model
    if not key:
        return {"ok": False, "message": "请填写显示名"}
    if not base_url:
        return {"ok": False, "message": "请填写 Base URL（如 https://api.openai.com/v1）"}
    if not model:
        return {"ok": False, "message": "请填写模型名（如 gpt-4o-mini）"}
    api_key = prof.get("api_key") or ""
    if "****" in api_key:      # 前端回传的脱敏串 → 视为不修改
        api_key = ""
    try:
        temp = float(prof.get("temperature", 0) or 0)
    except Exception:
        temp = 0.0
    effort, xbody, err = _effort_xbody(prof)
    if err:
        return {"ok": False, "message": err}
    save_prof = {
        "name": name or key, "base_url": base_url, "api_key": api_key,
        "model": model, "temperature": temp,
        "reasoning_effort": effort, "extra_body": xbody,
    }
    if "vision" in prof:
        save_prof["vision"] = bool(prof.get("vision"))
    cfgmod.upsert_profile(key, save_prof)
    if body.get("activate"):
        cfgmod.set_active(key)
    return {"ok": True, "message": "模型档案已保存", **api_llm_get(None, None)}


def api_llm_delete(q, body):
    key = (q.get("key", [""])[0] or (body or {}).get("key") or "").strip()
    if not key:
        return {"ok": False, "message": "缺少要删除的模型档案"}
    cfgmod.delete_profile(key)
    return {"ok": True, "message": "已删除模型档案", **api_llm_get(None, None)}


def api_llm_test(_q, body):
    key = (body.get("key") or "").strip()
    prof = body.get("profile") if isinstance(body.get("profile"), dict) else dict(body)
    stored = cfgmod.load()["llm"].get("profiles", {}).get(key, {})
    api_key = prof.get("api_key") or ""
    if not api_key or "****" in api_key:
        api_key = stored.get("api_key") or ""
    merged = {
        "base_url": (prof.get("base_url") or stored.get("base_url") or "").strip(),
        "model": (prof.get("model") or stored.get("model") or "").strip(),
        "api_key": api_key,
        "temperature": prof.get("temperature", stored.get("temperature", 0)),
    }
    # 推理强度 / 高级参数跟着档案走，「测试连接」才测得到真实请求形态
    if str(prof.get("reasoning_effort") or stored.get("reasoning_effort") or "").strip():
        merged["reasoning_effort"] = str(prof.get("reasoning_effort") or stored.get("reasoning_effort")).strip()
    eb = prof.get("extra_body") if isinstance(prof.get("extra_body"), dict) else stored.get("extra_body")
    if isinstance(eb, dict) and eb:
        merged["extra_body"] = eb
    if not merged["base_url"] or not merged["model"]:
        return {"ok": False, "message": "请先填写 Base URL 和模型名"}
    if not merged["api_key"]:
        return {"ok": False, "message": "缺少 API Key，请填写后再测试"}
    ok, msg = llmmod.test_profile(merged)
    return {"ok": bool(ok), "message": msg}


# --------------------------------------------------------------------------
# 登录 / 我的模型：ERP 账号联动 + 用户级私有档案（密钥存服务端，不出仓库）
# --------------------------------------------------------------------------
def api_auth_login(_q, body):
    """ERP 账号密码登录（MD5 在服务端做，密码不落盘不进日志）。"""
    login = (body.get("login_name") or body.get("loginName") or "").strip()
    pwd = body.get("password") or ""
    client_key = str((body or {}).get("_client_ip") or "").strip() or None
    out = authmod.login_and_issue(login, pwd, client_key=client_key)
    return {k: v for k, v in out.items() if k != "token"} if not out.get("ok") else out


def _erp_ui_url():
    """推导 jshERP Web 界面地址：优先 env/config 显式配置，否则由 erp.base 剥离 /jshERP-boot。"""
    explicit = (os.environ.get("T2S_ERP_UI_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    erp_cfg = (cfgmod.load().get("erp") or {})
    cfg_ui = str(erp_cfg.get("ui_url") or "").strip()
    if cfg_ui:
        return cfg_ui.rstrip("/")
    base = str(erp_cfg.get("base") or "http://localhost:9999/jshERP-boot").strip().rstrip("/")
    for suffix in ("/jshERP-boot", "/boot"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    return base or "http://localhost:9999"


def api_meta(_q, _body):
    """已登录任意角色可访问的系统元信息（非管理员也可获取 ERP UI 入口与工具数）。"""
    from core import tools as toolsmod
    from core.tools import v8_facade as facademod
    toolsmod.ensure_loaded()
    return {
        "ok": True,
        "erp_ui_url": _erp_ui_url(),
        "llm_configured": bool(llmmod.is_configured()),
        "tool_count": len(facademod.V8_FACADE_SPECS),
        "registry_tool_count": len(toolsmod.REGISTRY.all_specs()),
        "version": "v9",
    }


def api_auth_me(_q, _body):
    """当前登录者与角色。未开启鉴权（本地模式）时返回 admin。"""
    extra = {
        "erp_ui_url": _erp_ui_url(),
        "llm_configured": bool(llmmod.is_configured()),
    }
    if not cfgmod.require_auth():
        return {"ok": True, "role": "admin", "login": "", "username": "本地模式", "local": True, **extra}
    return {"ok": True, "role": cfgmod.current_role(),
            "login": cfgmod.current_request_user() or "",
            "username": cfgmod.current_username() or "", **extra}


def api_auth_revoke(_q, body):
    """管理员吊销某个登录名的全部会话（员工离职/设备丢失）。

    无状态 HMAC 令牌靠 session_epoch.json 的代数递增失效：该登录名所有
    旧令牌下一次请求即被 verify_session 拒绝，无需重启、不影响他人。
    """
    if cfgmod.current_role() != "admin":
        return {"ok": False, "need_admin": True, "message": "仅管理员可吊销他人登录"}
    login = str((body or {}).get("login") or "").strip()
    if not login:
        return {"ok": False, "message": "缺少 login（要吊销的登录名）"}
    epoch = authmod.bump_epoch(login)
    return {"ok": True, "login": login, "epoch": epoch,
            "message": "已吊销 %s 的全部登录状态" % login}


def _my_model_view():
    login = cfgmod.current_request_user()
    mine = authmod.masked_user_profiles(login) if login else {"profiles": {}, "active": ""}
    g = cfgmod.load().get("llm", {})
    gk = g.get("active") or ""
    gp = (g.get("profiles") or {}).get(gk) or {}
    # 共享档案只给显示名（成员不可见模型名 / base_url / key）
    shared = {"key": gk, "name": gp.get("name") or gk} if gk else None
    return {"ok": True, "mine": mine, "shared": shared, "role": cfgmod.current_role()}


def api_my_model_get(_q, _body):
    return _my_model_view()


def api_my_model_post(_q, body):
    login = cfgmod.current_request_user()
    if not login:
        return {"ok": False, "message": "请先登录后再管理我的模型"}
    action = (body.get("action") or "save").strip()
    key = (body.get("key") or "").strip()

    if action == "save":
        prof = body.get("profile") if isinstance(body.get("profile"), dict) else {}
        name = (prof.get("name") or "").strip()
        base_url = (prof.get("base_url") or "").strip()
        model = (prof.get("model") or "").strip()
        api_key = prof.get("api_key") or ""
        if "****" in api_key:      # 前端回传的脱敏串 → 视为不修改
            api_key = ""
        if not base_url:
            return {"ok": False, "message": "请填写 Base URL（如 https://api.openai.com/v1）"}
        if not model:
            return {"ok": False, "message": "请填写模型名（如 gpt-4o-mini）"}
        try:
            temp = float(prof.get("temperature", 0) or 0)
        except Exception:
            temp = 0.0
        effort, xbody, err = _effort_xbody(prof)
        if err:
            return {"ok": False, "message": err}
        key = (authmod._pf_key(key) or authmod._pf_key(name)
               or authmod._pf_key(model) or "model")
        old = (authmod.user_profiles(login).get("profiles") or {}).get(key) or {}
        if not api_key and not old.get("api_key"):
            return {"ok": False, "message": "请填写 API Key（编辑时留空表示不修改）"}
        save_prof = {
            "name": name or key, "base_url": base_url, "api_key": api_key,
            "model": model, "temperature": temp,
            "reasoning_effort": effort, "extra_body": xbody,
        }
        if "vision" in prof:
            save_prof["vision"] = bool(prof.get("vision"))
        ok, msg = authmod.save_user_profile(login, key, save_prof)
        if not ok:
            return {"ok": False, "message": msg or "保存失败"}
        if body.get("activate"):
            authmod.set_user_active(login, key)
        return {"ok": True, "message": "已保存到「我的模型」", **_my_model_view()}

    if action == "activate":
        if not key or not authmod.set_user_active(login, key):
            return {"ok": False, "message": "没有这个档案"}
        return {"ok": True, "message": "已切换为我的当前模型", **_my_model_view()}

    if action == "delete":
        ok, msg = authmod.delete_user_profile(login, key)
        if not ok:
            return {"ok": False, "message": msg}
        return {"ok": True, "message": "已删除", **_my_model_view()}

    if action == "test":
        prof = body.get("profile") if isinstance(body.get("profile"), dict) else dict(body)
        stored = (authmod.user_profiles(login).get("profiles") or {}).get(key) or {}
        api_key = prof.get("api_key") or ""
        if not api_key or "****" in api_key:
            api_key = stored.get("api_key") or ""
        merged = {
            "base_url": (prof.get("base_url") or stored.get("base_url") or "").strip(),
            "model": (prof.get("model") or stored.get("model") or "").strip(),
            "api_key": api_key,
            "temperature": prof.get("temperature", stored.get("temperature", 0)),
        }
        eff = str(prof.get("reasoning_effort") or stored.get("reasoning_effort") or "").strip()
        if eff:
            merged["reasoning_effort"] = eff
        eb = prof.get("extra_body") if isinstance(prof.get("extra_body"), dict) else stored.get("extra_body")
        if isinstance(eb, dict) and eb:
            merged["extra_body"] = eb
        if not merged["base_url"] or not merged["model"]:
            return {"ok": False, "message": "请先填写 Base URL 和模型名"}
        if not merged["api_key"]:
            return {"ok": False, "message": "缺少 API Key，请填写后再测试"}
        ok, msg = llmmod.test_profile(merged)
        return {"ok": bool(ok), "message": msg}

    return {"ok": False, "message": "未知操作：%s" % action}


def api_master(_q, _body):
    erp = _erp()
    def names(rows, field):
        out = []
        for r in rows:
            v = r.get(field)
            if v:
                out.append({"id": r.get("id"), "name": v,
                            "unit": r.get("unit") or "", "model": r.get("model") or ""})
        return out
    suppliers = names(erp.suppliers("供应商"), "supplier")
    customers = names(erp.suppliers("客户"), "supplier")
    materials = names(erp.materials(), "name")
    depots = names(erp.depots(), "name")
    accounts = names(erp.accounts(), "name")
    try:
        units = sorted({(u.get("basicUnit") or u.get("name") or "").strip()
                        for u in erp.units()} - {""})
    except Exception:
        units = []
    return {
        "ok": True,
        "suppliers": suppliers, "customers": customers,
        "materials": materials, "depots": depots, "accounts": accounts,
        "units": units,
        "counts": {"suppliers": len(suppliers), "customers": len(customers),
                   "materials": len(materials), "depots": len(depots),
                   "accounts": len(accounts)},
        "biz_options": [{"value": k, "label": v} for k, v in draftmod.BIZ_LABEL.items()],
    }


# 签令牌 / 批量预览管线在 core/draft.py：问一问的 draft_order 起草工具与
# 对话录单共用同一份实现——同一个闸门、同一种令牌、同一种审计形状。
_confirm_meta = draftmod.confirm_meta
_bill_meta_public = draftmod.meta_public


def _parse_to_bills(drafts, meta, erp, source, raw_text, batch_id=""):
    """prepare_bills + 业务防重：每张卡的预览多带 duplicate，
    前端显示「近 30 分钟疑似已录过同单」，不阻断提交。
    签发令牌前逐单过 v1 权限门：无对应业务域按钮/数据范围的成员不签令牌。"""
    for d in drafts or []:
        ok_perm, reason_perm = _guard_v1_write(d, erp)
        if not ok_perm:
            raise V1PermissionDenied(reason_perm or "当前账号无权生成该单据草稿")
    bills = draftmod.prepare_bills(drafts, meta, erp, source, raw_text, batch_id)
    for b in bills:
        try:
            pr = b.get("preview") or {}
            pid = ((pr.get("party") or {}).get("id"))
            pr["duplicate"] = dedupemod.check(b.get("draft") or {}, organ_id=pid)
        except Exception:
            pass
    return bills


MAX_PARSE_CHARS = 1000   # 多单契约放宽：一段话多单（；分单）允许更长，但仍拒绝整篇文章
MAX_IMAGES = 4           # 单次识别图片上限（一次调用带全部图，token 一次花完）
MAX_IMG_BYTES = 8 * 1024 * 1024


def _compose_parse(out, source, raw_text, erp):
    """billcheck.parse_and_check 的产出 → 统一 parse 响应（澄清 / 单张 / 多单三形状）。"""
    drafts, meta, check = out["drafts"], out["meta"], out["check"]
    if out.get("clarify"):
        cl = out["clarify"]
        return {"ok": True, "need_clarification": True,
                "question": cl.get("question", ""), "missing": "",
                "draft": drafts[0],
                "meta": {k: meta.get(k) for k in ("model", "confidence", "note", "revision")},
                "check": check}
    batch_id = uuid.uuid4().hex[:12]
    try:
        bills = _parse_to_bills(drafts, meta, erp, source, raw_text, batch_id)
    except V1PermissionDenied as e:
        return {"ok": False, "message": str(e)}
    resp = {"ok": True, "count": len(bills), "bills": bills,
            "batch_id": batch_id, "meta": _bill_meta_public(meta), "check": check}
    if bills:   # 单张兼容旧形状：顶层 draft/preview 指向第一张（老脚本不炸）
        resp["draft"], resp["preview"] = bills[0]["draft"], bills[0]["preview"]
    if out.get("clarify_all"):
        resp["check_note"] = out["clarify_all"]   # 多单追问以提醒条展示（不阻断确认卡）
    return resp


def api_parse(_q, body):
    text = (body.get("text") or "").strip()
    if not text:
        return {"ok": False, "message": "请先输入业务描述，例如「从美宜佳买3瓶可乐单价3块5；卖给张记2箱方便面单价45」"}
    if len(text) > MAX_PARSE_CHARS:
        return {"ok": False,
                "message": "输入太长了（%d 字）——单次最多 %d 字；多笔业务用「；」分段，还装不下就分两次录" % (len(text), MAX_PARSE_CHARS)}
    ok_pre, reason_pre = _v1_parse_precheck()
    if not ok_pre:
        return {"ok": False, "message": reason_pre}
    if not llmmod.is_configured():
        return {"ok": False, "need_config": True,
                "message": "尚未配置 AI 模型，请点右上角「设置」添加一个模型档案（Base URL / API Key / 模型名）后再试。"}
    # 多轮修正：body.draft 非空时，本轮输入是对该草稿的增量修改指令（单张语义）
    prev = body.get("draft")
    prev = prev if isinstance(prev, dict) and prev else None
    # skip_clarify：用户点「跳过追问」或已达澄清轮次上限，直接出确认卡
    skip_clarify = bool(body.get("skip_clarify"))
    erp = _erp()
    from core import billcheck as bcmod
    try:
        out = bcmod.parse_and_check(
            text, erp, operator=(cfgmod.current_username() or ""),
            prev_draft=prev, skip_clarify=skip_clarify)
    except Exception as e:
        return {"ok": False, "message": "AI 解析失败：%s" % friendly(e)}
    return _compose_parse(out, "ai", text, erp)


_IMG_MIME = ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"),
             (b"RIFF", "image/webp"), (b"GIF8", "image/gif"))


def _sniff_mime(data):
    for magic, mime in _IMG_MIME:
        if data[:len(magic)] == magic:
            return mime
    return "image/jpeg"


def api_parse_image(_q, body):
    """单据照片 → bills[]（视觉解析）。multipart 字段：image（可多份，≤4 张 ≤8MB）
    + 可选 text（补充说明，如「都是今天的」）。走档案能力位路由，非视觉档案给出可执行指引。"""
    up = body.get("_multipart") or {}
    images = []
    names = sorted(k for k in up if k.startswith("image") and isinstance(up[k], tuple))
    for k in names:
        fname, data = up[k]
        if not data:
            continue
        if len(data) > MAX_IMG_BYTES:
            return {"ok": False, "message": "图片「%s」超过 8MB，请压缩后再传" % fname}
        images.append("data:%s;base64,%s" % (_sniff_mime(data), base64.b64encode(data).decode()))
        if len(images) >= MAX_IMAGES:
            break
    if not images:
        return {"ok": False, "message": "没有收到图片（字段名应为 image）"}
    ok_pre, reason_pre = _v1_parse_precheck()
    if not ok_pre:
        return {"ok": False, "message": reason_pre}
    if not llmmod.is_configured():
        return {"ok": False, "need_config": True,
                "message": "尚未配置 AI 模型，请点右上角「设置」添加一个模型档案后再试。"}
    text = str(up.get("text") or "").strip()[:MAX_PARSE_CHARS]
    erp = _erp()
    try:
        drafts, meta = llmmod.parse_images(images, text, erp)
    except Exception as e:
        return {"ok": False, "message": "图片识别失败：%s" % friendly(e)}
    # 拍照识别的草稿同样过校验 agent（习惯补默认仓/历史价）——三入口同一确认契约
    from core import billcheck as bcmod
    check = bcmod.check_and_patch(drafts, erp, operator=cfgmod.current_username() or "", meta=meta)
    batch_id = uuid.uuid4().hex[:12]
    try:
        bills = _parse_to_bills(drafts, meta, erp, "ai_image", text or "（图片录入）", batch_id)
    except V1PermissionDenied as e:
        return {"ok": False, "message": str(e)}
    resp = {"ok": True, "count": len(bills), "bills": bills,
            "batch_id": batch_id, "meta": _bill_meta_public(meta), "check": check}
    if bills:
        resp["draft"], resp["preview"] = bills[0]["draft"], bills[0]["preview"]
    return resp


BATCH_MAX = 500


def api_commit_batch(_q, body):
    """批量写入：items=[{draft, confirm_token, raw_text?}]，逐单过闸门（一次性令牌、
    内容哈希绑定）、逐单建单。顺序执行而非并发——前一张单补建的主数据（新商品/新档案）
    必须对后一张立即可见，否则同名商品会被重复建档案；每单成功后清 ERP 缓存。
    单张失败不回滚其他单（ERP 建单是逐个 REST 调用，跨单事务本就不存在），
    失败单带原因返回，前端行级展示。审计逐单一条，batch_id 串联。"""
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return {"ok": False, "message": "缺少批量写入数据（items）"}
    if len(items) > BATCH_MAX:
        return {"ok": False, "message": "一次最多批量写入 %d 张单，请分批提交" % BATCH_MAX}
    source = (body.get("source") or "").strip()
    raw_text = (body.get("raw_text") or "").strip()
    operator = (body.get("_operator") or "").strip()[:40]
    batch_id = uuid.uuid4().hex[:12]
    erp = _erp()
    results, ok_count = [], 0
    for i, it in enumerate(items):
        d = it.get("draft") if isinstance(it, dict) else None
        token = (it.get("confirm_token") or "").strip() if isinstance(it, dict) else ""
        if not isinstance(d, dict) or not d:
            results.append({"index": i, "ok": False, "message": "第 %d 张草稿数据缺失" % (i + 1)})
            continue
        ok_perm, reason_perm = _guard_v1_write(d, erp)
        if not ok_perm:
            gatemod.log_rejected(reason_perm or "越权写入", d, source=source,
                                 raw_text=(it.get("raw_text") or raw_text or ""),
                                 operator=operator)
            results.append({"index": i, "ok": False,
                            "message": reason_perm or "当前账号无权写入该单据"})
            continue
        ok, meta, reason = gatemod.check(token, d)
        if not ok:
            # 闸门拒绝：不写库，逐单记审计（批量下「未经确认写入为 0」的取证位置）
            gatemod.log_rejected(reason, d, source=source,
                                 raw_text=(it.get("raw_text") or raw_text or ""),
                                 operator=operator)
            results.append({"index": i, "ok": False, "need_confirm": True, "message": reason})
            continue
        res = draftmod.commit(d, erp)
        if res.get("ok"):
            ok_count += 1
            meta2 = dict(meta)
            meta2["batch_id"] = batch_id
            meta2["bill_index"] = i
            diff = gatemod.diff_drafts(meta.get("draft_resolved") or {}, d)
            gatemod.log_write(meta2, d, res, diff=diff, source=source,
                              raw_text=(it.get("raw_text") or raw_text or ""),
                              operator=operator)
            try:
                from core import habits as habitsmod
                habitsmod.record(operator, d, res)
            except Exception:
                pass
            try:
                _erp_operator_log(erp, operator, d, res)
            except Exception:
                pass
            # 主数据可能被本单补建，清缓存让下一张的匹配/查库拿到最新
            try:
                erp.invalidate("")
            except Exception:
                pass
            try:
                from core import events as eventsmod
                eventsmod.emit("bill.committed", {"number": res.get("number", ""), "biz": d.get("biz", ""), "operator": operator})
            except Exception:
                pass
        if not res.get("ok") and not res.get("message"):
            res["message"] = "写入失败，请检查数据后重试"
        results.append({"index": i, "ok": bool(res.get("ok")),
                        "number": res.get("number", ""), "total": res.get("total", 0),
                        "biz_label": res.get("biz_label", ""),
                        "created": res.get("created", []),
                        "message": res.get("message", "")})
    if ok_count > 0:
        try:
            from core import daily as dailymod
            dailymod.invalidate()
        except Exception:
            pass
    try:
        from core import report as reportmod
        reportmod.invalidate()
    except Exception:
        pass
    try:
        from core import procurement as pmod
        pmod.invalidate()
    except Exception:
        pass
    try:
        dedupemod.invalidate()
    except Exception:
        pass
    return {"ok": ok_count > 0, "batch_id": batch_id, "results": results,
            "summary": {"total": len(items), "ok": ok_count, "fail": len(items) - ok_count}}


# --------------------------------------------------------------------------
# 表格导入：inspect（解析文件）→ map（AI 映射，≤2 轮有界修复）→
# transform（人工改映射后确定性重变换）→ resolve（逐行出预览+令牌）
# --------------------------------------------------------------------------
def _tmp_dir():
    """临时上传目录：动态跟随 cfgmod.data_dir()（测试隔离时不落进真实数据目录）。"""
    return os.path.join(cfgmod.data_dir(), "tmp_uploads")


MAX_SHEET_BYTES = 20 * 1024 * 1024
_SHEET_REPAIR_THRESHOLD = 0.2   # 失败行占比超过该值才触发修复轮（省 token：小毛病行级标出来就够）


def _sweep_tmp():
    """临时上传目录清理：2 小时前的文件删掉（导入完没用的表不留盘）。"""
    try:
        now = time.time()
        d = _tmp_dir()
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if os.path.isfile(p) and now - os.path.getmtime(p) > 7200:
                os.remove(p)
    except OSError:
        pass


def _load_tmp_sheet(ref, sheet_name=None):
    """按 ref 取回临时文件并解析工作表。ref 必须是 hex（防路径穿越）。"""
    if not re.fullmatch(r"[0-9a-f]{8,32}", str(ref or "")):
        raise SheetError("文件引用无效，请重新上传")
    d = _tmp_dir()
    for n in os.listdir(d) if os.path.isdir(d) else []:
        if n.startswith(str(ref)):
            with open(os.path.join(d, n), "rb") as f:
                wb = sheetmod.read_workbook(n, f.read())
            break
    else:
        raise SheetError("上传文件已过期（2 小时未用自动清理），请重新上传")
    sheets = wb["sheets"]
    if sheet_name:
        for s in sheets:
            if s["name"] == sheet_name:
                return s, wb
        raise SheetError("找不到工作表「%s」，现有：%s" % (sheet_name, "、".join(s["name"] for s in sheets)))
    return max(sheets, key=lambda s: len(s["rows"])), wb   # 默认取数据最多的表


def api_sheet_inspect(_q, body):
    up = body.get("_multipart") or {}
    f = up.get("file")
    if not isinstance(f, tuple) or not f[0]:
        return {"ok": False, "message": "没有收到文件（字段名应为 file）"}
    fname, data = f
    if len(data) > MAX_SHEET_BYTES:
        return {"ok": False, "message": "文件超过 20MB，请拆分后再导入"}
    try:
        wb = sheetmod.read_workbook(fname, data)
    except SheetError as e:
        return {"ok": False, "message": str(e)}
    ref = uuid.uuid4().hex
    try:
        d = _tmp_dir()
        os.makedirs(d, mode=0o700, exist_ok=True)
        cfgmod.secure_file(d, 0o700)
        _sweep_tmp()
        ext = os.path.splitext(fname)[1].lower() or ".bin"
        tmp_path = os.path.join(d, ref + ext)
        with open(tmp_path, "wb") as fo:
            fo.write(data)
        cfgmod.secure_file(tmp_path, 0o600)
    except OSError as e:
        return {"ok": False, "message": "文件暂存失败：%s" % e}
    sheets = []
    for s in wb["sheets"]:
        rows = s["rows"]
        sheets.append({
            "name": s["name"],
            "total_rows": len(rows),
            "total_cols": max((len(r) for r in rows), default=0),
            "truncated": bool(s.get("truncated")),
            "preview": [r[:12] for r in rows[:8]],
        })
    return {"ok": True, "ref": ref, "kind": wb["kind"], "sheets": sheets}


def api_sheet_map(_q, body):
    """AI 表头映射 + 一次确定性变换试跑；失败行占比高时带样本做一轮修复（LLM 总调用 ≤2）。"""
    if not llmmod.is_configured():
        return {"ok": False, "need_config": True,
                "message": "AI 映射需要模型：请先在「设置」里配置模型档案，或直接手动指定列映射。"}
    ref = body.get("ref")
    try:
        sheet, _ = _load_tmp_sheet(ref, body.get("sheet"))
    except SheetError as e:
        return {"ok": False, "message": str(e)}
    rows = sheet["rows"]
    if len(rows) < 2:
        return {"ok": False, "message": "表格里没有数据行（只有表头或空表）"}
    gd = sheetmod.grid_desc(rows)
    try:
        mapping = llmmod.map_sheet(sheet["name"], gd)
    except Exception as e:
        return {"ok": False, "message": "AI 映射失败：%s（可在下一步手动指定列映射）" % friendly(e)}
    tr = sheetmod.transform(rows, mapping)
    fails = [d for d in tr["drafts"] if d["problems"]]
    if fails and tr["drafts"] and len(fails) / len(tr["drafts"]) >= _SHEET_REPAIR_THRESHOLD:
        fs = sheetmod.failure_samples(rows, tr["drafts"], mapping)
        if fs:
            try:
                mapping2 = llmmod.map_sheet(sheet["name"], gd, extra=fs)
                tr2 = sheetmod.transform(rows, mapping2)
                if len([d for d in tr2["drafts"] if d["problems"]]) < len(fails):
                    mapping, tr = mapping2, tr2   # 修复轮确有改善才采纳
            except Exception:
                pass   # 修复轮失败不致命：第一轮结果 + 行级错误照样交付
    # 修复环 v2（P-C）：映射修复轮之后仍有问题行 → 修复 agent 只读取证给建议，
    # 高置信自动改，低置信进 suggestions。默认开启（≤10 行才有界）；失败不致命。
    repair = {"skipped": True}
    if body.get("repair", True) and cfgmod.agent_profile():
        try:
            from core import repair as repairmod
            erp = _erp()
            tr, repair = repairmod.repair_transform_result(
                tr, erp, operator=cfgmod.current_username() or "")
        except Exception as e:
            repair = {"skipped": True, "error": str(e)[:120]}
    return {"ok": True, "ref": ref, "sheet": sheet["name"], "mapping": mapping,
            "result": tr, "repair": repair}


def _run_sheet_repair_endpoint(body):
    """AI 修复需处理行（/api/sheet/repair）：确定性重变换 + 修复 agent + 写回。
    mapping 由前端带回（服务端无状态）；建议（低置信 fix）也一并返回供点选。"""
    ref = body.get("ref")
    mapping = body.get("mapping") or {}
    try:
        sheet, _ = _load_tmp_sheet(ref, body.get("sheet"))
        tr = sheetmod.transform(sheet["rows"], mapping)
    except SheetError as e:
        return {"ok": False, "message": str(e)}
    if not cfgmod.agent_profile():
        return {"ok": False, "need_config": True, "message": "AI 修复需要先配置模型档案。"}
    erp = _erp()
    from core import repair as repairmod
    tr, repair = repairmod.repair_transform_result(tr, erp, operator=cfgmod.current_username() or "")
    return {"ok": True, "ref": ref, "sheet": body.get("sheet") or "", "result": tr, "repair": repair}


def api_sheet_repair(_q, body):
    return _run_sheet_repair_endpoint(body)


def api_sheet_transform(_q, body):
    """人工确认/修改映射后重变换（确定性，零 LLM）。"""
    ref = body.get("ref")
    mapping = body.get("mapping") or {}
    try:
        sheet, _ = _load_tmp_sheet(ref, body.get("sheet"))
        tr = sheetmod.transform(sheet["rows"], mapping)
    except SheetError as e:
        return {"ok": False, "message": str(e)}
    return {"ok": True, "ref": ref, "sheet": body.get("sheet") or "", "result": tr}


def api_sheet_resolve(_q, body):
    """导入草稿逐行出预览 + 签令牌（shape 与 /api/parse 的 bills 对齐，前端同一套确认/提交流程）。"""
    items = body.get("drafts")
    if not isinstance(items, list) or not items:
        return {"ok": False, "message": "缺少导入草稿"}
    if len(items) > BATCH_MAX:
        return {"ok": False, "message": "一次最多导入 %d 行，请拆分文件" % BATCH_MAX}
    erp = _erp()
    for it in items:
        d0 = it.get("draft") if isinstance(it, dict) and isinstance(it.get("draft"), dict) else (
            it if isinstance(it, dict) else None)
        if not d0:
            continue
        ok_perm, reason_perm = _guard_v1_write(d0, erp)
        if not ok_perm:
            return {"ok": False, "message": reason_perm or "当前账号无权导入该单据"}
    bills = []
    for i, it in enumerate(items):
        d = it.get("draft") if isinstance(it, dict) and isinstance(it.get("draft"), dict) else (
            it if isinstance(it, dict) else None)
        if not d:
            continue
        _ot = draftmod.normalize_oper_time(d.get("oper_time"))
        if _ot == "":
            d["oper_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        elif _ot:
            d["oper_time"] = _ot
        preview = draftmod.resolve(d, erp)
        m = _confirm_meta("import", "导入行%s" % ((it.get("row_no") or i + 1) if isinstance(it, dict) else i + 1),
                          extra={"draft_resolved": d, "bill_index": i})
        try:
            preview["confirm_token"] = gatemod.issue(d, m)
        except gatemod.GateDuplicateError as e:
            return {"ok": False, "duplicate_committed": True, "message": str(e)}
        bills.append({"row_no": it.get("row_no") if isinstance(it, dict) else None,
                      "draft": d, "preview": preview, "confirm_token": preview["confirm_token"]})
    return {"ok": True, "count": len(bills), "bills": bills}


def api_resolve(_q, body):
    d = _pick_draft(body)
    if not d:
        return {"ok": False, "message": "缺少草稿数据"}
    _ot = draftmod.normalize_oper_time(d.get("oper_time"))
    if _ot == "":
        d["oper_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
    elif _ot:
        d["oper_time"] = _ot
    erp = _erp()
    ok_perm, reason_perm = _guard_v1_write(d, erp)
    if not ok_perm:
        return {"ok": False, "message": reason_perm or "当前账号无权生成该单据草稿"}
    preview = draftmod.resolve(d, erp)
    try:
        preview["duplicate"] = dedupemod.check(
            d, organ_id=(preview.get("party") or {}).get("id"))
    except Exception:
        preview["duplicate"] = {"hit": False, "skipped": True}
    meta_info = _confirm_meta((body.get("source") or "form").strip(),
                              extra={"draft_resolved": d})
    try:
        preview["confirm_token"] = gatemod.issue(d, meta_info)
    except gatemod.GateDuplicateError as e:
        return {"ok": False, "duplicate_committed": True, "message": str(e)}
    return {"ok": True, "draft": d, "preview": preview}


def api_bill_reverse(_q, body):
    """已写入单据 → 反向草稿（采购退货/销售退货）+ 一次性令牌；只出卡，不写库。

    这是「只做加法」边界内的冲销路径：原单不动，新增一张方向相反的单，
    由确认卡上的人决定是否真的写。前端在批量提交成功后按结果逐单调这里。
    """
    d = _pick_draft(body)
    if not d:
        return {"ok": False, "message": "缺少原单草稿（draft）"}
    out = reversemod.build(
        d,
        bill_no=str(body.get("bill_no") or "").strip(),
        reason=str(body.get("reason") or "退货/冲销").strip())
    if not out.get("ok"):
        return out
    erp = _erp()
    ok_perm, reason_perm = _guard_v1_write(out["draft"], erp)
    if not ok_perm:
        return {"ok": False, "message": reason_perm or "当前账号无权生成该反向单据草稿"}
    preview = draftmod.resolve(out["draft"], erp)
    preview["duplicate"] = {"hit": False, "skipped": True}
    meta_info = _confirm_meta("reverse", extra={"draft_resolved": out["draft"]})
    try:
        preview["confirm_token"] = gatemod.issue(out["draft"], meta_info)
    except gatemod.GateDuplicateError as e:
        return {"ok": False, "duplicate_committed": True, "message": str(e)}
    return {"ok": True, "draft": out["draft"], "preview": preview,
            "message": out["message"]}


def _erp_operator_log(erp, operator, d, res):
    """向 ERP /log/add 写操作日志，归因到真实登录者（原 ERP「日志」页按人可查）。"""
    biz = (getattr(draftmod, "BIZ_LABEL", {}) or {}).get(d.get("biz"), d.get("biz") or "")
    op = operator or cfgmod.current_username() or "管理员"
    content = "Talk2Stock 录单：操作人 %s，%s，单据编号 %s，金额 %s 元" % (
        op, biz, res.get("number") or "-", res.get("total") or "-")
    body = {
        "operation": "Talk2Stock 录单",
        "content": content[:490],
        "clientIp": "talk2stock-agent",
        "createTime": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": 0,
    }
    uid = cfgmod.current_erp_uid()
    if uid:
        body["userId"] = int(uid)
    # 注意：不要传 tenantId——jshERP 的租户拦截器会在 INSERT 里自动补 tenant_id，
    # 请求体再带一次会触发 "Column 'tenant_id' specified twice"（实测踩过）
    erp._req("/log/add", "POST", body)


#: v1 写路径的统一风险/按钮权限映射（与 perms.ACTION_BTN_REQUIRED 对齐）
_V1_KIND_META = {
    "bill.create": ("L1", "1"),
    "bill.update": ("L2", "1"),
    "bill.audit": ("L2", "2"),
    "bill.unaudit": ("L2", "7"),
    "bill.void": ("L3", "1"),
    "order.close": ("L2", "2"),
    "finance.create": ("L1", "1"),
    "finance.update": ("L2", "1"),
    "finance.audit": ("L2", "2"),
    "finance.unaudit": ("L2", "7"),
    "finance.void": ("L3", "1"),
    "master.create": ("L1", "1"),
    "master.update": ("L2", "1"),
    "master.toggle": ("L2", "1"),
}
_FALLBACK_BIZ_DOMAIN = {
    "purchase_in": "purchase", "purchase_return": "purchase",
    "sale_out": "sales", "sale_return": "sales",
    "other_in": "inventory", "other_out": "inventory",
}
_FINANCE_BIZ_ALIASES = {
    "money_in", "money_out", "item_in", "item_out", "giro", "advance_in",
    "收款", "付款", "收入", "支出", "转账", "收预付款",
}
_MASTER_ENTITY_ALIASES = {
    "customer", "supplier", "vendor", "member", "material", "product", "depot",
    "warehouse", "account", "客户", "供应商", "会员", "商品", "仓库", "账户",
}
_MASTER_L3_FIELDS = ("initialAmount", "beginNeedGet", "beginNeedPay")
_V1_OP_ALIASES = {
    "new": "create", "add": "create", "create": "create", "新建": "create", "新增": "create",
    "update": "update", "edit": "update", "modify": "update", "改单": "update",
    "修改": "update", "变更": "update",
    "audit": "audit", "approve": "audit", "审核": "audit", "复核": "audit",
    "unaudit": "unaudit", "unapprove": "unaudit", "反审核": "unaudit",
    "取消审核": "unaudit",
    "void": "void", "delete": "void", "cancel": "void", "作废": "void",
    "删除": "void", "红冲": "void",
    "close": "close", "order.close": "close", "结案": "close", "强制结案": "close",
    "toggle": "toggle", "enable": "toggle", "disable": "toggle", "启停": "toggle",
    "启用": "toggle", "停用": "toggle", "禁用": "toggle",
}


def _v1_biz_domain(biz, d=None):
    from core import perms as permsmod
    b = str(biz or "").strip()
    if b in _FALLBACK_BIZ_DOMAIN:
        return _FALLBACK_BIZ_DOMAIN[b]
    if b in getattr(permsmod, "BIZ_DOMAIN", {}):
        return permsmod.BIZ_DOMAIN[b]
    try:
        dom = permsmod.action_menu_domain(d or {})
        return dom if dom in ("purchase", "sales", "inventory") else ""
    except Exception:
        return ""


def _v1_kind_domain(kind, d, payload):
    if kind.startswith("finance."):
        return "finance"
    if kind.startswith("master."):
        return "master"
    from core import perms as permsmod
    biz = str((d or {}).get("biz") or (payload or {}).get("biz") or "").strip()
    dom = _v1_biz_domain(biz, d)
    if dom:
        return dom
    for src in (d, payload):
        try:
            dom = permsmod.action_menu_domain(src or {})
        except Exception:
            dom = ""
        if dom in ("purchase", "sales", "inventory"):
            return dom
    return ""


def _v1_action_spec(d):
    """把 v1 草稿/动作载荷归类成 {kind, risk, domain, btn}。

    识别顺序：显式 kind（含嵌套 action）→ 财务/主数据标记 → 单据 biz + 流转 op。
    返回 (spec, reason)：spec 为 None 时 reason 是拒绝原因（未知操作一律 fail-closed）。
    """
    if not isinstance(d, dict):
        return None, "草稿数据格式非法"
    from core import perms as permsmod
    url_payload = None
    if isinstance(d.get("action_draft"), dict):
        url_payload = d["action_draft"]
    elif isinstance(d.get("action"), dict):
        url_payload = d["action"]
    src = url_payload or d
    payload = src.get("payload") if isinstance(src.get("payload"), dict) else src

    def pick(keys):
        for obj in (src, d, payload):
            if not isinstance(obj, dict):
                continue
            for k in keys:
                v = obj.get(k)
                if v not in (None, ""):
                    return v
        return ""

    explicit_kind = str(src.get("kind") or d.get("kind") or "").strip()
    biz_raw = str(pick(("biz",)) or "").strip()
    if not explicit_kind and biz_raw in _V1_KIND_META:
        explicit_kind = biz_raw

    risk_override = str(pick(("risk",)) or "").strip().upper()
    if risk_override == "L4":
        return None, "L4 高危操作永久禁止"
    if risk_override and risk_override not in ("L1", "L2", "L3"):
        return None, "非法风险等级：%s" % risk_override

    def _finish(kind, risk, domain, btn):
        # 客户端显式标 L3 只能升级不能降级（防伪造 L1 绕过管理员门禁）
        order = {"L1": 1, "L2": 2, "L3": 3}
        if risk_override and order[risk_override] > order[risk]:
            risk = risk_override
        fields = pick(("fields", "changes"))
        if (kind in ("master.create", "master.update") and isinstance(fields, dict)
                and any(k in fields for k in _MASTER_L3_FIELDS)
                and order[risk] < 3):
            risk = "L3"
        return {"kind": kind, "risk": risk, "domain": domain, "btn": btn}, ""

    if explicit_kind:
        if explicit_kind not in _V1_KIND_META:
            return None, "未登记权限映射的操作类型：%s" % explicit_kind
        risk, btn = _V1_KIND_META[explicit_kind]
        return _finish(explicit_kind, risk, _v1_kind_domain(explicit_kind, d, payload), btn)

    ftype = str(pick(("ftype", "finance_type")) or "").strip()
    entity = str(pick(("entity", "master_type", "master")) or "").strip()
    op_raw = pick(("op", "operation", "flow", "action_type", "action"))
    if isinstance(op_raw, (dict, list)):
        op_raw = ""
    op = str(op_raw or "").strip().lower()
    op = _V1_OP_ALIASES.get(op, op)

    finance_types = getattr(erpmod, "FINANCIAL_TYPES", {}) or {}
    biz_low = biz_raw.lower()
    is_finance = (ftype in finance_types or biz_raw in _FINANCE_BIZ_ALIASES
                  or biz_low in _FINANCE_BIZ_ALIASES
                  or biz_low.startswith("finance")
                  or str(op_raw).startswith("finance."))
    entity_key = entity.lower() if entity else ""
    is_master = bool(entity) or biz_raw in _MASTER_ENTITY_ALIASES \
        or biz_low in _MASTER_ENTITY_ALIASES or biz_low.startswith("master") \
        or (entity_key in _MASTER_ENTITY_ALIASES) \
        or (isinstance(payload, dict) and isinstance(payload.get("entity"), str)
            and payload.get("entity").lower() in _MASTER_ENTITY_ALIASES)

    if is_master:
        if op and op not in ("create", "update", "toggle"):
            return None, "主数据不支持的操作类型：%s" % op
        if not op:
            changes = pick(("changes",))
            has_target = pick(("id", "name", "target_name")) not in (None, "")
            has_flag = pick(("enabled", "status")) not in (None, "")
            if changes or (has_target and not pick(("fields",))):
                op = "toggle" if (has_flag and not changes) else "update"
            else:
                op = "create"
        kind = "master." + op
        risk, btn = _V1_KIND_META[kind]
        return _finish(kind, risk, "master", btn)

    if is_finance:
        if not op:
            changes = pick(("changes", "rows", "header_ops", "item_ops"))
            has_number = pick(("number", "bill_no", "id")) not in (None, "")
            op = "update" if (has_number and changes) else "create"
        if op not in ("create", "update", "audit", "unaudit", "void"):
            return None, "财务单不支持的操作类型：%s" % op
        kind = "finance." + op
        risk, btn = _V1_KIND_META[kind]
        return _finish(kind, risk, "finance", btn)

    if op in ("create", "update", "audit", "unaudit", "void", "close"):
        kind = "order.close" if op == "close" else "bill." + op
    elif op:
        return None, "未登记权限映射的操作类型：%s" % op
    else:
        kind = "bill.create"
    risk, btn = _V1_KIND_META[kind]
    return _finish(kind, risk, _v1_biz_domain(biz_raw, d), btn)


def _will_create_master(d, erp):
    """单据草稿是否会在 commit 时自动新建主数据（往来单位/仓库/商品）。"""
    if erp is None or not isinstance(d, dict):
        return False
    try:
        biz = str(d.get("biz") or "")
        party = str(d.get("party") or "").strip()
        if party:
            party_type = "客户"
            bt = (getattr(erpmod, "BILL_TYPES", {}) or {}).get(biz)
            if bt and len(bt) > 2 and bt[2]:
                party_type = bt[2]
            elif biz.startswith("purchase") or biz == "other_in":
                party_type = "供应商"
            row, kind = erp.find_party(party, party_type)
            if not row and kind == "none":
                return True
        depot = str(d.get("depot") or "").strip()
        if depot:
            row, kind = erp.find_depot(depot)
            if not row and kind == "none":
                return True
        for it in d.get("items") or []:
            if not isinstance(it, dict):
                continue
            mid = it.get("material_id")
            if mid not in (None, ""):
                fn = getattr(erp, "material_by_id", None)
                if callable(fn):
                    try:
                        if not fn(mid):
                            return True
                    except Exception:
                        pass
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            row, kind = erp.find_material(name)
            if not row and kind == "none":
                return True
    except Exception:
        return False
    return False


def _v1_parse_precheck():
    """解析/起草端点前置门禁：已登录成员至少要有任一单据域的 btn:1，避免无权限
    成员先烧 LLM/图片 token 再被逐单拦截（免登录/管理员直接放行）。"""
    login = cfgmod.current_request_user()
    role = cfgmod.current_role()
    if not login or role == "admin":
        return True, ""
    from core import perms as permsmod
    try:
        pctx = permsmod.resolve_permissions(erp=_erp())
    except Exception as e:  # noqa: BLE001
        return False, "权限校验失败，已拒绝：%s" % friendly(e)
    if pctx.is_admin:
        return True, ""
    for dom in ("purchase", "sales", "inventory"):
        if pctx.has_btn("1", domain=dom):
            return True, ""
    return False, "当前账号缺少单据新增权限（按钮 1）"


def _guard_v1_write(d, erp=None):
    """v1 写路径统一权限门：风险等级 + 按钮权限 + 行级数据权限 + 主数据代建权限。

    覆盖单据新建/修改/审核/反审核/作废/结案、财务单（收付款/转账/收入支出）、
    主数据（客户/供应商/商品/仓库/账户/会员的新建/修改/启停）；L3 仅限管理员。
    权限解析失败 fail-closed；成员缺按钮权限或数据范围不符一律拒绝。
    """
    from core import perms as permsmod
    spec, why = _v1_action_spec(d)
    if not spec:
        return False, why or "无法识别的写入类型"
    try:
        pctx = permsmod.resolve_permissions(erp=erp)
    except Exception as e:  # noqa: BLE001
        return False, "权限校验失败，已拒绝写入：%s" % str(e)[:80]
    if pctx is None:
        return False, "权限校验失败，已拒绝写入"
    kind, risk, domain, btn = spec["kind"], spec["risk"], spec["domain"], spec["btn"]

    if risk == "L3":
        if not pctx.is_admin:
            return False, "L3 高危操作仅限管理员执行"
        if pctx.login == "__noauth__":
            try:
                cfg = cfgmod.omni_config()
            except Exception:
                cfg = {}
            if not cfg.get("allow_l3_without_auth"):
                return False, "L3 高危操作要求已登录的管理员（当前为免登录模式）"
    if not pctx.is_admin:
        if risk in ("L2", "L3") and pctx.degraded:
            return False, "当前账号权限不足，无法执行 %s 变更操作" % risk
        if btn and not pctx.has_btn(btn, domain=domain or None):
            note = "（%s 域）" % domain if domain else ""
            return False, "当前账号缺少该操作所需的 jshERP 功能权限（按钮 %s）%s" % (btn, note)

    # 行级仓库/往来单位范围（受限成员；解析失败 fail-closed）
    if not pctx.is_admin and (pctx.depot_flag or pctx.customer_flag):
        depot_id = organ_id = None
        try:
            dep = d.get("depot") or ""
            if dep and erp is not None:
                row, _ = erp.find_depot(str(dep))
                depot_id = (row or {}).get("id")
            party = d.get("party") or ""
            if party and erp is not None:
                for ptype in ("客户", "会员", "供应商"):
                    row, _ = erp.find_party(str(party), ptype)
                    if row and row.get("id"):
                        organ_id = row.get("id")
                        break
        except Exception:  # noqa: BLE001
            if pctx.restricted and (d.get("depot") or d.get("party")):
                return False, "无法校验仓库/往来单位数据权限，已拒绝写入"
        biz = str(d.get("biz") or "")
        is_customer = (biz.startswith("sale") or biz in _FINANCE_BIZ_ALIASES
                       and biz in ("money_in", "item_in", "advance_in", "收款", "收入", "收预付款"))
        ok, reason = permsmod.check_rest_params(
            pctx, depot_id=depot_id, organ_id=organ_id, is_customer=is_customer)
        if not ok:
            return False, reason or "无权写入该仓库/往来单位的单据"

    # 主数据新建权限：草稿 commit 会自动 ensure_party/ensure_depot/ensure_material
    if kind == "bill.create" and not pctx.is_admin:
        if not pctx.has_btn("1", domain="master") and _will_create_master(d, erp):
            return False, "该单据将新建主数据（往来单位/仓库/商品），当前账号缺少主数据新增权限（按钮 1）"
    return True, ""


def api_commit(_q, body):
    d = _pick_draft(body)
    if not d:
        return {"ok": False, "message": "缺少草稿数据"}
    token = (body.get("confirm_token") or "").strip()
    source = (body.get("source") or "").strip()
    raw_text = (body.get("raw_text") or "").strip()
    operator = (body.get("_operator") or "").strip()[:40]
    ok, meta, reason = gatemod.check(token, d)
    if not ok:
        # 闸门拒绝：不写库，记录审计（这正是「未经确认写入为 0」的取证位置）
        gatemod.log_rejected(reason, d, source=source, raw_text=raw_text, operator=operator)
        return {"ok": False, "need_confirm": True, "message": reason}
    erp = _erp()
    ok_perm, reason_perm = _guard_v1_write(d, erp)
    if not ok_perm:
        gatemod.log_rejected(reason_perm or "越权写入", d, source=source,
                             raw_text=raw_text, operator=operator)
        return {"ok": False, "message": reason_perm or "无权写入该仓库/往来单位的单据"}
    res = draftmod.commit(d, erp)
    if not res.get("ok") and not res.get("message"):
        res["message"] = "写入失败，请检查数据后重试"
    if res.get("ok"):
        diff = gatemod.diff_drafts(meta.get("draft_resolved") or {}, d)
        gatemod.log_write(meta, d, res, diff=diff, source=source, raw_text=raw_text, operator=operator)
        # 习惯沉淀（P-B）：确认写入的单据成为操作员的默认值记忆，供校验 agent 补
        # 默认仓/历史价。失败静默——记忆是增益不是依赖。
        try:
            from core import habits as habitsmod
            habitsmod.record(operator, d, res)
        except Exception:
            pass
        try:
            from core import daily as dailymod
            dailymod.invalidate()
        except Exception:
            pass
        # ERP 侧留痕：往 ERP 自带日志模块写一条「谁通过 Talk2Stock 录的单」。
        # 单据 creator 跟写入 token 走（= 服务账号，ERP 机制限制），但日志按
        # userId 展示操作人——成员登录时其 ERP userId 已签进会话令牌。
        # 留痕失败不阻断业务（Agent 侧 audit.jsonl 有完整记录），静默即可。
        try:
            _erp_operator_log(erp, operator, d, res)
        except Exception:
            pass
        try:
            from core import events as eventsmod
            eventsmod.emit("bill.committed", {"number": res.get("number", ""), "biz": d.get("biz", ""), "operator": operator})
        except Exception:
            pass
    # 写库后主数据/单据可能变了，清缓存让下次预览和看板拿到最新
    try:
        erp.invalidate("")
    except Exception:
        pass
    try:
        from core import report as reportmod
        reportmod.invalidate()
    except Exception:
        pass
    try:
        from core import procurement as pmod
        pmod.invalidate()
    except Exception:
        pass
    try:
        dedupemod.invalidate()   # 刚写入的单不能在下一次出卡时被当成历史重复
    except Exception:
        pass
    return res


MAX_ASK_CHARS = 1000   # 与多单起草共用上限：一个输入框，不再按入口改写业务描述


def _ask_text_guard(text):
    if not text:
        return {"ok": False, "message": "请输入问题，例如「可乐还有多少库存？」"}
    if len(text) > MAX_ASK_CHARS:
        return {"ok": False, "message":
                "问题太长了（%d 字）——单次最多 %d 字，多个问题请拆开问" % (len(text), MAX_ASK_CHARS)}
    return None


def _ask_attachment_files(fields, erp):
    """把 multipart 里的 file0..fileN 变成附件目录；同时代理 ERP 附件上传。"""
    from core import attachments as attachmod
    out = []
    keys = sorted((k for k in fields if re.fullmatch(r"file\d+", k)),
                  key=lambda k: int(k[4:]))
    for key in keys[:attachmod.MAX_ATTACHMENTS]:
        up = fields.get(key)
        if not isinstance(up, tuple) or len(up) != 2 or not up[1]:
            continue
        name, data = up
        name = os.path.basename(name or "附件")
        if len(data) > attachmod.MAX_ATTACHMENT_BYTES:
            out.append({"name": name, "kind": "unsupported", "size": len(data),
                        "error": "文件超过 8MB", "path": None})
            continue
        fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(name)[1][:12])
        path = None
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            item = attachmod.inspect_file(name, data, temp_path=tmp)
            # ERP 上传白名单不收 csv/tsv/md；内容不变，用受支持的 .txt 载体入库，
            # 草稿卡和消息气泡仍显示原文件名。
            ext = os.path.splitext(name)[1].lower()
            upload_ext = ext if ext in (".gif", ".jpg", ".jpeg", ".png", ".pdf", ".txt",
                                        ".docx", ".xlsx", ".xlsm", ".doc", ".xls") else ".txt"
            if upload_ext != os.path.splitext(tmp)[1].lower():
                renamed = tmp + upload_ext
                os.replace(tmp, renamed)
                tmp = renamed
            try:
                path = erp.upload_file(tmp, "bill")
            except Exception as e:
                item["error"] = (item.get("error") or "") + "；附件入库失败：%s" % str(e)[:80]
            item["path"] = path
            out.append(item)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return out


def api_ask_files(_q, body):
    """带附件的统一会话：file0..fileN 一次多选，Agent 按描述分配附件。"""
    fields = body.get("_multipart") or {}
    text = str(fields.get("text") or "").strip()
    if len(text) > MAX_ASK_CHARS:
        return {"ok": False, "message": "消息太长了（最多 %d 字），附件可单独发送" % MAX_ASK_CHARS}
    if not llmmod.is_configured():
        return {"ok": False, "need_config": True,
                "message": "尚未配置 AI 模型，请先在「设置」里添加。"}
    try:
        history = json.loads(fields.get("history") or "[]")
        draft = json.loads(fields.get("draft") or "null")
        previous_actions = json.loads(fields.get("previous_actions") or "null")
    except Exception:
        history, draft, previous_actions = [], None, None
    if not isinstance(history, list):
        history = []
    erp = _erp()
    items = _ask_attachment_files(fields, erp)
    if not items:
        return {"ok": False, "message": "没有收到可读取的附件"}
    if not text:
        names = "、".join(a.get("name") or "附件" for a in items)
        text = "请识别这些附件（%s），按内容生成待确认草稿。" % names
    from core import ask as askmod
    return askmod.ask(text, erp, history=history, previous_draft=draft,
                      previous_actions=previous_actions, attachments=items)


def api_ask(_q, body):
    """统一会话：模型决定查询、起草、澄清或纠错；真实写入仍走确认接口。"""
    text = (body.get("text") or "").strip()
    guard = _ask_text_guard(text)
    if guard:
        return guard
    if not llmmod.is_configured():
        return {"ok": False, "need_config": True,
                "message": "尚未配置 AI 模型，请点右上角「设置」添加。"}
    erp = _erp()
    from core import ask as askmod
    return askmod.ask(text, erp, history=body.get("history"),
                      images=body.get("images"), previous_draft=body.get("draft"),
                      plan_override=body.get("plan_override"),
                      previous_actions=body.get("previous_actions"),
                      previous_action=body.get("previous_action"))


def api_alerts(_q, _body):
    """主动预警（纯规则零 LLM）：负库存/低库存/应收集中/大额单。"""
    from core import insight as insmod
    return insmod.alerts(_erp())


def api_insight(_q, _body):
    """经营洞察：规则事实 + LLM 组织语言（未配置模型/不接地自动退规则模板）。"""
    from core import insight as insmod
    return insmod.insights(_erp())


def api_daily_report(_q, _body):
    """每日经营日报数据包（图文卡渲染交给前端）。"""
    from core import insight as insmod
    return insmod.daily_report(_erp())


def api_daily_agent(_q, _body):
    """老板日报 agent（P-D）：当日懒触发 + 缓存；仅管理员（老板视角）。"""
    from core import daily as dailymod
    return dailymod.morning_report(_erp(), operator=cfgmod.current_username() or "")


def api_daily_regenerate(_q, _body):
    """强制重跑日报 agent（管理员门禁在 _handle 层）。"""
    from core import daily as dailymod
    return dailymod.morning_report(_erp(), operator=cfgmod.current_username() or "", force=True)


def api_procurement_suggest(q, _body):
    """智能采购建议（只读、零 LLM）：确定性算法算出建议量，前端表格直读。"""
    from core import procurement as pmod
    days = (q.get("days") or [""])[0].strip()
    cover = (q.get("cover_days") or [""])[0].strip()

    def _int(v):
        try:
            return int(v) if v else None
        except ValueError:
            return None

    res = pmod.suggest(_erp(), days=_int(days), cover_days=_int(cover))
    return res


def api_procurement_draft(_q, body):
    """把采购建议转成采购入库单草稿（只出草稿，不写库）。

    数量一律由服务端重算：请求只接受要采购的 material_id 列表（前端勾选），
    不接受客户端传数量——否则草稿里的数就脱离了可复算的算法口径。
    """
    from core import procurement as pmod
    erp = _erp()
    ok_perm, reason_perm = _guard_v1_write(
        {"biz": "purchase_in", "party": "", "depot": "", "items": []}, erp)
    if not ok_perm:
        return {"ok": False, "message": reason_perm or "当前账号无权生成采购草稿"}
    res = pmod.suggest(erp)
    if not res.get("ok"):
        return res
    only = body.get("only") if isinstance(body, dict) else None
    if only is not None and not isinstance(only, list):
        return {"ok": False, "message": "only 应为 material_id 数组"}
    out = pmod.to_drafts(res, erp, only=only)
    if isinstance(out, dict) and out.get("ok"):
        for b in out.get("bills") or []:
            d = (b or {}).get("draft") if isinstance(b, dict) else None
            if not isinstance(d, dict):
                continue
            ok2, reason2 = _guard_v1_write(d, erp)
            if not ok2:
                return {"ok": False, "message": reason2 or "当前账号无权生成采购草稿"}
    return out


def api_diagnose(_q, _body):
    """AI 经营诊断（同步版）：多步调查 + 调查链校验。"""
    from core import diagnosis as dmod
    return dmod.diagnose(_erp(), operator=cfgmod.current_username() or "")


def api_usage(_q, _body):
    """今日 LLM 用量汇总（usage.jsonl 聚合），供成本卡展示。"""
    return {"ok": True, "usage": llmmod.usage_summary()}


def api_conversations_list(q, _body):
    """问答会话（侧栏）：无 id 回列表摘要；带 id 回完整消息。"""
    from core import conversations as convmod
    login = cfgmod.current_request_user() or "local"
    cid = (q.get("id") or [""])[0].strip()
    if cid:
        item = convmod.get_item(login, cid)
        if item is None:
            return {"ok": False, "message": "会话不存在或已删除"}
        return {"ok": True, "item": item}
    return {"ok": True, **convmod.list_items(login)}


def api_conversations_post(_q, body):
    """会话写入：upsert（每轮结束后覆盖）/ delete / rename。"""
    from core import conversations as convmod
    login = cfgmod.current_request_user() or "local"
    action = (body.get("action") or "upsert").strip()
    cid = (body.get("id") or "").strip()
    if action in ("delete", "rename") and not cid:
        return {"ok": False, "message": "缺少会话 id"}
    if action == "delete":
        convmod.delete(login, cid)
        return {"ok": True, **convmod.list_items(login)}
    if action == "rename":
        item = convmod.rename(login, cid, body.get("title") or "")
        if item is None:
            return {"ok": False, "message": "会话不存在"}
        return {"ok": True, "item": item, **convmod.list_items(login)}
    turns = body.get("turns")
    if not isinstance(turns, list):
        return {"ok": False, "message": "turns 必须是数组"}
    item = convmod.upsert(login, cid, body.get("title") or "", turns,
                          activate=body.get("activate", True) is not False)
    return {"ok": True, "item": item}


def _bill_total_sql():
    """全部单据数（直查 DB，带 tenant_id 过滤，绕过 REST 列表的翻页上限）。不可达返回 None。"""
    try:
        from core import ledger as ledgermod
        ops = ledgermod.ops_counts()
        return ops.get("bill_total") if ops else None
    except Exception:
        return None


def api_dashboard(q, _body):
    from core import report as reportmod
    lite = (q.get("lite") or [""])[0].strip().lower() in ("1", "true", "yes")
    out = reportmod.dashboard(_erp(), lite=lite)
    if isinstance(out, dict) and out.get("ok"):
        out.setdefault("bill_total", _bill_total_sql())
    return out


def api_history(q, _body):
    """最近录单：读审计日志里 commit_ok 的记录（只读），供「最近录单」卡片展示。
    只回传白名单字段，不带草稿全量与提示词指纹。
    尾部块读：从文件末尾反向取块，读够 limit 条即停——审计文件增长后不再全量扫。"""
    try:
        limit = min(max(int((q.get("limit") or ["30"])[0]), 1), 100)
    except Exception:
        limit = 30
    path = os.path.join(cfgmod.data_dir(), "audit.jsonl")
    if not os.path.isfile(path):
        return {"ok": True, "items": []}
    recs = []
    CHUNK = 64 * 1024
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            pos = size
            buf = b""
            while pos > 0 and len(recs) < limit:
                step = min(CHUNK, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
                # 反向块读：还没到文件头时，块首可能是截断的残行，按首个换行符拆开留给下一轮拼接
                if pos > 0:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        continue
                    buf, block = buf[:nl], buf[nl + 1:]
                else:
                    block, buf = buf, b""
                for line in reversed(block.decode("utf-8", "replace").splitlines()):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("event") == "commit_ok":
                        recs.append(rec)
                        if len(recs) >= limit:
                            break
    except Exception as e:
        return {"ok": False, "message": friendly(e)}
    recs = recs[:limit]
    out = []
    for rec in recs:                                  # 尾读天然新→旧，最新在前
        d = rec.get("draft") or {}
        r = rec.get("result") or {}
        out.append({
            "ts": rec.get("ts", ""),
            "source": rec.get("source", ""),
            "raw_text": rec.get("raw_text", ""),
            "model": rec.get("model", ""),
            "number": r.get("number", ""),
            "total": r.get("total", 0),
            "biz_label": r.get("biz_label", ""),
            "created": r.get("created", []) or [],
            "party": d.get("party", ""),
            "depot": d.get("depot", ""),
            "items": [{"name": (it or {}).get("name", ""), "qty": (it or {}).get("qty"),
                       "unit": (it or {}).get("unit", ""), "price": (it or {}).get("price")}
                      for it in (d.get("items") or [])[:20]],
            "changed": [x.get("field") for x in (rec.get("diff") or [])],
        })
        if len(out) >= limit:
            break
    return {"ok": True, "items": out}


def _parse_multipart(ctype, body):
    """极简 multipart/form-data 解析——cgi 模块在 Python 3.13 已移除（PEP 594），
    本机/新环境 /api/upload 必坏，改为纯手写。文件字段 → (文件名, bytes)，
    普通字段 → str。二进制 payload 按字节精确截取（不 strip 内容本身）。"""
    m = re.search(r'boundary="?([^";]+)"?', ctype or "")
    if not m:
        return {}
    boundary = ("--" + m.group(1)).encode("utf-8")
    out = {}
    for part in body.split(boundary)[1:]:
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        if part in (b"--", b"--\r\n", b"--\n"):
            break   # 终止边界
        if part.endswith(b"\r\n"):
            part = part[:-2]
        elif part.endswith(b"\n"):
            part = part[:-1]
        head, _, payload = part.partition(b"\r\n\r\n")
        disp = ""
        for line in head.decode("utf-8", "replace").split("\r\n"):
            k, _, v = line.partition(":")
            if k.strip().lower() == "content-disposition":
                disp = v.strip()
                break
        name_m = re.search(r'name="([^"]*)"', disp)
        if not name_m:
            continue
        name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', disp)
        if file_m:
            out[name] = (file_m.group(1), payload)
        else:
            out[name] = payload.decode("utf-8", "replace").strip()
    return out


def api_upload(q, body):
    """代理 ERP 附件上传：接收 multipart 文件，暂存后调 erp.upload_file。
    请求体为 multipart/form-data（字段 file + 可选 biz），由 _handle 解析后传入。
    """
    up = body.get("_upload") if isinstance(body, dict) else None
    if not up or not up.get("file_path"):
        return {"ok": False, "message": "没有收到文件"}
    biz = (up.get("biz") or "bill").strip()
    if biz not in ("bill", "financial", "material"):
        return {"ok": False, "message": "文件分类非法（应为 bill/financial/material）"}
    try:
        fpath = up["file_path"]
        fname = str(up.get("filename") or os.path.basename(fpath) or "")
        try:
            size = os.path.getsize(fpath)
        except OSError:
            size = 0
        if size > MAX_UPLOAD_BYTES:
            return {"ok": False, "message": "文件超过 %dMB 上限" % (MAX_UPLOAD_BYTES // (1024 * 1024))}
        try:
            with open(fpath, "rb") as f:
                data_chk = f.read(MAX_UPLOAD_BYTES + 1)
            ok_u, _code_u, msg_u = _validate_upload(fname, data_chk)
            if not ok_u:
                return {"ok": False, "message": msg_u}
        except OSError:
            pass
        erp = _erp()
        path = erp.upload_file(fpath, biz)
        return {"ok": True, "path": path, "name": up.get("filename", "")}
    except Exception as e:
        return {"ok": False, "message": friendly(e)}
    finally:
        # 清理临时文件
        try:
            if up.get("tmp") and os.path.isfile(up["file_path"]):
                os.remove(up["file_path"])
        except Exception:
            pass


# --------------------------------------------------------------------------
# Omni v5 新增接口（/api/v2/*）
# --------------------------------------------------------------------------
def api_v2_omni_status(_q, _body):
    from core import perms as permsmod
    from core import tools as toolsmod
    from core.tools import v8_facade as facademod
    toolsmod.ensure_loaded()
    cfg = cfgmod.omni_config()
    pctx = permsmod.resolve_permissions()
    return {
        "ok": True,
        "omni": cfg,
        "tool_count": len(toolsmod.REGISTRY.all_specs()),
        "facade_tool_count": len(facademod.V8_FACADE_SPECS),
        "permissions": pctx.to_dict(),
    }


def api_v2_tools(q, _body):
    from core import perms as permsmod
    from core import tools as toolsmod
    from core.tools import v8_facade as facademod
    toolsmod.ensure_loaded()
    cfg = cfgmod.omni_config()
    pctx = permsmod.resolve_permissions()
    dom = ((q.get("domain") or [""])[0] or "").strip()
    specs = toolsmod.REGISTRY.all_specs()
    items = []
    for sp in specs:
        if dom and sp.domain != dom:
            continue
        allowed, reason = permsmod.check_tool_allowed(sp, perm_ctx=pctx, omni_cfg=cfg)
        items.append({
            "name": sp.name, "domain": sp.domain, "desc": sp.desc,
            "risk": sp.risk, "read_only": sp.read_only, "core": sp.core,
            "allowed": allowed, "reason": reason,
        })
    fd = facademod.facade_directory(perm_ctx=pctx, omni_cfg=cfg)
    return {"ok": True, "count": len(items), "tools": items,
            "registry_count": len(items), "facade_count": fd.get("facade_count", 0),
            "facade_tools": fd.get("facade_tools", []), "visual_domains": fd.get("visual_domains", [])}


def api_v2_action_resolve(_q, body):
    from core import actions as actmod
    from core import perms as permsmod
    kind = str(body.get("kind") or "").strip()
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    if not kind:
        return {"ok": False, "message": "缺少 action kind"}
    erp = _erp()
    pctx = permsmod.resolve_permissions(erp=erp)
    action = actmod.resolve_action(kind, payload, erp=erp)
    return actmod.prepare_action(
        action,
        meta={"source": str(body.get("source") or "api_v2"), "operator": cfgmod.current_username() or ""},
        perm_ctx=pctx,
    )


def api_v2_action_commit(_q, body):
    from core import actions as actmod
    from core import perms as permsmod
    from core import scheduler as schedmod
    action = body.get("action") or body.get("action_draft")
    token = str(body.get("confirm_token") or "").strip()
    confirm_code = str(body.get("confirm_code") or "").strip()
    task_id = str(body.get("task_id") or "").strip()
    if not isinstance(action, dict) or not action.get("kind"):
        return {"ok": False, "message": "缺少有效 action_draft"}
    erp = _erp()
    pctx = permsmod.resolve_permissions(erp=erp)
    res = actmod.execute_action(
        token, action, erp=erp, confirm_code=confirm_code,
        source=str(body.get("source") or "api_v2"),
        raw_text=str(body.get("raw_text") or ""),
        operator=str(body.get("_operator") or cfgmod.current_username() or ""),
        role=cfgmod.current_role() or ("admin" if not cfgmod.current_request_user() else "member"),
        perm_ctx=pctx,
    )
    if res.get("ok") and task_id:
        try:
            schedmod.mark_status(task_id, "committed", res)
        except Exception:
            pass
    return res


def api_v2_action_commit_batch(_q, body):
    """批量提交多张 v2 ActionDraft（顺序执行、逐单过 Gate v2 与防重登记）。"""
    from core import actions as actmod
    from core import perms as permsmod
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return {"ok": False, "committed": 0, "failed": 0, "results": [],
                "message": "缺少批量提交数据（items）"}
    if len(items) > BATCH_MAX:
        return {"ok": False, "committed": 0, "failed": 0, "results": [],
                "message": "一次最多批量提交 %d 张草稿" % BATCH_MAX}
    erp = _erp()
    pctx = permsmod.resolve_permissions(erp=erp)
    operator = str(body.get("_operator") or cfgmod.current_username() or "")
    role = cfgmod.current_role() or ("admin" if not cfgmod.current_request_user() else "member")
    source = str(body.get("source") or "api_v2_batch")
    raw_text = str(body.get("raw_text") or "")
    committed = 0
    failed = 0
    results = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            failed += 1
            results.append({"slot_index": idx, "ok": False, "bill_no": "",
                            "message": "条目格式无效", "error": "条目必须是对象"})
            continue
        slot_index = it.get("slot_index", idx)
        action = it.get("action_draft") or it.get("action")
        token = str(it.get("confirm_token") or "").strip()
        confirm_code = str(it.get("confirm_code") or "").strip()
        if not isinstance(action, dict) or not action.get("kind"):
            failed += 1
            results.append({"slot_index": slot_index, "ok": False, "bill_no": "",
                            "message": "缺少有效 action_draft", "error": "缺少有效 action_draft"})
            continue
        res = actmod.execute_action(
            token, action, erp=erp, confirm_code=confirm_code,
            source=source, raw_text=str(it.get("raw_text") or raw_text),
            operator=operator, role=role, perm_ctx=pctx,
        )
        ok_item = bool(res.get("ok"))
        bill_no = str(res.get("number") or res.get("bill_no") or "")
        msg = str(res.get("message") or ("已提交" if ok_item else "提交失败"))
        if ok_item:
            committed += 1
            results.append({"slot_index": slot_index, "ok": True, "bill_no": bill_no,
                            "message": msg, "error": ""})
        else:
            failed += 1
            results.append({"slot_index": slot_index, "ok": False, "bill_no": bill_no,
                            "message": msg, "error": msg})
    return {
        "ok": failed == 0,
        "committed": committed,
        "failed": failed,
        "results": results,
    }


# --------------------------------------------------------------------------
# Omni v6 · WP-5 U1：零信任补丁 /api/v2/action/patch 与真行级合并 /api/v2/action/refresh
# --------------------------------------------------------------------------
_V2_DROP_KEYS = ("confirm_token", "before", "before_hash", "risk", "confirm_code", "diff",
                 "dedupe_hits", "ops")


def _v2_clean_draft(action):
    """零信任：剥离客户端可伪造 / 不该回传的服务端字段（risk/before/confirm_* 一律重算）。"""
    if not isinstance(action, dict):
        return {}
    out = dict(action)
    for k in _V2_DROP_KEYS:
        out.pop(k, None)
    return out


def _v2_rebuild_payload(draft):
    """refresh 用：按 kind 重建可重解析的 payload（保留 ops 行级编辑意图）。"""
    kind = str((draft or {}).get("kind") or "")
    src = dict((draft or {}).get("payload") or {})
    target = dict((draft or {}).get("target") or {})
    ops = (draft or {}).get("ops") if isinstance((draft or {}).get("ops"), dict) else {}
    reason_top = (draft or {}).get("reason")
    if kind.endswith(".update") and (ops.get("header_ops") or ops.get("item_ops")):
        payload = {}
        for k in ("number", "numbers", "bill_no", "id", "ids", "entity", "name"):
            v = src.get(k) if src.get(k) not in (None, "") else target.get(k)
            if v not in (None, ""):
                payload[k] = v
        if ops.get("header_ops"):
            payload["header_ops"] = ops["header_ops"]
        if ops.get("item_ops"):
            payload["item_ops"] = ops["item_ops"]
        reason = src.get("reason") or reason_top
        if reason:
            payload["reason"] = reason
        return payload
    if reason_top and not src.get("reason"):
        # 流转类（audit/unaudit/void/order.close）reason 可能在草稿顶层，补回 payload，
        # 否则 Clarification Gate 会误判缺 reason（WP-6 静态审计发现）。
        src = dict(src)
        src["reason"] = reason_top
    return src


def api_v2_action_patch(_q, body):
    """零信任补丁：丢弃客户端 before/risk/confirm_code/diff，L2/L3 必现查 live_before 重算后重签。"""
    from core import actions as actmod
    from core import perms as permsmod
    from core.actions.base import is_clarification

    action = body.get("action") or body.get("action_draft")
    edits = body.get("edits") if isinstance(body.get("edits"), dict) else {}
    if not isinstance(action, dict) or not action.get("kind"):
        return {"ok": False, "message": "缺少有效 action_draft"}
    if not edits:
        return {"ok": False, "message": "缺少 edits（没有可提交的改动）"}
    erp = _erp()
    draft = _v2_clean_draft(action)
    try:
        patched = actmod.patch_action(draft, edits, erp=erp)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    if is_clarification(patched):
        return {"ok": True, "status": "needs_clarification", "clarification": patched,
                "action": None, "confirm_token": ""}
    risk = str(patched.get("risk") or "L1").upper()
    pctx = permsmod.resolve_permissions(erp=erp, force=risk in ("L2", "L3"))
    prep = actmod.prepare_action(
        patched,
        meta={"source": str(body.get("source") or "action_patch"),
              "operator": cfgmod.current_username() or ""},
        perm_ctx=pctx,
    )
    if not prep.get("ok"):
        return {"ok": False, "message": prep.get("message") or "补丁校验失败",
                "errors": prep.get("errors") or [], "action": patched}
    return {"ok": True, "status": "patched", "action": prep["action"],
            "confirm_token": prep["confirm_token"],
            "diff_from_prev": patched.get("diff_from_prev") or [],
            "risk": prep["action"].get("risk")}


def api_v2_action_refresh(_q, body):
    """恢复历史 / 乐观锁冲突：真行级合并（无重叠自动合并、同行冲突三方对照、失效标 obsolete）。"""
    from core import actions as actmod
    from core import perms as permsmod
    from core.actions.base import is_clarification
    from core.actions.workflow import fetch_live_before

    action = body.get("action") or body.get("action_draft")
    if not isinstance(action, dict) or not action.get("kind"):
        return {"ok": False, "message": "缺少有效 action_draft"}
    erp = _erp()
    draft = dict(action)
    draft.pop("confirm_token", None)          # 令牌永不由客户端回传
    kind = str(draft.get("kind") or "")
    ops = draft.get("ops") if isinstance(draft.get("ops"), dict) else {}
    has_ops = bool(ops.get("header_ops") or ops.get("item_ops"))

    live = None
    if has_ops:
        # 行级合并必须用「表头 + 明细」的完整现况；fetch_live_before 的薄快照缺 items，
        # 会把「明细全部被删」误判（WP-6 静态审计发现）。
        try:
            from core.actions.resolver import resolve_bill_target
            num = (draft.get("target") or {}).get("number") or (draft.get("payload") or {}).get("number")
            tt = "financial" if kind.startswith("finance.") else "bill"
            res = resolve_bill_target(tt, str(num or ""), erp=erp) if num else {}
            detail = res.get("detail") if isinstance(res, dict) and res.get("status") == "ok" else None
            if detail and detail.get("head"):
                live = {"head": detail["head"], "items": [r for r in (detail.get("items") or []) if isinstance(r, dict)]}
        except Exception:
            live = None
        if live is None:
            try:
                live = fetch_live_before(draft, erp)
            except Exception:
                live = None
        if live is None:
            return {"ok": False, "obsolete": True, "merge_status": "obsolete",
                    "message": "无法现查 ERP 当前状态，目标可能已被删除或已审核"}
        merge = actmod.merge_concurrent_ops(draft, live)
        if merge.get("obsolete"):
            return {"ok": False, "obsolete": True, "merge_status": "obsolete",
                    "message": merge.get("message") or "目标单据已失效",
                    "concurrent_diff": merge.get("concurrent_diff") or []}
        if merge.get("merge_status") == "conflict_requires_choice":
            return {"ok": True, "merge_status": "conflict_requires_choice",
                    "conflicts": merge.get("conflicts") or [],
                    "concurrent_diff": merge.get("concurrent_diff") or [],
                    "your_diff": merge.get("your_diff") or [],
                    "message": merge.get("message") or "",
                    "action": None, "confirm_token": ""}
    else:
        merge = None

    payload = _v2_rebuild_payload(draft)
    new_act = actmod.resolve_action(kind, payload, erp=erp)
    if is_clarification(new_act):
        return {"ok": True, "status": "needs_clarification", "clarification": new_act,
                "action": None, "confirm_token": ""}
    risk = str(new_act.get("risk") or "L1").upper()
    pctx = permsmod.resolve_permissions(erp=erp, force=risk in ("L2", "L3"))
    prep = actmod.prepare_action(
        new_act,
        meta={"source": str(body.get("source") or "action_refresh"),
              "operator": cfgmod.current_username() or ""},
        perm_ctx=pctx,
    )
    if not prep.get("ok"):
        return {"ok": False, "message": prep.get("message") or "刷新校验失败",
                "errors": prep.get("errors") or [], "action": new_act}
    return {"ok": True, "status": "refreshed",
            "merge_status": (merge or {}).get("merge_status") or "no_concurrent_change",
            "concurrent_diff": (merge or {}).get("concurrent_diff") or [],
            "your_diff": (merge or {}).get("your_diff") or [],
            "merged": (merge or {}).get("merged"),
            "action": prep["action"], "confirm_token": prep["confirm_token"]}


def api_v2_tasks(q, _body):
    from core import scheduler as schedmod
    status = ((q.get("status") or ["pending"])[0] or "pending").strip()
    return {"ok": True, "tasks": schedmod.list_pending(status=status), "jobs": list(schedmod.JOBS.keys())}


def api_v2_tasks_run(_q, body):
    from core import scheduler as schedmod
    if cfgmod.current_role() != "admin":
        return {"ok": False, "need_admin": True, "message": "仅管理员可手动触发巡检任务"}
    job_id = str(body.get("job_id") or "").strip()
    return schedmod.run_job_now(job_id, erp=_erp())


def api_v2_tasks_dismiss(_q, body):
    from core import scheduler as schedmod
    task_id = str(body.get("task_id") or "").strip()
    hit = schedmod.mark_status(task_id, "dismissed")
    if not hit:
        return {"ok": False, "message": "未找到该待确认任务"}
    return {"ok": True, "task": hit}


def api_v2_tasks_refresh(_q, body):
    """刷新待确认任务：按当前请求者权限重算 ActionDraft、比对 diff 并现场签发新令牌。"""
    from core import actions as actmod
    from core import perms as permsmod
    from core import scheduler as schedmod
    from core.actions.base import compute_diff

    task_id = str(body.get("task_id") or "").strip()
    if not task_id:
        return {"ok": False, "message": "缺少 task_id"}
    item = schedmod.get_item(task_id)
    if not item:
        return {"ok": False, "message": "未找到该待确认任务"}
    if item.get("status") != "pending":
        return {"ok": False, "message": f"任务当前状态为 {item.get('status')}，无法刷新执行"}

    old_draft = item.get("action_draft") or {}
    kind = str(old_draft.get("kind") or "").strip()
    if not kind:
        return {"ok": False, "message": "任务缺少有效 action_draft.kind"}

    re_payload = dict(old_draft.get("payload") or {})
    if kind.endswith(".update") and "changes" not in re_payload:
        re_payload["changes"] = {d["field"]: d["after"] for d in (old_draft.get("diff") or []) if isinstance(d, dict) and d.get("field")}
    if "reason" not in re_payload and old_draft.get("reason"):
        re_payload["reason"] = old_draft["reason"]
    if kind == "finance.update" and "number" not in re_payload and re_payload.get("bill_no"):
        re_payload["number"] = re_payload["bill_no"]
    override = body.get("payload_override")
    if isinstance(override, dict) and override:
        # U4：任务中心微调草稿；零信任——一律丢弃客户端伪造的 before/risk/confirm_code/diff/令牌
        for k, v in override.items():
            if k in _V2_DROP_KEYS or k == "confirm_token":
                continue
            re_payload[k] = v

    erp = _erp()
    pctx = permsmod.resolve_permissions(erp=erp)
    new_act = actmod.resolve_action(kind, re_payload, erp=erp)
    prep = actmod.prepare_action(
        new_act,
        meta={"source": f"tasks_refresh:{task_id}", "operator": cfgmod.current_username() or ""},
        perm_ctx=pctx,
    )
    if not prep.get("ok"):
        return {
            "ok": False,
            "message": prep.get("message") or "刷新任务校验失败",
            "errors": prep.get("errors") or [],
            "task": item,
        }

    refreshed = prep["action"]
    changed = []
    for d in compute_diff(old_draft.get("payload") or {}, refreshed.get("payload") or {}):
        changed.append(d)
    if (old_draft.get("before") or {}) != (refreshed.get("before") or {}):
        for d in compute_diff(old_draft.get("before") or {}, refreshed.get("before") or {}):
            changed.append({"field": f"before.{d['field']}", "before": d["before"], "after": d["after"]})
    if old_draft.get("summary") != refreshed.get("summary"):
        changed.append({"field": "summary", "before": old_draft.get("summary"), "after": refreshed.get("summary")})
    if (old_draft.get("warnings") or []) != (refreshed.get("warnings") or []):
        changed.append({"field": "warnings", "before": old_draft.get("warnings") or [], "after": refreshed.get("warnings") or []})

    updated = schedmod.update_item(
        task_id,
        action_draft=refreshed,
        confirm_token=prep["confirm_token"],
        risk=refreshed.get("risk", item.get("risk", "L1")),
        title=refreshed.get("summary") or item.get("title"),
    )
    return {
        "ok": True,
        "task": updated or item,
        "confirm_token": prep["confirm_token"],
        "changed": changed,
    }


def api_v2_events(q, _body):
    from core import events as eventsmod
    limit = 30
    try:
        limit = min(max(int((q.get("limit") or ["30"])[0]), 1), 100)
    except (TypeError, ValueError):
        limit = 30
    notifs = []
    npath = os.path.join(cfgmod.data_dir(), "notifications.jsonl")
    try:
        with open(npath, encoding="utf-8") as f:
            lines = f.read().splitlines()
        for ln in reversed(lines[-limit:]):
            try:
                notifs.append(json.loads(ln))
            except Exception:
                continue
    except OSError:
        pass
    return {"ok": True, "events": eventsmod.recent_events(limit), "notifications": notifs}


def api_v2_traces(q, _body):
    """返回最近持久化的脱敏全链路 Trace 摘要列表，供演示舞台事后回放。"""
    from core.runtime import trace_store
    limit = 30
    try:
        limit = min(max(int((q.get("limit") or ["30"])[0]), 1), trace_store.MAX_TRACES)
    except (TypeError, ValueError):
        limit = 30
    return {"ok": True, "traces": trace_store.list_traces(limit)}


def _memory_perm_ctx():
    """记忆接口的权限上下文：企业规则仅管理员可写（模块内强制），个人记忆按登录者隔离。"""
    from core import perms as permsmod
    login = cfgmod.current_request_user() or ""
    role = cfgmod.current_role() or ("admin" if not login else "member")
    return permsmod.PermissionContext(login=login, role=role)


def api_v2_memory_get(q, _body):
    """列出可见记忆（企业规则 + 本人偏好）。"""
    from core import memory as memmod
    cat = ((q.get("category") or [""])[0] or "").strip()
    kw = ((q.get("query") or [""])[0] or "").strip()
    items = memmod.list_memories(category=cat or None, query=kw or None,
                                 perm_ctx=_memory_perm_ctx())
    return {"ok": True, "count": len(items), "items": items, "categories": memmod.CATEGORIES}


def api_v2_memory_post(_q, body):
    """新增、更新或删除业务规则记忆。"""
    from core import memory as memmod
    b = body if isinstance(body, dict) else {}
    action = str(b.get("action") or "save").strip().lower()
    pctx = _memory_perm_ctx()
    op = cfgmod.current_username() or ""
    if action == "delete":
        return memmod.delete_memory(b.get("id"), perm_ctx=pctx, operator=op)
    return memmod.save_memory(
        rule=b.get("rule"),
        category=b.get("category") or "ops_pref",
        subject=b.get("subject") or "",
        keywords=b.get("keywords"),
        source=str(b.get("source") or "manual"),
        mem_id=b.get("id"),
        perm_ctx=pctx, operator=op,
    )


def api_v2_memory_delete(q, body):
    """按 ID 删除业务规则记忆（仅管理员）。"""
    from core import memory as memmod
    mid = ((q.get("id") or [""])[0] or (body or {}).get("id") or "").strip()
    return memmod.delete_memory(mid, perm_ctx=_memory_perm_ctx(),
                                operator=cfgmod.current_username() or "")


def api_v2_skills_get(_q, _body):
    """列出内置与自定义可复用经营 SOP 技能。"""
    from core import skills as skillmod
    items = skillmod.list_skills(include_builtin=True)
    return {"ok": True, "count": len(items), "skills": items, "items": items}


def api_v2_skills_post(_q, body):
    """新增、更新或删除自定义经营 SOP 技能。"""
    from core import skills as skillmod
    b = body if isinstance(body, dict) else {}
    action = str(b.get("action") or "save").strip().lower()
    if action == "delete":
        return skillmod.delete_skill(b.get("id"))
    return skillmod.save_skill(
        name=b.get("name"),
        prompt=b.get("prompt"),
        description=b.get("description") or "",
        triggers=b.get("triggers"),
        tools_hint=b.get("tools_hint"),
        checklist=b.get("checklist"),
        category=b.get("category") or "自定义 SOP",
        icon=b.get("icon") or "⚡",
        skill_id=b.get("id"),
    )


def api_v2_skills_delete(q, body):
    """按 ID 删除自定义经营 SOP 技能。"""
    from core import skills as skillmod
    sid = ((q.get("id") or [""])[0] or (body or {}).get("id") or "").strip()
    return skillmod.delete_skill(sid)


_VALID_OMNI_DOMAINS = {
    "core", "purchase", "sales", "retail", "inventory",
    "finance", "master", "report", "workflow", "system",
}


def api_config_omni(_q, body):
    """管理员更新 Omni v5 功能开关（含 L4 硬拒与参数白名单校验）。"""
    if cfgmod.current_role() != "admin":
        return {"ok": False, "need_admin": True, "message": "仅管理员可修改 Omni 配置"}
    raw = body.get("omni") if isinstance(body.get("omni"), dict) else body
    if not isinstance(raw, dict):
        return {"ok": False, "message": "无效配置载荷"}
    clean = {}
    if "enabled" in raw:
        clean["enabled"] = bool(raw["enabled"])
    if "allow_l3_admin" in raw:
        clean["allow_l3_admin"] = bool(raw["allow_l3_admin"])
    if "scheduler" in raw:
        clean["scheduler"] = bool(raw["scheduler"])
    if "scheduler_jobs" in raw and isinstance(raw["scheduler_jobs"], list):
        from core import scheduler as schedmod
        valid_jobs = set(schedmod.JOBS.keys())
        clean["scheduler_jobs"] = [str(j).strip() for j in raw["scheduler_jobs"] if str(j).strip() in valid_jobs]
    if "native_tools" in raw:
        nt = str(raw["native_tools"] or "auto").strip().lower()
        clean["native_tools"] = nt if nt in ("auto", "on", "off") else "auto"
    if "planner" in raw:
        pm = str(raw["planner"] or "llm").strip().lower()
        clean["planner"] = pm if pm in ("llm", "keyword") else "llm"
    if "plan_confirm" in raw:
        clean["plan_confirm"] = bool(raw["plan_confirm"])
    if "max_tools_injected" in raw:
        try:
            clean["max_tools_injected"] = min(max(int(raw["max_tools_injected"]), 8), 32)
        except (TypeError, ValueError):
            pass
    if "write_levels" in raw and isinstance(raw["write_levels"], list):
        lvls = [str(x).upper().strip() for x in raw["write_levels"] if str(x).strip()]
        if "L4" in lvls:
            return {"ok": False, "message": "L4 高危系统操作永久禁止开放"}
        clean["write_levels"] = [x for x in lvls if x in ("L1", "L2")]
    if "domains" in raw and isinstance(raw["domains"], list):
        clean["domains"] = [str(d).strip() for d in raw["domains"] if str(d).strip() in _VALID_OMNI_DOMAINS]
    if "webhooks" in raw and isinstance(raw["webhooks"], list):
        clean["webhooks"] = [
            str(u).strip() for u in raw["webhooks"]
            if isinstance(u, str) and u.strip().startswith(("http://", "https://"))
        ][:10]
    cfg = cfgmod.update_section("omni", clean)
    if clean.get("scheduler"):
        try:
            from core import scheduler as schedmod
            schedmod.start_background_scheduler()
        except Exception:
            pass
    return {"ok": True, "omni": cfgmod.omni_config(cfg)}


ROUTES = {
    ("GET", "/api/config"): api_config_get,
    ("POST", "/api/config/erp"): api_config_erp,
    ("POST", "/api/config/omni"): api_config_omni,
    ("GET", "/api/config/llm"): api_llm_get,
    ("POST", "/api/config/llm"): api_llm_post,
    ("DELETE", "/api/config/llm"): api_llm_delete,
    ("POST", "/api/config/llm/test"): api_llm_test,
    ("POST", "/api/auth/login"): api_auth_login,
    ("GET", "/api/auth/me"): api_auth_me,
    ("GET", "/api/meta"): api_meta,
    ("POST", "/api/auth/revoke"): api_auth_revoke,
    ("GET", "/api/my/model"): api_my_model_get,
    ("POST", "/api/my/model"): api_my_model_post,
    ("GET", "/api/master"): api_master,
    ("GET", "/api/dashboard"): api_dashboard,
    ("GET", "/api/history"): api_history,
    ("POST", "/api/ask"): api_ask,
    ("POST", "/api/ask/files"): api_ask_files,
    ("GET", "/api/alerts"): api_alerts,
    ("GET", "/api/insight"): api_insight,
    ("GET", "/api/daily-report"): api_daily_report,
    ("GET", "/api/daily/agent"): api_daily_agent,
    ("POST", "/api/daily/regenerate"): api_daily_regenerate,
    ("GET", "/api/procurement/suggest"): api_procurement_suggest,
    ("POST", "/api/procurement/draft"): api_procurement_draft,
    ("POST", "/api/diagnose"): api_diagnose,
    ("GET", "/api/usage"): api_usage,
    ("GET", "/api/conversations"): api_conversations_list,
    ("POST", "/api/conversations"): api_conversations_post,
    ("POST", "/api/parse"): api_parse,
    ("POST", "/api/resolve"): api_resolve,
    ("POST", "/api/bill/reverse"): api_bill_reverse,
    ("POST", "/api/commit"): api_commit,
    ("POST", "/api/commit/batch"): api_commit_batch,
    ("POST", "/api/upload"): api_upload,
    ("POST", "/api/parse/image"): api_parse_image,
    ("POST", "/api/sheet/inspect"): api_sheet_inspect,
    ("POST", "/api/sheet/map"): api_sheet_map,
    ("POST", "/api/sheet/transform"): api_sheet_transform,
    ("POST", "/api/sheet/repair"): api_sheet_repair,
    ("POST", "/api/sheet/resolve"): api_sheet_resolve,
    ("GET", "/api/v2/omni/status"): api_v2_omni_status,
    ("GET", "/api/v2/tools"): api_v2_tools,
    ("POST", "/api/v2/action/resolve"): api_v2_action_resolve,
    ("POST", "/api/v2/action/commit"): api_v2_action_commit,
    ("POST", "/api/v2/action/commit/batch"): api_v2_action_commit_batch,
    ("POST", "/api/v2/action/patch"): api_v2_action_patch,
    ("POST", "/api/v2/action/refresh"): api_v2_action_refresh,
    ("GET", "/api/v2/tasks"): api_v2_tasks,
    ("POST", "/api/v2/tasks/run"): api_v2_tasks_run,
    ("POST", "/api/v2/tasks/dismiss"): api_v2_tasks_dismiss,
    ("POST", "/api/v2/tasks/refresh"): api_v2_tasks_refresh,
    ("GET", "/api/v2/events"): api_v2_events,
    ("GET", "/api/v2/traces"): api_v2_traces,
    ("GET", "/api/v2/memory"): api_v2_memory_get,
    ("POST", "/api/v2/memory"): api_v2_memory_post,
    ("DELETE", "/api/v2/memory"): api_v2_memory_delete,
    ("GET", "/api/v2/skills"): api_v2_skills_get,
    ("POST", "/api/v2/skills"): api_v2_skills_post,
    ("DELETE", "/api/v2/skills"): api_v2_skills_delete,
}

# multipart/form-data 路由：_handle 里单独解析，字段字典经 body["_multipart"] 传入
MULTIPART_ROUTES = {"/api/upload", "/api/parse/image", "/api/sheet/inspect", "/api/ask/files"}


# 静态文件内存缓存：key=(abs_path, mtime_ns, size) -> (raw_bytes, gzip_bytes, etag)
# 避免每次请求重复读盘与重复 gzip 压缩；文件一改 mtime/size 即自动失效。
_STATIC_CACHE = {}
_COMPRESSIBLE_PREFIXES = ("text/", "application/javascript", "application/json", "image/svg+xml")


def _is_compressible(ctype):
    c = (ctype or "").lower()
    return any(c.startswith(p) for p in _COMPRESSIBLE_PREFIXES)


def _load_static_cached(full, ctype):
    st = os.stat(full)
    key = (full, st.st_mtime_ns, st.st_size)
    hit = _STATIC_CACHE.get(key)
    if hit is not None:
        return hit
    # 清理同路径的旧版本缓存，防止长期运行内存增长
    for k in [k for k in _STATIC_CACHE if k[0] == full]:
        _STATIC_CACHE.pop(k, None)
    with open(full, "rb") as f:
        raw = f.read()
    gz = gzip.compress(raw, compresslevel=6) if (len(raw) >= 512 and _is_compressible(ctype)) else None
    etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
    val = (raw, gz, etag)
    _STATIC_CACHE[key] = val
    return val


# --------------------------------------------------------------------------
# HTTP Handler
# --------------------------------------------------------------------------
def _cors_origin_for(handler):
    """同源才回显 Origin（原来一律 `*`，任何网站都能带凭据调本机 API）。"""
    headers = getattr(handler, "headers", None)
    if headers is None:
        return None
    origin = (headers.get("Origin") or "").strip()
    host = (headers.get("Host") or "").strip()
    if not origin or not host:
        return None
    try:
        from urllib.parse import urlparse
        if urlparse(origin).netloc == host:
            return origin
    except Exception:  # noqa: BLE001
        return None
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "jshERP-AI/1.0"
    protocol_version = "HTTP/1.1"

    def _accepts_gzip(self):
        ae = (self.headers.get("Accept-Encoding") or "").lower()
        return "gzip" in ae

    # ---- 输出 ----
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None,
              cache_control="no-store", precompressed=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        headers = dict(extra or {})
        use_gzip = False
        if code not in (204, 304) and self._accepts_gzip():
            if precompressed is not None:
                body = precompressed
                use_gzip = True
            elif len(body) >= 512 and _is_compressible(ctype):
                body = gzip.compress(body, compresslevel=6)
                use_gzip = True
        self.send_response(code)
        if code != 304:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if _is_compressible(ctype) or use_gzip:
            self.send_header("Vary", "Accept-Encoding")
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        _o = _cors_origin_for(self)
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-T2S-Pass, X-Operator")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and code != 304:
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str))

    def _redirect(self, to):
        self._send(302, b"", "text/plain; charset=utf-8", {"Location": to})

    # ---- 鉴权 ----
    def _client_ip(self):
        try:
            addr = getattr(self, "client_address", None)
            if isinstance(addr, (tuple, list)) and addr:
                return str(addr[0])
        except Exception:
            pass
        return "local"

    def _session(self):
        """解析当前请求凭证 → (role, login, username) 或 None。

        优先级：会话令牌（/api/auth/login 用 ERP 账号签发的 HMAC 令牌）
        → 静态口令 T2S_DEMO_PASS（视为管理员后备通道，带失败限速）。
        """
        self._static_wait = 0
        given = self.headers.get("X-T2S-Pass") or ""
        if not given:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
        # 仅跨设备舞台 SSE（GET /api/v2/stage/stream）允许 query 传凭证：
        # EventSource 无法自定义请求头。其他接口一律只认请求头，避免令牌进 URL/日志。
        if not given:
            try:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path.rstrip("/") == "/api/v2/stage/stream":
                    qs = urllib.parse.parse_qs(parsed.query)
                    given = (qs.get("token") or [""])[0].strip()
            except Exception:
                given = ""
        p = authmod.verify_session(given)
        if p:
            return (p.get("r") or "member"), (p.get("u") or ""), \
                   (p.get("n") or p.get("u") or ""), (p.get("uid") or None)
        if given:
            ok_pass, wait = authmod.static_pass_check(given, self._client_ip())
            if ok_pass:
                return "admin", "", "管理员", None
            self._static_wait = int(wait or 0)
        return None

    # ---- 输入 ----
    def _body(self, limit=None):
        if limit is None:
            limit = _json_limit_for(getattr(self, "path", ""))
        else:
            limit = int(limit)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n > limit:
            self.close_connection = True
            raise PayloadTooLarge("请求体过大（上限 %dMB）" % max(1, limit // (1024 * 1024)))
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            raise ValueError("请求数据不是合法的 JSON")
        return data if isinstance(data, dict) else {"_": data}

    # ---- 静态 ----
    def _static(self, relpath):
        relpath = relpath.lstrip("/")
        full = os.path.normpath(os.path.join(WEB_DIR, relpath))
        try:
            inside = os.path.commonpath([os.path.abspath(full), os.path.abspath(WEB_DIR)]) == os.path.abspath(WEB_DIR)
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(full):
            self._send(404, "404 页面不存在", "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        raw, gz, etag = _load_static_cached(full, ctype)
        # HTML 每次协商校验（304 零正文）；CSS/JS/图片允许短缓存 60s 减少跨页 RTT，过期后走 304
        cc = "public, max-age=0, must-revalidate" if ext == ".html" else "public, max-age=60, must-revalidate"
        inm = self.headers.get("If-None-Match") or ""
        if inm:
            tags = [t.strip().removeprefix("W/") for t in inm.split(",")]
            if "*" in tags or etag in tags:
                self._send(304, b"", ctype, extra={"ETag": etag}, cache_control=cc)
                return
        self._send(200, raw, ctype, extra={"ETag": etag}, cache_control=cc, precompressed=gz)

    # ---- 跨设备演示舞台实时流（只读 SSE 广播，零写权限）----
    def _stage_stream(self):
        import queue as _qmod
        from core.runtime import stage_bus
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        _o = _cors_origin_for(self)
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        sub_id, q = stage_bus.subscribe(maxsize=256)
        try:
            hello = json.dumps({
                "type": "hello",
                "connected": True,
                "subscribers": stage_bus.subscriber_count(),
            }, ensure_ascii=False)
            self.wfile.write(("data: %s\n\n" % hello).encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    evt = q.get(timeout=15.0)
                except _qmod.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                payload = json.dumps(evt, ensure_ascii=False, default=str)
                self.wfile.write(("data: %s\n\n" % payload).encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            stage_bus.unsubscribe(sub_id)

    # ---- 流式问答（SSE）----
    def _ask_stream(self, body):
        """SSE 流式问答：start → step(每步工具调用) → done(最终结果)。
        HTTP/1.1 无 Content-Length，以 Connection: close 界定响应结束（纯标准库写法）。"""
        text = (body.get("text") or "").strip()
        guard = _ask_text_guard(text)
        if guard:
            self._json(guard, 400)
            return
        if not llmmod.is_configured():
            self._json({"ok": False, "need_config": True,
                        "message": "尚未配置 AI 模型，请点右上角「设置」添加。"}, 200)
            return

        ev = _sse_writer(self)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        _o = _cors_origin_for(self)
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # 立刻推一条 start：前端点击后就能显示「正在理解」，不再等首次模型决策（6~7s 空窗）
        ev({"type": "start"})
        if ev.gone():
            return
        try:
            from core import ask as askmod
            r = askmod.ask(text, _erp(), on_event=ev, history=body.get("history"),
                           images=body.get("images"), previous_draft=body.get("draft"),
                           plan_override=body.get("plan_override"),
                           previous_actions=body.get("previous_actions"),
                           previous_action=body.get("previous_action"))
            ev({"type": "done", "result": _sse_compact_result(r)})
        except Exception as e:
            sys.stderr.write(traceback.format_exc())
            ev({"type": "error", "message": friendly(e)})

    # ---- 流式诊断（SSE）：调查步骤逐推，done 带完整结论 ----
    def _diagnose_stream(self, body):
        """经营诊断的流式版本：agent 每步（查库存/追订单/算欠款）即推给前端，
        让「AI 正在调查什么」可见；done(result) 与 POST /api/diagnose 同形状。"""
        if not llmmod.is_configured():
            self._json({"ok": False, "need_config": True,
                        "message": "尚未配置 AI 模型，请点右上角「设置」添加。"}, 200)
            return

        ev = _sse_writer(self)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        _o = _cors_origin_for(self)
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            from core import diagnosis as dmod
            r = dmod.diagnose(_erp(), operator=cfgmod.current_username() or "", on_event=ev)
            ev({"type": "done", "result": r})
        except Exception as e:
            sys.stderr.write(traceback.format_exc())
            try:
                ev({"type": "error", "message": friendly(e)})
            except Exception:
                pass

    # ---- 流式解析（SSE）：parse + 校验 agent 每步即推，done 带完整 parse 响应 ----
    def _parse_stream(self, body):
        """对话录单的流式版本：校验 agent 的取证步骤（查库存/查历史价/查习惯）
        逐个推给前端（type:step），最后 done(result) 与 /api/parse 同形状。
        仅文本路径；图片路径走 /api/parse/image（校验轨迹随响应一次性返回）。"""
        text = (body.get("text") or "").strip()
        if not text:
            self._json({"ok": False,
                        "message": "请先输入业务描述，例如「从美宜佳买3瓶可乐单价3块5；卖给张记2箱方便面单价45」"}, 400)
            return
        if len(text) > MAX_PARSE_CHARS:
            self._json({"ok": False,
                        "message": "输入太长了（%d 字）——单次最多 %d 字；多笔业务用「；」分段" % (len(text), MAX_PARSE_CHARS)}, 400)
            return
        ok_pre, reason_pre = _v1_parse_precheck()
        if not ok_pre:
            self._json({"ok": False, "message": reason_pre}, 403)
            return
        if not llmmod.is_configured():
            self._json({"ok": False, "need_config": True,
                        "message": "尚未配置 AI 模型，请点右上角「设置」添加一个模型档案后再试。"}, 200)
            return

        ev = _sse_writer(self)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        _o = _cors_origin_for(self)
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            from core import billcheck as bcmod
            prev = body.get("draft")
            prev = prev if isinstance(prev, dict) and prev else None
            out = bcmod.parse_and_check(
                text, _erp(), operator=(cfgmod.current_username() or ""),
                prev_draft=prev, skip_clarify=bool(body.get("skip_clarify")), on_event=ev)
            ev({"type": "done", "result": _compose_parse(out, "ai", text, _erp())})
        except Exception as e:
            sys.stderr.write(traceback.format_exc())
            try:
                ev({"type": "error", "message": friendly(e)})
            except Exception:
                pass

    # ---- 分发 ----
    def _handle(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        q = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api"):
            # 健康探针（无敏感信息，不要求登录）
            if method == "GET" and path == "/api/health":
                self._json({"ok": True, "service": "talk2stock"})
                return
            # 登录接口自身不需要凭证（拿到会话之前唯一可用的入口），必须最先放行
            if method == "POST" and path == "/api/auth/login":
                try:
                    body = self._body()
                except PayloadTooLarge as e:
                    self._json({"ok": False, "message": str(e)}, 413)
                    return
                except ValueError as e:
                    self._json({"ok": False, "message": str(e)}, 400)
                    return
                if isinstance(body, dict):
                    body["_client_ip"] = self._client_ip()
                self._json(api_auth_login(q, body))
                return
            # 鉴权：会话令牌（ERP 账号登录签发）优先，静态口令 = 管理员后备通道。
            # T2S_REQUIRE_AUTH=1 时全部 /api 必须带凭证；未开启时视为本地模式（全权）。
            sess = self._session()
            if cfgmod.require_auth():
                if not sess:
                    wait = int(getattr(self, "_static_wait", 0) or 0)
                    if wait:
                        self._json({"ok": False, "need_auth": True,
                                    "message": "尝试次数过多，请 %d 秒后再试" % wait}, 429)
                    else:
                        self._json({"ok": False, "need_auth": True,
                                    "message": "请先登录（使用 ERP 账号）"}, 401)
                    return
                role, login, uname, uid = sess
            else:
                role, login, uname, uid = sess if sess else ("admin", "", "", None)
            cfgmod.set_request_user(login, role, uname, uid)
            if method == "POST" and path == "/api/auth/logout":
                # 登出：把当前登录名的吊销代数 +1，本机所有旧令牌立即失效
                if login:
                    try:
                        authmod.bump_epoch(login)
                    except Exception:
                        pass
                self._json({"ok": True, "message": "已退出登录"})
                return
            # 管理员门禁：/api/config/* 是共享配置（ERP 连接 + 共享模型档案），
            # 成员在接口层就被拒绝，而不是前端藏一下
            if path.startswith("/api/daily/") and role != "admin":
                # 老板日报是老板视角（admin）：成员在接口层被拒，前端据此隐藏入口
                self._json({"ok": False, "need_admin": True,
                            "message": "该接口仅管理员可用（老板日报）"}, 403)
                return
            if path.startswith("/api/config") and role != "admin":
                self._json({"ok": False, "need_admin": True,
                            "message": "该接口仅管理员可用（共享配置）"}, 403)
                return
            # 舞台实时广播与全链路 Trace 含全站用户问题/回答，仅管理员可访问
            if (path.startswith("/api/v2/traces") or path == "/api/v2/stage/stream") and role != "admin":
                self._json({"ok": False, "need_admin": True,
                            "message": "该接口仅管理员可用（演示舞台）"}, 403)
                return
            # SSE 流式问答：agent 每步即推（事件：start/step/done/error）
            if method == "POST" and path == "/api/ask/stream":
                try:
                    body = self._body()
                except PayloadTooLarge as e:
                    self._json({"ok": False, "message": str(e)}, 413)
                    return
                except ValueError as e:
                    self._json({"ok": False, "message": str(e)}, 400)
                    return
                self._ask_stream(body)
                return
            # SSE 流式解析：校验 agent 取证步骤逐推，done 与 /api/parse 同形状
            if method == "POST" and path == "/api/parse/stream":
                try:
                    body = self._body()
                except PayloadTooLarge as e:
                    self._json({"ok": False, "message": str(e)}, 413)
                    return
                except ValueError as e:
                    self._json({"ok": False, "message": str(e)}, 400)
                    return
                self._parse_stream(body)
                return
            # SSE 流式诊断：调查步骤（查库存/追订单）逐推，done 带完整结论
            if method == "POST" and path == "/api/diagnose/stream":
                try:
                    body = self._body()
                except PayloadTooLarge as e:
                    self._json({"ok": False, "message": str(e)}, 413)
                    return
                except ValueError as e:
                    self._json({"ok": False, "message": str(e)}, 400)
                    return
                self._diagnose_stream(body)
                return
            if method == "GET" and path == "/api/v2/stage/stream":
                self._stage_stream()
                return
            if method == "GET" and path.startswith("/api/v2/traces/"):
                from core.runtime import trace_store
                tid = urllib.parse.unquote(path[len("/api/v2/traces/"):]).strip("/")
                rec = trace_store.get_trace(tid)
                if rec is None:
                    self._json({"ok": False, "message": "轨迹不存在或已过期"}, 404)
                    return
                self._json({"ok": True, "trace": rec})
                return
            if method == "GET" and path.startswith("/api/v2/exports/"):
                from core import export as exportmod
                raw = urllib.parse.unquote(path[len("/api/v2/exports/"):])
                owner_seg, _, fname = raw.partition("/")
                if not fname:
                    # 兼容旧扁平路径：仅管理员可下载历史文件
                    if role != "admin":
                        self._json({"ok": False, "message": "无权下载他人导出文件"}, 403)
                        return
                    owner_seg, fname = None, owner_seg
                elif owner_seg != (login or "local") and role != "admin":
                    self._json({"ok": False, "message": "无权下载他人导出文件"}, 403)
                    return
                full = exportmod.safe_export_path(fname, owner=owner_seg)
                if not full or not os.path.isfile(full):
                    self._json({"ok": False, "message": "导出文件不存在或文件名非法"}, 404)
                    return
                with open(full, "rb") as f:
                    data = f.read()
                ctype = ("text/csv; charset=utf-8" if full.endswith(".csv")
                         else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                base_name = os.path.basename(full)
                ext = os.path.splitext(base_name)[1] or ".xlsx"
                ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", base_name).strip("_") or ("export" + ext)
                if not ascii_fallback.endswith(ext):
                    ascii_fallback = "export" + ext
                quoted_utf8 = urllib.parse.quote(base_name, safe="")
                disp = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"
                self._send(200, data, ctype, extra={"Content-Disposition": disp})
                return
            fn = ROUTES.get((method, path))
            if not fn:
                self._json({"ok": False, "message": "接口不存在：%s %s" % (method, path)}, 404)
                return
            # multipart 路由（附件上传 / 图片解析 / 表格导入）：单独解析
            # （cgi 已移除，手写解析器），字段字典经 body["_multipart"] 传给端点
            if method == "POST" and path in MULTIPART_ROUTES:
                try:
                    ctype = self.headers.get("Content-Type") or ""
                    if "multipart/form-data" not in ctype:
                        self._json({"ok": False, "message": "请用 multipart/form-data 上传文件"}, 400)
                        return
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        n = 0
                    if n > MAX_MULTIPART_BYTES:
                        self.close_connection = True
                        self._json({"ok": False,
                                    "message": "上传内容过大（上限 %dMB）" % (MAX_MULTIPART_BYTES // (1024 * 1024))}, 413)
                        return
                    raw = self.rfile.read(n) if n > 0 else b""
                    fields = _parse_multipart(ctype, raw)
                    if path == "/api/upload":
                        up = fields.get("file")
                        if not up or not isinstance(up, tuple) or not up[0]:
                            self._json({"ok": False, "message": "没有收到文件（字段名应为 file）"}, 400)
                            return
                        fname0, data = up
                        ok_up, code_up, msg_up = _validate_upload(fname0, data)
                        if not ok_up:
                            self._json({"ok": False, "message": msg_up}, code_up)
                            return
                        safe_name = os.path.basename(str(fname0).strip())
                        ext = os.path.splitext(safe_name)[1] or ""
                        fd, tmp = tempfile.mkstemp(suffix=ext)
                        with os.fdopen(fd, "wb") as f:
                            f.write(data)
                        cfgmod.secure_file(tmp, 0o600)
                        biz = str(fields.get("biz") or "bill").strip()
                        try:
                            self._json(fn(q, {"_upload": {
                                "file_path": tmp, "filename": safe_name, "biz": biz, "tmp": True
                            }}))
                        except Exception as e:
                            sys.stderr.write(traceback.format_exc())
                            self._json({"ok": False, "message": friendly(e)}, 200)
                        return
                    self._json(fn(q, {"_multipart": fields}))
                    return
                except Exception as e:
                    sys.stderr.write(traceback.format_exc())
                    self._json({"ok": False, "message": friendly(e)}, 200)
                return
            try:
                body = self._body() if method in ("POST", "PUT", "DELETE") else {}
            except PayloadTooLarge as e:
                self._json({"ok": False, "message": str(e)}, 413)
                return
            except ValueError as e:
                self._json({"ok": False, "message": str(e)}, 400)
                return
            t0 = time.time()
            try:
                # 操作人标识（基线实验归因用）：登录名最可靠，其次请求头，最后 body
                # 操作人只认会话身份：请求体里的 operator/_operator 一律不可信（防审计伪造）
                op = login or (self.headers.get("X-Operator") or "").strip()[:40]
                if isinstance(body, dict):
                    body["_operator"] = op
                    body.pop("operator", None)
                res = fn(q, body)
                _log_api_call(path, t0, body, res, login)
                self._json(res)
            except Exception as e:
                sys.stderr.write(traceback.format_exc())
                msg = friendly(e)
                _log_api_call(path, t0, body, {"ok": False, "message": msg}, login)
                self._json({"ok": False, "message": msg}, 200)
            return

        if method != "GET":
            self._json({"ok": False, "message": "不支持的请求方式"}, 405)
            return

        if path in ("/home", "/new", "/bill", "/bill.html", "/form", "/form.html", "/demo", "/demo.html"):
            # 入口收敛：废弃冗余独立页统一 302 跳转 /ask
            self._redirect("/ask")
            return
        if path == "/":
            # 入口收敛：智能助手是唯一主入口，首页直接进助手
            self.send_response(302)
            self.send_header("Location", "/ask")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif path in ("/ai", "/index", "/index.html", "/ai.html"):
            self._redirect("/ask")
        elif path in ("/settings", "/settings.html", "/config"):
            self._static("settings.html")
        elif path in ("/ask", "/ask.html"):
            self._static("ask.html")
        elif path in ("/dashboard", "/dashboard.html", "/board"):
            self._static("dashboard.html")
        elif path in ("/tasks", "/tasks.html"):
            self._static("tasks.html")
        elif path in ("/stage", "/stage.html", "/roadshow"):
            self._static("stage.html")
        elif path == "/style.css":
            self._static("style.css")
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        elif path.startswith("/static/"):
            self._static(path[len("/static/"):])
        else:
            self._static(path)

    def _dispatch(self, method):
        try:
            self._handle(method)
        finally:
            # 请求级身份上下文不泄漏到线程外（同线程复用/单测连续调用时尤其重要）
            try:
                cfgmod.set_request_user(None, "", "", None)
            except Exception:
                pass

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def log_message(self, fmt, *args):
        line = fmt % args
        # 兜底脱敏：任何 URL 查询参数里的 token/pass 值绝不落到访问日志
        line = re.sub(r"(?i)([?&](?:token|pass|password|key|api_key)=)[^&\s]*", r"\1***", line)
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), line))


def main():
    # 启动安全加固：umask 077 + data/.env 权限收口（0600/0700）
    try:
        cfgmod.harden_permissions()
    except Exception:
        pass
    os.makedirs(WEB_DIR, exist_ok=True)
    try:
        from core import export as exportmod
        exportmod.cleanup_exports()
        exportmod.start_cleanup_thread()
    except Exception:
        pass
    try:
        from core import scheduler as schedmod
        schedmod.start_background_scheduler()
    except Exception:
        pass
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.daemon_threads = True
    cfg = cfgmod.load()
    print("=" * 58)
    print(" jshERP AI 录入助手已启动")
    print("   本机访问 : http://localhost:%d/ask" % PORT)
    print("   ERP 后端 : %s" % cfg["erp"]["base"])
    prof = cfgmod.active_profile()
    print("   AI 模型  : %s" % (prof["model"] if prof else "未配置（页面右上角「设置」里添加）"))
    print("=" * 58)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
        httpd.server_close()


if __name__ == "__main__":
    main()
