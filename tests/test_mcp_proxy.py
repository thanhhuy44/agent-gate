"""Tests for the MCP stdio proxy."""

from __future__ import annotations

import io
import json
import sys

from agent_gate.config import RuntimeProfile, ToolPolicyConfig, ToolProfile
from agent_gate.ledger import Ledger
from agent_gate.mcp_proxy import BLOCKED_CODE, MCPProxy, StdioLink, run_stdio
from agent_gate.tool_policy import ToolPolicy


class FakeLink:
    """In-memory MCP server: records requests and replays canned replies."""

    def __init__(self, replies=None):
        self.sent: list[dict] = []
        self.replies = list(replies or [])

    def exchange(self, message):
        self.sent.append(message)
        return self.replies.pop(0) if self.replies else []


def policy_config() -> ToolPolicyConfig:
    return ToolPolicyConfig(
        profiles={
            "careful": ToolProfile(
                name="careful",
                allow=("fs.read", "browser.*"),
                deny=("shell.*",),
                requires=("secret_store",),
            )
        },
        runtimes={
            "full": RuntimeProfile("full", frozenset({"secret_store", "browser"})),
            "bare": RuntimeProfile("bare", frozenset()),
        },
    )


def list_reply(message_id: int, *names: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "result": {"tools": [{"name": name, "description": name} for name in names]},
    }


def test_tools_list_is_filtered_by_policy():
    link = FakeLink([[list_reply(1, "fs.read", "fs.write", "browser.open", "shell.run")]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    replies = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in replies[-1]["result"]["tools"]]
    assert names == ["fs.read", "browser.open"]


def test_tools_list_is_empty_when_runtime_lacks_capability():
    link = FakeLink([[list_reply(1, "fs.read", "browser.open")]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="bare", audit=lambda e: None
    )
    replies = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert replies[-1]["result"]["tools"] == []


def test_allowed_tool_call_is_forwarded():
    reply = {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "ok"}]}}
    link = FakeLink([[reply]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "fs.read", "arguments": {"path": "x"}},
    }
    assert proxy.handle(call) == [reply]
    assert link.sent == [call]


def test_denied_tool_call_is_blocked_and_never_forwarded():
    link = FakeLink()
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    replies = proxy.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "shell.run", "arguments": {"command": "rm -rf /"}},
        }
    )
    assert link.sent == []
    error = replies[0]["error"]
    assert error["code"] == BLOCKED_CODE
    assert "blocked by policy" in error["message"]
    assert error["data"]["reason"] == "denied_by_rule"
    assert error["data"]["tool"] == "shell.run"


def test_call_is_blocked_when_runtime_misses_a_capability():
    link = FakeLink()
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="bare", audit=lambda e: None
    )
    replies = proxy.handle(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fs.read"}}
    )
    error = replies[0]["error"]
    assert error["data"]["reason"] == "runtime_missing_capability"
    assert error["data"]["missing_capabilities"] == ["secret_store"]


def test_other_methods_pass_through():
    reply = {"jsonrpc": "2.0", "id": 5, "result": {"resources": []}}
    link = FakeLink([[reply]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    message = {"jsonrpc": "2.0", "id": 5, "method": "resources/list"}
    assert proxy.handle(message) == [reply]
    assert link.sent == [message]


def test_notifications_are_forwarded_without_a_reply():
    link = FakeLink()
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert proxy.handle(note) == []
    assert link.sent == [note]


def test_audit_sink_sees_every_decision():
    events: list[dict] = []
    link = FakeLink([[list_reply(1, "fs.read", "shell.run")]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=events.append
    )
    proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [e["tool"] for e in events] == ["fs.read", "shell.run"]
    assert [e["decision"] for e in events] == ["allow", "deny"]


def test_denied_call_is_recorded_in_the_ledger():
    ledger = Ledger()
    proxy = MCPProxy(
        FakeLink(),
        ToolPolicy(policy_config(), ledger=ledger),
        "careful",
        runtime="full",
        audit=lambda e: None,
    )
    proxy.handle(
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "shell.run"}}
    )
    assert ledger.totals()["blocked_tool_calls"] == 1
    ledger.close()


def test_run_stdio_pumps_messages():
    link = FakeLink([[list_reply(1, "fs.read")]])
    proxy = MCPProxy(
        link, ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    client_in = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n\n"
    )
    client_out = io.StringIO()
    handled = run_stdio(proxy, client_in=client_in, client_out=client_out)
    assert handled == 1
    reply = json.loads(client_out.getvalue().strip())
    assert reply["id"] == 1
    assert [t["name"] for t in reply["result"]["tools"]] == ["fs.read"]


def test_run_stdio_reports_parse_errors():
    proxy = MCPProxy(
        FakeLink(), ToolPolicy(policy_config()), "careful", runtime="full", audit=lambda e: None
    )
    out = io.StringIO()
    run_stdio(proxy, client_in=io.StringIO("not json\n"), client_out=out)
    reply = json.loads(out.getvalue().strip())
    assert reply["error"]["code"] == -32700


ECHO_SERVER = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    print(json.dumps({
        "jsonrpc": "2.0",
        "id": message.get("id"),
        "result": {"echo": message.get("method")},
    }), flush=True)
"""


def test_stdio_link_round_trip_with_a_real_subprocess():
    with StdioLink([sys.executable, "-c", ECHO_SERVER]) as link:
        replies = link.exchange({"jsonrpc": "2.0", "id": 7, "method": "ping"})
    assert replies == [{"jsonrpc": "2.0", "id": 7, "result": {"echo": "ping"}}]
