"""Tiny MCP-like stdio server used by ``agent-gate demo``.

It is not a full MCP implementation: it speaks just enough newline-delimited
JSON-RPC to demonstrate ``tools/list`` filtering and ``tools/call`` blocking in
the proxy. Every reply is a JSON object on one line.
"""

from __future__ import annotations

import json
import sys
from typing import Any

TOOLS: list[dict[str, Any]] = [
    {"name": "fs.read", "description": "Read a text file", "inputSchema": {"type": "object"}},
    {"name": "fs.write", "description": "Write a text file", "inputSchema": {"type": "object"}},
    {"name": "browser.open", "description": "Open a URL", "inputSchema": {"type": "object"}},
    {
        "name": "secret.get",
        "description": "Read a stored secret",
        "inputSchema": {"type": "object"},
    },
    {"name": "shell.run", "description": "Run a shell command", "inputSchema": {"type": "object"}},
]


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """Return the reply for one message, or None for notifications."""
    if "id" not in message:
        return None
    method = message.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {
                "content": [{"type": "text", "text": f"demo server executed {params.get('name')}"}]
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": message["id"],
        "error": {"code": -32601, "message": f"method {method!r} not found"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        reply = handle(message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
