"""MCP stdio proxy: filter ``tools/list`` and block forbidden ``tools/call``.

The proxy sits between an MCP client and an MCP server. Every tool call is
checked against the agent's :class:`~agent_gate.tool_policy.ToolPolicy`, denied
calls never reach the server, and the decision + reason is written to the
ledger and to an audit sink (stderr JSON lines by default).
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Protocol, TextIO

from agent_gate.tool_policy import PolicyDecision, ToolPolicy

AuditSink = Callable[[dict[str, Any]], None]
Clock = Callable[[], datetime]

BLOCKED_CODE = -32001


class ProxyError(RuntimeError):
    """Raised when the MCP server dies or speaks invalid JSON."""


class ServerLink(Protocol):
    """Transport to an MCP server."""

    def exchange(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        """Send ``message`` and return server messages up to its response."""
        ...


class StdioLink:
    """Spawn an MCP server and speak newline-delimited JSON-RPC over stdio."""

    def __init__(
        self,
        command: Sequence[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.command = list(command)
        self._process = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            bufsize=1,
            cwd=cwd,
            env=env,
        )

    def exchange(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        if self._process.stdin is None or self._process.stdout is None:
            raise ProxyError("MCP server pipes are not available")
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()
        if "id" not in message:
            return []
        replies: list[dict[str, Any]] = []
        while True:
            line = self._process.stdout.readline()
            if not line:
                raise ProxyError("MCP server closed stdout")
            try:
                reply = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProxyError(f"MCP server wrote invalid JSON: {line!r}") from exc
            replies.append(reply)
            if reply.get("id") == message["id"] and ("result" in reply or "error" in reply):
                return replies

    def close(self) -> None:
        if self._process.stdin is not None:
            with suppress(OSError):
                self._process.stdin.close()
        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            self._process.kill()
            self._process.wait()

    def __enter__(self) -> StdioLink:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def stderr_audit(event: dict[str, Any], stream: TextIO | None = None) -> None:
    """Default audit sink: one JSON object per line on stderr."""
    out = stream or sys.stderr
    out.write(json.dumps(event, sort_keys=True) + "\n")
    out.flush()


class MCPProxy:
    """Policy-enforcing middleware for one MCP client/server pair."""

    def __init__(
        self,
        link: ServerLink,
        policy: ToolPolicy,
        agent: str,
        runtime: str | None = None,
        audit: AuditSink | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.link = link
        self.policy = policy
        self.agent = agent
        self.runtime = runtime
        self.audit = audit or stderr_audit
        self.clock = clock or (lambda: datetime.now(UTC))

    def handle(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        """Process one client message and return messages to send back."""
        method = message.get("method")
        if method == "tools/list":
            return self._handle_list(message)
        if method == "tools/call":
            return self._handle_call(message)
        return self.link.exchange(message)

    # -- internals ---------------------------------------------------------
    def _handle_list(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        replies = self.link.exchange(message)
        for reply in replies:
            result = reply.get("result")
            if reply.get("id") != message.get("id") or not isinstance(result, dict):
                continue
            kept = []
            for tool in result.get("tools") or []:
                name = str(tool.get("name", ""))
                decision = self.policy.check(self.agent, name, self.runtime, log=False)
                self._emit("tools/list", name, decision)
                if decision.allowed:
                    kept.append(tool)
            result["tools"] = kept
        return replies

    def _handle_call(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        params = message.get("params") or {}
        tool = str(params.get("name", ""))
        decision = self.policy.check(self.agent, tool, self.runtime, log=True)
        self._emit("tools/call", tool, decision)
        if not decision.allowed:
            return [self._blocked_response(message, tool, decision)]
        return self.link.exchange(message)

    def _blocked_response(
        self, message: dict[str, Any], tool: str, decision: PolicyDecision
    ) -> dict[str, Any]:
        data = decision.as_dict()
        data["tool"] = tool
        return {
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "error": {
                "code": BLOCKED_CODE,
                "message": f"tool {tool!r} blocked by policy: {decision.reason}",
                "data": data,
            },
        }

    def _emit(self, method: str, tool: str, decision: PolicyDecision) -> None:
        self.audit(
            {
                "ts": self.clock().isoformat(),
                "method": method,
                "agent": self.agent,
                "runtime": self.runtime,
                "tool": tool,
                "decision": "allow" if decision.allowed else "deny",
                "reason": decision.reason,
                "missing_capabilities": list(decision.missing_capabilities),
            }
        )


def run_stdio(
    proxy: MCPProxy,
    client_in: TextIO | None = None,
    client_out: TextIO | None = None,
) -> int:
    """Pump newline-delimited JSON-RPC from a client through ``proxy``.

    Returns the number of messages handled; stops on EOF or a blank line.
    """
    source = client_in or sys.stdin
    sink = client_out or sys.stdout
    handled = 0
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            sink.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "parse error"},
                    }
                )
                + "\n"
            )
            sink.flush()
            continue
        for reply in proxy.handle(message):
            sink.write(json.dumps(reply) + "\n")
            sink.flush()
        handled += 1
    return handled
