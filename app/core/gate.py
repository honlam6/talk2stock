#!/usr/bin/env python3
"""写入闸门 + 审计日志。

不变量（提案的核心设计点）：**没有人工确认事件的写入请求一律拒绝。**

机制：
- /api/parse 与 /api/resolve 在返回预览的同时签发一次性确认令牌（confirm_token），
  令牌与该草稿内容的 sha256 绑定，默认 30 分钟过期，用一次即作废。
- /api/commit 必须携带有效令牌，且提交的草稿内容哈希必须与签发时一致；
  任何缺令牌 / 令牌过期 / 草稿被篡改的写入尝试都被拒绝，并记录进审计日志。

审计：每次写入尝试（无论成功被拒）都向 app/data/audit.jsonl 追加一行：
  时间、事件类型、来源入口、原话、模型、提示词版本、草稿、与签发时的 diff、结果。
用户在确认卡上改过的字段同时沉淀到 app/data/regression.jsonl，作为回归测试集。
"""
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time

try:
    import fcntl
except ImportError:
    fcntl = None

from . import config as cfgmod
from . import llm as llmmod

TOKEN_TTL = 1800  # 确认令牌有效期（秒）

_lock = threading.Lock()   # 审计日志写入锁（_append 用）

#: 审计/日志脱敏：字段名命中即整值替换，字符串命中常见密钥/令牌形态也替换。
_SENSITIVE_KEY_NORM = {
    "confirmtoken", "token", "accesstoken", "refreshtoken", "idtoken",
    "apikey", "password", "passwd", "pwd", "pass", "authorization",
    "cookie", "setcookie", "secret", "clientsecret", "xt2spass", "t2spass",
    "xaccesstoken", "privatekey",
}
_SECRET_RE_LIST = (
    re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[0-9a-f]{32}\b"),            # 会话/确认 HMAC 令牌
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),                       # OpenAI 风格 Key
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)\b(password|passwd|pwd|api[_-]?key|confirm[_-]?token|"
               r"access[_-]?token|refresh[_-]?token|token|authorization|secret)"
               r"\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}&]+)"),
)


def _is_sensitive_key(key):
    n = re.sub(r"[^a-z0-9]", "", str(key or "").lower())
    if not n:
        return False
    return (n in _SENSITIVE_KEY_NORM or n.endswith("apikey")
            or n.endswith("password") or n.endswith("passwd")
            or n.endswith("secret") or n.endswith("confirmtoken")
            or n.endswith("authorization"))


def _scrub_str(s):
    out = str(s)
    out = _SECRET_RE_LIST[0].sub("***", out)
    out = _SECRET_RE_LIST[1].sub("sk-***", out)
    out = _SECRET_RE_LIST[2].sub(lambda m: m.group(1) + "***", out)
    out = _SECRET_RE_LIST[3].sub(lambda m: m.group(1) + m.group(2) + "***", out)
    return out


