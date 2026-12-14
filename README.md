# agent-gate

A policy gateway for LLM agents: price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate.

> Status: v0.1 in development. Numbers marked `{X}` are filled from real eval runs before release. Commands marked `{…}` land as the corresponding stage completes.

## What it is

`agent-gate` sits between an agent runtime and the outside world (LLM provider, MCP tools) and enforces three things:

- **Which model** a request may use right now, based on price windows and an ordered fallback chain.
- **Which tools** an agent may call, based on a per-agent profile and the capabilities the runtime actually advertises.
- **What it cost** — every request and every blocked tool call is written to a local ledger with a machine-readable reason.

On top of that, an eval harness answers the question a gateway needs answered: *did a policy change make the agent worse?*

## Why: the failure that started this

Moving an agent to a different runtime can silently strip its tool access and secrets while the orchestrator still reports the capability as `ready`.

Nothing crashes. The agent keeps answering, just without the tools it needs, and the status line stays green. This project encodes that failure mode as a first-class policy check: a profile declares `requires = ["secret_store"]`, the runtime advertises what it actually has, and a mismatch is denied with `runtime_missing_capability` instead of being ignored.

## Architecture

```text
                    ┌────────────────────────────────────────────┐
 OpenAI-compatible  │  proxy.py (FastAPI)                        │
 client ───────────▶│  POST /v1/chat/completions                 │
                    │  GET  /healthz                             │
                    │  GET  /v1/ledger/summary                    │
                    └───────────────────┬────────────────────────┘
                                        │ resolve(agent, now)
                                        ▼
                    ┌────────────────────────────────────────────┐
                    │  router.py                                 │
                    │  price windows → model + fallbacks         │
                    │  optional daily budget guard               │
                    └───────────────────┬────────────────────────┘
                                        │
                          ┌─────────────┴─────────────┐
                          ▼                           ▼
                upstream LLM provider        ledger.py (SQLite)
                (any OpenAI-compatible)      one row per request:
                                             cost, tokens, latency,
                                             task, status
```

The MCP path is where tool policy is enforced:

```text
 agent runtime ──stdio JSON-RPC──▶ mcp_proxy.py ──▶ tool_policy.py ──▶ MCP server
                                      │
                                      ├─ filter tools/list by profile
                                      ├─ block forbidden tools/call
                                      └─ log every call: allow/deny + reason
```

And the eval path is the regression gate:

```text
 evals/*.yaml ──▶ eval/runner.py: run_suite(path, provider) ──▶ EvalReport
                       │                                          │
                       ├─ MockProvider (CI, offline)               ├─ table + JSON
                       └─ real provider (manual)                   └─ exit 1 on regression
```

## Quickstart (5 minutes)

Requires Python 3.12+.

```bash
git clone {REPO_URL}
cd agent-gate
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
agent-gate demo
```

`agent-gate demo` runs fully offline: it routes requests with a fixed clock, enforces a tool policy against two runtimes, runs the MCP stdio proxy, and exercises the HTTP proxy with a mock upstream.

Common commands:

```bash
agent-gate route --agent default --now 2026-12-14T09:30:00+07:00
agent-gate ledger report --db agent-gate.db
agent-gate policy check --agent careful --tool fs.read --runtime full
agent-gate eval run --suite evals/basic.yaml
agent-gate mcp-proxy --agent careful --runtime full -- python3 -m agent_gate._demo_mcp_server
```

## Configuration

Rules live in `agent-gate.toml`; prices live in a versioned `prices.toml` (never hardcoded). Illustrative shape:

```toml
[router]
timezone = "Asia/Saigon"

[[router.windows]]
name = "peak"
days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
start = "08:00"
end = "11:00"
model = "strong-model"
fallbacks = ["mid-model", "cheap-model"]

[[router.windows]]
name = "off-peak"
model = "cheap-model"

[agents.writer]
budget_usd_per_day = 5.0
allowed_tools = ["read", "write", "mcp.search.*"]
denied_tools = ["shell.*"]
requires = ["secret_store"]
```

The schema is finalized by the config loader; this snippet is illustrative, not a frozen contract.

## Threat model

| Threat | Mitigation | Where |
|---|---|---|
| Prompt injection via tool output | Injection tasks in the eval suite; tool allowlist limits what the injected agent can call | `eval/`, `tool_policy.py` |
| Silent capability loss after runtime migration | Profile `requires` vs runtime-advertised capabilities; deny `runtime_missing_capability` | `tool_policy.py`, `mcp_proxy.py` |
| Runaway spend | Daily budget guard per agent; every request recorded in the ledger | `router.py`, `ledger.py` |
| Secret leakage | No secrets in the repo; fake values in examples; gateway never logs secret values | config examples, logging |
| Tool overreach | Allow/deny globs per agent; every denial logged with a reason | `tool_policy.py` |
| Supply-chain drift | Pinned dependencies; CI runs ruff + pytest + eval | `pyproject.toml`, CI |

Out of scope for v0.1: OS-level sandboxing, network isolation, and multi-tenant auth.

## Limitations

- v0.1 is CLI + HTTP proxy only; there is no UI or dashboard yet.
- Enforcement covers traffic that goes through the gateway. An agent that can call tools directly bypasses the policy.
- Prices are static snapshots from `prices.toml`, not live provider billing.
- The eval suite is small and deterministic (mock provider); it checks behavior contracts, not general model quality.
- The SQLite ledger is single-node and has no retention policy yet.
- The proxy has no authentication in v0.1; bind it to localhost.
- All measured numbers in this README are placeholders until a real eval run is pasted in.

## Roadmap

- v0.2: read-only dashboard, richer denial reasons, more eval tasks, additional provider adapters.

## Repository layout

```text
agent_gate/
  router.py  ledger.py  tool_policy.py  proxy.py  mcp_proxy.py  cli.py  config.py
  eval/runner.py
evals/basic.yaml
tests/
docs/
```

## License

Apache-2.0.
