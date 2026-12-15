#!/usr/bin/env python3
"""纯标准库 stdio JSON-RPC 2.0 MCP Server（P7）。

安全隔离：
- 仅暴露 risk in ("L0", "L1") 的只读与草稿生成工具；
- 绝不暴露 L2/L3/L4 工具，绝不提供直接 commit/execute 能力。
"""
import json
import os
import sys

if __name__ == "__main__":
    APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)
    from core import config as cfgmod  # noqa: E402
    from core import perms as permsmod  # noqa: E402
    from core import tools as toolsmod  # noqa: E402
    from core.erp import get_client  # noqa: E402
else:
    from . import config as cfgmod
    from . import perms as permsmod
    from . import tools as toolsmod
    from .erp import get_client

SERVER_INFO = {"name": "talk2stock-omni-erp", "version": "5.0.0"}
PROTOCOL_VERSION = "2024-11-05"

# T4：默认禁止通过 MCP 暴露的自由 SQL / 表结构探查（防止外部客户端不受控读全库）
MCP_SQL_TOOLS = ("sql_query", "db_schema")


def _cfg(omni_cfg=None):
    return omni_cfg if omni_cfg is not None else cfgmod.omni_config()


def mcp_role(omni_cfg=None):
    """MCP 运行档案：默认 member；仅显式配置 omni.mcp_role=admin 才视为管理员。"""
    cfg = _cfg(omni_cfg)
    return "admin" if str(cfg.get("mcp_role") or "member").strip().lower() == "admin" else "member"


def mcp_perm_ctx(omni_cfg=None):
    return permsmod.PermissionContext(login="mcp", role=mcp_role(omni_cfg), degraded=False)


def allowed_mcp_specs(omni_cfg=None):
    """MCP 可见工具集（tools/list 与 tools/call 共用同一判定，杜绝列表与调用不一致）。

    - 仅 L0/L1；L2/L3/L4 永久禁止；
    - 默认不暴露 sql_query / db_schema，仅当 `omni.mcp_allow_sql=True` 且以 admin 档案运行；
    - 遵守 `omni.domains` 与 `omni.write_levels`；`mcp_read_only=True` 或 write_levels 为空时只给 L0；
    - 逐个过 `perms.check_tool_allowed`（按钮/数据权限）。
    """
    toolsmod.ensure_loaded()
    cfg = _cfg(omni_cfg)
    levels = {str(x).upper() for x in (cfg.get("write_levels") or [])}
    read_only = bool(cfg.get("mcp_read_only"))
    allow_sql = bool(cfg.get("mcp_allow_sql")) and mcp_role(cfg) == "admin"
    domains = set(cfg.get("domains") or [])
    ctx = mcp_perm_ctx(cfg)
    out = []
    for sp in toolsmod.REGISTRY.all_specs():
        if sp.risk not in ("L0", "L1"):
            continue
        if sp.name in MCP_SQL_TOOLS and not allow_sql:
            continue
        if sp.risk == "L1" and (read_only or "L1" not in levels):
            continue
        if domains and sp.domain not in domains and sp.domain != "core":
            continue
        ok, _ = permsmod.check_tool_allowed(sp, perm_ctx=ctx, omni_cfg=cfg)
        if not ok:
            continue
        out.append(sp)
    return out


def handle_message(req, erp=None):
    """处理单条 MCP JSON-RPC 请求；通知消息（无 id）返回 None。"""
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    req_id = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "tools/list":
        specs = allowed_mcp_specs()
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": sp.name,
                        "description": f"[{sp.risk}/{sp.domain}] {sp.desc}",
                        "inputSchema": sp.args_schema,
                    }
                    for sp in specs
                ]
            },
        }
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        toolsmod.ensure_loaded()
        # T4：调用侧与列表侧同一判定（含 sql_query/db_schema 默认禁用与写等级门控）
        allowed = {sp.name: sp for sp in allowed_mcp_specs()}
        sp = allowed.get(name)
        if not sp:
            return {
                "jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32602, "message": f"工具不存在或禁止通过 MCP 调用：{name}"},
            }
        ctx = toolsmod.ToolContext(
            erp=erp or get_client(),
            perm_ctx=mcp_perm_ctx(),
            operator="mcp",
        )
        res = sp.handler(args, ctx)
        if isinstance(res, tuple) and len(res) == 3:
            data, note, extra = res
            payload = {"observation": data, "note": note, "extra": extra}
        elif isinstance(res, tuple) and len(res) == 2:
            data, note = res
            payload = {"observation": data, "note": note}
        else:
            payload = {"result": res}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
                "isError": bool(isinstance(payload.get("observation"), dict) and payload["observation"].get("error")),
            },
        }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main():
    erp = None
    try:
        erp = get_client()
    except Exception:
        erp = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle_message(req, erp=erp)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