def scrub_sensitive(obj):
    """递归脱敏：不落 confirm_token / api_key / password / Authorization 等密钥令牌。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_sensitive_key(k):
                out[k] = "***" if v not in (None, "") else ""
            else:
                out[k] = scrub_sensitive(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub_sensitive(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_str(obj)
    return obj


def _private_chmod(path):
    try:
        if os.path.isfile(path) and not os.path.islink(path):
            os.chmod(path, 0o600)
    except OSError:
        pass


def _canon(v):
    """草稿规范形：把 JSON 数值类型漂移吃掉。

    浏览器 JSON 往返会把整数值的浮点收敛成整数——Python 侧签发令牌时
    qty/price/tax_rate 是 float（100.0/2.0/0.0，llm._to_num 恒返回 float），
    经 HTTP→JS→HTTP 后前端提交的是 100/2/0。直接 json.dumps 序列化两者
    文本不同（"100.0" vs "100"），sha256 必然不等 → 闸门误判成
    「草稿在确认后被改动」，首次确认必被拒。这里统一把整数值浮点收敛成 int，
    非整数值浮点保持原样（3.5 两侧本就一致）。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dict):
        return {k: _canon(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_canon(x) for x in v]
    return v


def digest_of(draft):
    """草稿的规范哈希（键排序、紧凑分隔符），用于把令牌绑定到具体内容。"""
    canon = json.dumps(_canon(draft), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


class GateDuplicateError(ValueError):
    """同一份草稿内容已经提交过：拒绝重复签发确认令牌（防重复写入）。"""


def _committed_path():
    from . import config as cfgmod
    return os.path.join(cfgmod.data_dir(), "committed_digests.jsonl")


def is_committed(draft):
    """该草稿内容是否已经成功写入过（按内容哈希，跨会话/刷新/重开预览都拦得住）。"""
    try:
        d = digest_of(draft)
    except Exception:  # noqa: BLE001
        return False
    path = _committed_path()
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    if json.loads(ln).get("digest") == d:
                        return True
                except Exception:  # noqa: BLE001
                    continue
    except OSError:
        return False
    return False


def mark_committed(draft, number="", operator=""):
    """成功写入后登记内容哈希。"""
    try:
        d = digest_of(draft)
    except Exception:  # noqa: BLE001
        return False
    path = _committed_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "digest": d,
                                "number": str(number or ""), "operator": str(operator or "")},
                               ensure_ascii=False) + "\n")
        _private_chmod(path)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# 无状态确认令牌：base64(payload).HMAC——服务重启不失效、多进程部署可用。
# 「一次性」由 nonce 黑名单（data/used_tokens.jsonl 持久化）保证，重启不丢。
# --------------------------------------------------------------------------
_KEY_LOCK = threading.Lock()
_KEY_CACHE = {}   # {path: bytes}，避免每次签/验都读磁盘，同时尊重 data_dir 切换


