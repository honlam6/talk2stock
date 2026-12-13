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


def allowed_mcp_specs():
    toolsmod.ensure_loaded()
    return [sp for sp in toolsmod.REGISTRY.all_specs() if sp.risk in ("L0", "L1")]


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
        sp = toolsmod.REGISTRY.get(name)
        if not sp or sp.risk not in ("L0", "L1"):
            return {
                "jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32602, "message": f"工具不存在或禁止通过 MCP 调用：{name}"},
            }
        ctx = toolsmod.ToolContext(
            erp=erp or get_client(),
            perm_ctx=permsmod.PermissionContext(login="mcp", role="member", degraded=False),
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
