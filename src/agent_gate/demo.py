"""Offline end-to-end demo behind ``agent-gate demo``.

It exercises the router (fake clock), the ledger, the tool policy with two
runtimes, the MCP stdio proxy against a real subprocess, and the HTTP proxy
through FastAPI's test client. No network and no paid API are involved.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import agent_gate
from agent_gate.config import (
    BudgetConfig,
    GateConfig,
    Price,
    PriceBook,
    RouterConfig,
    RuntimeProfile,
    TimeWindow,
    ToolPolicyConfig,
    ToolProfile,
)
from agent_gate.ledger import Ledger, LedgerEntry
from agent_gate.mcp_proxy import MCPProxy, StdioLink
from agent_gate.proxy import MockUpstream, create_app
from agent_gate.router import Router
from agent_gate.tool_policy import ToolPolicy

TZ_NAME = "Asia/Saigon"
WEEKDAYS = frozenset({0, 1, 2, 3, 4})


def demo_config() -> GateConfig:
    """Self-contained config so the demo works from any install location."""
    router = RouterConfig(
        timezone=TZ_NAME,
        default_model="economy-model",
        fallbacks=("economy-model", "standard-model", "premium-model"),
        windows=(
            TimeWindow("peak-morning", WEEKDAYS, time(8), time(11), "premium-model", "peak"),
            TimeWindow("peak-afternoon", WEEKDAYS, time(13), time(17), "standard-model", "peak"),
        ),
        budget=BudgetConfig(daily_cap_usd=10.0),
    )
    policy = ToolPolicyConfig(
        profiles={
            "careful": ToolProfile(
                name="careful",
                allow=("fs.read", "browser.*", "secret.get"),
                deny=("shell.*",),
                requires=("secret_store", "browser"),
            ),
            "default": ToolProfile(name="default", allow=("fs.read",)),
        },
        runtimes={
            "full": RuntimeProfile("full", frozenset({"secret_store", "browser", "mcp"})),
            "bare": RuntimeProfile("bare", frozenset()),
        },
    )
    prices = PriceBook(
        version="demo-2026-12",
        prices={
            "economy-model": Price("economy-model", 0.15, 0.60),
            "standard-model": Price("standard-model", 1.0, 4.0),
            "premium-model": Price("premium-model", 3.0, 15.0),
        },
    )
    return GateConfig(router=router, tool_policy=policy, prices=prices)


def _moment(hour: int, minute: int = 0) -> datetime:
    # 2026-12-14 is a Monday.
    return datetime(2026, 12, 14, hour, minute, tzinfo=ZoneInfo(TZ_NAME))


def _demo_server_env() -> dict[str, str]:
    """Make ``python -m agent_gate._demo_mcp_server`` importable from a src checkout."""
    src_root = Path(agent_gate.__file__).resolve().parent.parent
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing}" if existing else str(src_root)
    return env


def _entry(
    config: GateConfig,
    agent: str,
    model: str,
    moment: datetime,
    tokens_in: int,
    tokens_out: int,
    task_id: str,
    status: str = "ok",
) -> LedgerEntry:
    prices = config.prices
    cost = prices.cost(model, tokens_in, tokens_out) if prices else 0.0
    snapshot = prices.snapshot(model) if prices else {}
    return LedgerEntry(
        agent=agent,
        model=model,
        ts=moment,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        price_snapshot=snapshot,
        cost_usd=cost if status == "ok" else 0.0,
        task_id=task_id,
        latency_ms=420.0,
        status=status,
    )


def run_demo(out=print) -> int:  # noqa: B008 - print is a fine default sink
    config = demo_config()
    out("agent-gate demo -- offline, deterministic, no network")
    out("")

    out("[1/5] router with an injected clock (Asia/Saigon)")
    router = Router(config.router)
    for label, moment in (
        ("Mon 09:30", _moment(9, 30)),
        ("Mon 12:30", _moment(12, 30)),
        ("Mon 14:00", _moment(14)),
        ("Sat 09:30", datetime(2026, 12, 19, 9, 30, tzinfo=ZoneInfo(TZ_NAME))),
    ):
        decision = router.resolve("demo-agent", moment)
        out(f"  {label}: {decision.model:<15} {decision.reason}")
    out("")

    with tempfile.TemporaryDirectory(prefix="agent-gate-demo-") as tmp:
        ledger = Ledger(Path(tmp) / "demo.db", timezone_name=TZ_NAME)
        out("[2/5] cost ledger (SQLite)")
        for entry in (
            _entry(config, "demo-agent", "premium-model", _moment(9, 15), 1200, 400, "task-1"),
            _entry(config, "demo-agent", "standard-model", _moment(9, 20), 800, 200, "task-1"),
            _entry(
                config,
                "demo-agent",
                "premium-model",
                _moment(9, 25),
                2000,
                600,
                "task-2",
                status="error",
            ),
            _entry(config, "demo-agent", "standard-model", _moment(9, 30), 1000, 300, "task-2"),
        ):
            ledger.record(entry)
        for row in ledger.summary("agent"):
            out(
                f"  agent={row['key']} requests={row['requests']} "
                f"cost=${row['cost_usd']:.6f} ok={row['successes']}"
            )
        per_task = ledger.cost_per_successful_task()
        out(
            f"  cost per successful task: ${per_task:.6f}" if per_task is not None else "  no tasks"
        )
        out("")

        out("[3/5] tool policy: same profile, two runtimes")
        policy = ToolPolicy(config.tool_policy, ledger=ledger)
        for runtime in ("full", "bare"):
            decision = policy.check("careful", "fs.read", runtime)
            suffix = (
                f", missing={','.join(decision.missing_capabilities)}"
                if decision.missing_capabilities
                else ""
            )
            out(
                f"  runtime={runtime:<4} fs.read -> "
                f"{'ALLOW' if decision.allowed else 'DENY'} ({decision.reason}{suffix})"
            )
        blocked = policy.check("careful", "shell.run", "full")
        out(f"  runtime=full shell.run -> DENY ({blocked.reason}, matched={blocked.matched})")
        out("")

        out("[4/5] MCP stdio proxy against a real subprocess")
        command = [sys.executable, "-m", "agent_gate._demo_mcp_server"]
        audit: list[dict] = []
        with StdioLink(command, env=_demo_server_env()) as link:
            proxy = MCPProxy(link, policy, "careful", runtime="full", audit=audit.append)
            replies = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = [tool["name"] for tool in replies[-1]["result"]["tools"]]
            out(f"  runtime=full tools/list -> {names}")
            call = proxy.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "fs.read", "arguments": {"path": "README.md"}},
                }
            )
            out(f"  runtime=full tools/call fs.read -> {call[-1]['result']['content'][0]['text']}")
            denied = proxy.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "shell.run", "arguments": {"command": "rm -rf /"}},
                }
            )
            out(f"  runtime=full tools/call shell.run -> blocked: {denied[0]['error']['message']}")
        with StdioLink(command, env=_demo_server_env()) as link:
            proxy = MCPProxy(link, policy, "careful", runtime="bare", audit=audit.append)
            replies = proxy.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
            out(f"  runtime=bare tools/list -> {replies[-1]['result']['tools']} (all filtered)")
        out(f"  audit events recorded: {len(audit)}")
        out("")

        out("[5/5] OpenAI-compatible proxy (FastAPI test client)")
        proxy_ledger = Ledger(":memory:", timezone_name=TZ_NAME)
        app = create_app(
            config,
            proxy_ledger,
            clock=lambda: _moment(9, 30),
            upstream=MockUpstream(reply="hello from agent-gate"),
        )
        client = TestClient(app)
        out(f"  GET /healthz -> {client.get('/healthz').json()['status']}")
        response = client.post(
            "/v1/chat/completions",
            json={
                "agent": "demo-agent",
                "task_id": "proxy-1",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        body = response.json()
        out(
            f"  POST /v1/chat/completions -> {response.status_code} "
            f"model={body['agent_gate']['model']} reason={body['agent_gate']['reason']}"
        )
        summary = client.get("/v1/ledger/summary").json()
        out(
            f"  GET /v1/ledger/summary -> requests={summary['totals']['requests']} "
            f"cost=${summary['totals']['cost_usd']:.6f}"
        )
        proxy_ledger.close()
        ledger.close()

    out("")
    out("demo complete: routing, ledger, policy, MCP proxy and HTTP proxy ran offline.")
    return 0