def _hmac_key():
    """签名密钥：首次生成存 data/.gatekey（0600），此后复用。"""
    path = os.path.join(cfgmod.data_dir(), ".gatekey")
    with _KEY_LOCK:
        cached = _KEY_CACHE.get(path)
        if cached and os.path.isfile(path):
            return cached
        try:
            with open(path, encoding="utf-8") as f:
                k = f.read().strip()
                if len(k) >= 32:
                    _KEY_CACHE[path] = k.encode()
                    return _KEY_CACHE[path]
        except OSError:
            pass
        k = secrets.token_hex(32)
        try:
            os.makedirs(cfgmod.data_dir(), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(k)
            os.chmod(path, 0o600)
        except OSError:
            pass   # 写不进（只读卷）则退化为进程级随机密钥——重启失效但不阻断业务
        _KEY_CACHE[path] = k.encode()
        return _KEY_CACHE[path]


_USED_LOCK = threading.Lock()


@contextlib.contextmanager
def _process_lock():
    """跨进程文件排他锁，消除多 Worker 部署下 used_tokens 并发重放窗口。"""
    if fcntl is None:
        yield
        return
    lock_path = os.path.join(cfgmod.data_dir(), "used_tokens.lock")
    fh = None
    try:
        os.makedirs(cfgmod.data_dir(), exist_ok=True)
        fh = open(lock_path, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
            fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass


def _used_path():
    return os.path.join(cfgmod.data_dir(), "used_tokens.jsonl")


def _mark_used_locked(nonce, exp):
    try:
        os.makedirs(cfgmod.data_dir(), exist_ok=True)
        with open(_used_path(), "a", encoding="utf-8") as f:
            f.write("%s %d\n" % (nonce, exp))
        _private_chmod(_used_path())
        _sweep_used()
    except OSError:
        pass


def _sweep_used():
    """黑名单只需覆盖 TTL 窗口：清掉已过期行。"""
    try:
        with open(_used_path(), encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        now = time.time()
        keep = []
        for l in lines:
            parts = l.split()
            if len(parts) == 2:
                try:
                    if int(parts[1]) > now:
                        keep.append(l)
                except ValueError:
                    continue
        if len(keep) != len(lines):
            with open(_used_path(), "w", encoding="utf-8") as f:
                f.writelines(keep)
            _private_chmod(_used_path())
    except OSError:
        pass


def _is_used_locked(nonce):
    try:
        with open(_used_path(), encoding="utf-8") as f:
            for l in f:
                parts = l.split()
                if len(parts) == 2 and parts[0] == nonce:
                    return True
    except OSError:
        pass
    return False


def _consume_nonce(nonce, exp):
    """原子检查并消费 nonce（防跨线程/跨进程并发重放竞态 TOCTOU）。返回 True 表示首次消费成功。"""
    with _USED_LOCK, _process_lock():
        if _is_used_locked(nonce):
            return False
        _mark_used_locked(nonce, exp)
        return True


def issue(draft, meta=None):
    """签发一次性确认令牌。meta 存签发上下文（原话、模型等），随令牌自描述。

    已提交过的草稿内容拒绝签发（前端刷新/重开预览会重新 resolve 换令牌，
    单靠一次性 nonce 拦不住重复写入）。
    """
    if is_committed(draft):
        raise GateDuplicateError("该草稿内容已成功写入过，不能重复提交（如需再录一张请修改备注或数量）")
    payload = {"d": digest_of(draft), "e": int(time.time()) + TOKEN_TTL,
               "n": secrets.token_hex(8)}
    if meta:
        payload["m"] = meta
    body = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode().rstrip("=")
    sig = hmac.new(_hmac_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return body + "." + sig


def _parse_token(token):
    try:
        body, sig = token.split(".", 1)
        expect = hmac.new(_hmac_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expect):
            return None
        pad = "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
    except Exception:
        return None


def check(token, draft):
    """校验令牌。返回 (ok, meta, reason)。有效令牌随即作废（一次性）。"""
    token = (token or "").strip()
    if not token or "." not in token:
        return False, {}, "缺少有效确认令牌（请重新预览并勾选确认）"
    payload = _parse_token(token)
    if payload is None:
        return False, {}, "确认令牌签名无效，请重新预览确认"
    if int(payload.get("e") or 0) < time.time():
        return False, payload.get("m") or {}, "确认令牌已过期（超过 30 分钟），请重新预览确认"
    if payload.get("d") != digest_of(draft):
        return False, payload.get("m") or {}, "草稿在确认后被改动，请重新预览确认"
    nonce = str(payload.get("n") or "")
    if not nonce or not _consume_nonce(nonce, int(payload.get("e") or 0)):
        return False, payload.get("m") or {}, "该确认令牌已被使用，请重新预览确认"
    return True, payload.get("m") or {}, ""


# --------------------------------------------------------------------------
# 审计日志
# --------------------------------------------------------------------------
_AUDIT_MAX_BYTES = 10 * 1024 * 1024  # 单个审计文件上限 10MB，超过即轮转
_AUDIT_KEEP = 5                       # 保留 5 份历史


def _rotate_if_needed(full):
    """审计文件按大小轮转：audit.jsonl -> .1 -> .2 ... 只保留最近 N 份。"""
    try:
        if os.path.getsize(full) <= _AUDIT_MAX_BYTES:
            return
    except OSError:
        return
    for i in range(_AUDIT_KEEP - 1, 0, -1):
        src, dst = f"{full}.{i}", f"{full}.{i + 1}"
        if os.path.exists(src):
            try:
                os.replace(src, dst)
            except OSError:
                pass
    try:
        os.replace(full, full + ".1")
    except OSError:
        pass


def _append(path, record):
    try:
        d = cfgmod.data_dir()
        full = os.path.join(d, path)
        safe_record = scrub_sensitive(record)
        with _lock:
            _rotate_if_needed(full)
            with open(full, "a", encoding="utf-8") as f:
                f.write(json.dumps(safe_record, ensure_ascii=False, default=str) + "\n")
            _private_chmod(full)
    except Exception as e:
        # 审计失败不阻断业务，但必须留痕到 stderr——静默丢失等于证据链断裂
        try:
            sys.stderr.write("[gate] 审计写入失败 %s: %s\n" % (path, e))
        except Exception:
            pass


def diff_drafts(before, after):
    """两份草稿的字段级 diff，返回 [{field, before, after}]。"""
    out = []

    def cmp(path, a, b):
        if a != b:
            out.append({"field": path, "before": a, "after": b})

    for k in ("biz", "party", "depot", "oper_time", "pay_type", "remark"):
        cmp(k, (before or {}).get(k), (after or {}).get(k))
    cmp("pay_amount", (before or {}).get("pay_amount"), (after or {}).get("pay_amount"))
    bi = (before or {}).get("items") or []
    ai = (after or {}).get("items") or []
    for i in range(max(len(bi), len(ai))):
        b = bi[i] if i < len(bi) else {}
        a = ai[i] if i < len(ai) else {}
        for k in ("name", "qty", "unit", "price"):
            cmp(f"items[{i}].{k}", b.get(k), a.get(k))
    if len(bi) != len(ai):
        out.append({"field": "items.length", "before": len(bi), "after": len(ai)})
    return out


def prompt_fingerprint():
    """当前提示词的版本号 + 内容短哈希（迭代留痕）。"""
    h = hashlib.sha256(llmmod.SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8]
    return {"prompt_version": getattr(llmmod, "PROMPT_VERSION", ""), "prompt_hash": h}


def log_write(meta, draft, result, diff=None, source="", raw_text="", operator=""):
    """成功写入的审计记录。"""
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "event": "commit_ok",
        "operator": operator or meta.get("operator", ""),
        "source": source or meta.get("source", ""),
        "raw_text": raw_text if raw_text is not None else meta.get("raw_text", ""),
        "model": meta.get("model", ""),
        "prompt_version": meta.get("prompt_version", ""),
        "prompt_hash": meta.get("prompt_hash", ""),
        "diff": diff or [],
        "result": {k: result.get(k) for k in ("ok", "number", "total", "biz_label", "created")},
        "draft": draft,
    }
    _append("audit.jsonl", rec)
    try:
        mark_committed(draft, number=(result or {}).get("number"), operator=rec.get("operator"))
    except Exception:  # noqa: BLE001
        pass
    # 用户改过字段 + 有原话 → 沉淀成回归用例
    if diff and rec["raw_text"]:
        _append("regression.jsonl", {
            "ts": rec["ts"], "utterance": rec["raw_text"],
            "draft_parsed": meta.get("draft_resolved", {}),
            "draft_final": draft,
            "changed_fields": [d["field"] for d in diff],
        })


def log_rejected(reason, draft, source="", raw_text="", operator=""):
    """被闸门拒绝的写入尝试（证据：未经确认的写入为 0）。"""
    _append("audit.jsonl", {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "event": "commit_rejected",
        "operator": operator or "",
        "reason": reason,
        "source": source,
        "raw_text": raw_text,
        "draft": draft,
    })


# --------------------------------------------------------------------------
# Gate v2：支持 L1/L2/L3 通用 ActionDraft（硬拒 L4、before_hash 乐观锁、L3 强确认）
# --------------------------------------------------------------------------
_VALID_GATE_V2_RISKS = ("L1", "L2", "L3")


def issue_v2(action_draft, meta=None, risk="L1", before_hash="", required_role="",
             confirm_code="", ttl=TOKEN_TTL):
    """为 ActionDraft 签发带风险等级、乐观锁快照哈希和角色约束的令牌。"""
    r = str(risk or (action_draft or {}).get("risk") or "L1").upper()
    if r == "L4" or r not in _VALID_GATE_V2_RISKS:
        raise ValueError(f"Gate v2 拒绝签发非法或 L4 风险令牌：{r}")
    if r in ("L2", "L3") and not str(before_hash or "").strip():
        raise ValueError("L2/L3 必须携带 before 快照")
    if is_committed(action_draft):
        raise GateDuplicateError("该草稿内容已成功写入过，不能重复提交（如需再录一张请修改备注或数量）")
    payload = {
        "v": 2,
        "d": digest_of(action_draft),
        "r": r,
        "bh": str(before_hash or ""),
        "rr": str(required_role or ("admin" if r == "L3" else "")),
        "cc": str(confirm_code or ""),
        "e": int(time.time()) + int(ttl),
        "n": secrets.token_hex(8),
    }
    if meta:
        payload["m"] = meta
    body = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode().rstrip("=")
    sig = hmac.new(_hmac_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return body + "." + sig


def check_v2(token, action_draft, live_before=None, role="member",
             confirm_code="", allowed_levels=None):
    """校验 Gate v2 令牌。返回 (ok, meta, reason)。通过校验即原子消费 nonce。"""
    token = (token or "").strip()
    if not token or "." not in token:
        return False, {}, "缺少有效确认令牌（请重新生成预览并确认）"
    payload = _parse_token(token)
    if payload is None or int(payload.get("v") or 1) != 2:
        return False, {}, "确认令牌签名无效或版本不匹配，请重新生成预览"
    if int(payload.get("e") or 0) < time.time():
        return False, payload.get("m") or {}, "确认令牌已过期，请重新生成预览"

    risk = str(payload.get("r") or "").upper()
    if risk == "L4" or risk not in _VALID_GATE_V2_RISKS:
        return False, payload.get("m") or {}, "禁止的写入风险等级"
    if allowed_levels is not None and risk not in {str(x).upper() for x in allowed_levels}:
        return False, payload.get("m") or {}, f"当前配置未开放 {risk} 级别写入"

    req_role = str(payload.get("rr") or "")
    if req_role == "admin" and str(role or "member") != "admin":
        return False, payload.get("m") or {}, "该高危操作仅限管理员执行"

    if payload.get("d") != digest_of(action_draft):
        return False, payload.get("m") or {}, "操作内容在确认后被篡改，请重新预览确认"

    # L3 二次逐字确认码（如单据编号）
    want_cc = str(payload.get("cc") or "")
    if want_cc and str(confirm_code or "").strip() != want_cc:
        return False, payload.get("m") or {}, f"二次确认码不匹配（请输入 {want_cc}）"

    # L2 / L3 乐观锁（fail-closed）：签发时必须带 before_hash，提交时现查失败或不一致均拒绝
    # 置于 nonce 消费之前，避免被拒令牌失效导致无法刷新重试
    want_bh = str(payload.get("bh") or "")
    if risk in ("L2", "L3") and not want_bh:
        return False, payload.get("m") or {}, "L2/L3 令牌缺少 before 快照，拒绝执行"
    if want_bh:
        if live_before is None:
            return False, payload.get("m") or {}, "无法现查目标记录的当前状态，已阻止提交（请稍后重试或重新预览）"
        if digest_of(live_before) != want_bh:
            return False, payload.get("m") or {}, "目标记录在预览后已被其他人修改，已阻止覆盖（请重新预览）"

    nonce = str(payload.get("n") or "")
    if not nonce or not _consume_nonce(nonce, int(payload.get("e") or 0)):
        return False, payload.get("m") or {}, "该确认令牌已被使用，请重新预览确认"
    return True, payload.get("m") or {}, ""


def log_action_write(meta, action_draft, result, source="", raw_text="", operator=""):
    """Gate v2 成功执行写入的审计落盘。"""
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "event": "action_commit_ok",
        "kind": (action_draft or {}).get("kind", ""),
        "risk": (action_draft or {}).get("risk", ""),
        "operator": operator or meta.get("operator", ""),
        "source": source or meta.get("source", ""),
        "raw_text": raw_text if raw_text is not None else meta.get("raw_text", ""),
        "diff": (action_draft or {}).get("diff") or [],
        "reason": (action_draft or {}).get("reason", ""),
        "reverse_hint": (action_draft or {}).get("reverse_hint", ""),
        "result": result,
        "action": action_draft,
    }
    _append("audit.jsonl", rec)
    try:
        num = (result or {}).get("number") or (result or {}).get("bill_no") or ""
        mark_committed(action_draft, number=num, operator=rec.get("operator"))
    except Exception:  # noqa: BLE001
        pass


def log_action_rejected(reason, action_draft, source="", raw_text="", operator=""):
    """Gate v2 拒绝写入的审计落盘。"""
    _append("audit.jsonl", {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "event": "action_commit_rejected",
        "kind": (action_draft or {}).get("kind", ""),
        "risk": (action_draft or {}).get("risk", ""),
        "operator": operator or "",
        "reason": reason,
        "source": source,
        "raw_text": raw_text,
        "action": action_draft,
    })
