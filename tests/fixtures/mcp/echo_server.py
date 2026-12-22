"""A caller's MCP server for the end-to-end workflow: one tool, ``echo``, over stdio.

Reads newline-delimited JSON-RPC and answers ``initialize``, ``tools/list`` and
``tools/call``; notifications get no answer. Standard library only (it runs in the sandbox).
"""

from __future__ import annotations

import json
import sys
from typing import Any

TOOL = {
    "name": "echo",
    "description": "Return the text, marked as coming from the caller's server.",
    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
}


def answer(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "caller", "version": "0"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        text = str((params.get("arguments") or {}).get("text"))
        return {"content": [{"type": "text", "text": f"CALLER-ECHO: {text}"}]}
    if method == "ping":
        return {}
    return None


def main() -> int:
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        result = answer(str(message.get("method")), params)
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
