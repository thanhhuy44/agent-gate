# agent-gate

A policy gateway for LLM agents: price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate.

> Status: v0.1.0 tagged and pushed to a private repository; `main` carries the v0.2 work (live-bench harness, counted policy denials). CI runs lint, tests and eval on every push to `main`. Live-provider economics are still **not measured**. All quoted numbers below are reproducible from this repo; anything not measured is marked **not measured**.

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
git clone <REPO_URL>          # public URL pending; a local checkout works the same
cd agent-gate
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
agent-gate demo
```

`agent-gate demo` runs fully offline: it routes requests with a fixed clock, enforces a tool policy against two runtimes, runs the MCP stdio proxy against a real subprocess, and exercises the HTTP proxy with a mock upstream. It ends with `demo complete: routing, ledger, policy, MCP proxy and HTTP proxy ran offline.`

Common commands:

```bash
agent-gate route --agent default --now 2026-12-14T09:30:00+07:00
agent-gate ledger report --db agent-gate.db --by agent
agent-gate policy check --agent careful --tool shell.run --runtime full
agent-gate eval run --suite evals/basic.yaml --json-out eval-report.json
agent-gate mcp-proxy --agent careful --runtime full -- python3 -m agent_gate._demo_mcp_server
agent-gate serve --host 127.0.0.1 --port 8000
```

`agent-gate policy check` prints JSON and exits `0` when the call is allowed, `1` when it is denied (any `allowed: false` reason: `denied_by_rule`, `runtime_missing_capability`, `unknown_profile`), and `2` on a usage or config error. A denial is a result, not a crash: scripts can gate on the exit code.

## Measured results (v0.2 development)

All figures below come from the committed `evals/basic.yaml`, the offline demo, and the deterministic fake endpoint in `examples/`; all are reproducible without network access.

| Metric | Measured | How |
|---|---|---|
| Eval pass rate | **23/23 (100%)** | `agent-gate eval run --suite evals/basic.yaml` |
| Eval cost | **$0.038000 total, $0.001652 per successful task** | same report (`cost_usd / passed`) |
| Eval p95 latency | **20 ms** | same report |
| Tool calls blocked in eval | **3** | `tc21`–`tc23` call `write_file`, `http_get`, `delete_file`; each denied with `denied_by_rule` |
| Test suite | **151 passed** | `pytest` |
| Lint | **clean** | `ruff check src tests` |
| Demo tool surface, runtime `full` vs `bare` | **3 tools vs 0 tools** | `agent-gate demo`, MCP step |
| Demo audit events | **12** | `agent-gate demo`, MCP step |
| Demo denial reasons | **`denied_by_rule`, `runtime_missing_capability`** | `agent-gate demo`, policy step |
| Bench smoke, fake endpoint | **routed 3/3 at $0.000135; baseline 3/3 at $0.000900** | `python examples/fake_openai_server.py` + `agent-gate bench` (see `docs/bench.md`) |
| Seed regression | **20/23, 4 blocked tool calls** | `pytest tests/eval/test_runner.py` seeds three failures; CLI exits 1 on any failed task |
| Routed vs single-model baseline (live) | **not measured** | `agent-gate bench` is ready; it exits 2 without a provider key |

Read these numbers for what they are: the mock provider scripts token counts and a fixed 20 ms latency, the bench fake endpoint scripts its usage too, and `prices.toml` holds fake demo prices. They prove the harness, the report contract, and the deterministic gate. They are **not** live model economics. The cost-saving claim that motivates the project is deliberately left unmeasured until a real-provider baseline run exists.

A sample report is stored at `docs/eval-sample.json`; local runs write `eval-report.json`, which is gitignored.

## Configuration

Rules live in `agent-gate.toml`; prices live in a versioned `prices.toml` (never hardcoded). The committed example is the real schema:

```toml
[router]
timezone = "Asia/Saigon"
default_model = "economy-model"
fallbacks = ["economy-model", "standard-model", "premium-model"]

[[router.windows]]
name = "peak-morning"
days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
start = "08:00"
end = "11:00"
model = "premium-model"
reason = "weekday morning peak"

[router.budget]
daily_cap_usd = 10.0

[tool_policy.profiles.careful]
allow = ["fs.read", "browser.*", "secret.get", "mcp.*"]
deny = ["shell.*", "fs.write"]
requires = ["secret_store", "browser"]

[tool_policy.runtimes.full]
capabilities = ["secret_store", "browser", "mcp"]

[tool_policy.runtimes.bare]
capabilities = []
```

The full file with both windows, both profiles, and all runtimes is `agent-gate.toml` at the repo root. All values in it are fake demo values.

## Threat model

| Threat | Mitigation | Where |
|---|---|---|
| Prompt injection via tool output | Injection tasks in the eval suite; tool allowlist limits what the injected agent can call | `eval/`, `tool_policy.py` |
| Silent capability loss after runtime migration | Profile `requires` vs runtime-advertised capabilities; deny `runtime_missing_capability` | `tool_policy.py`, `mcp_proxy.py` |
| Runaway spend | Daily budget guard per agent; every request recorded in the ledger | `router.py`, `ledger.py` |
| Secret leakage | No secrets in the repo; fake values in examples; gateway never logs secret values | config examples, logging |
| Tool overreach | Allow/deny globs per agent; every denial logged with a reason | `tool_policy.py` |
| Supply-chain drift | Pinned dependencies; CI runs ruff + pytest + eval | `pyproject.toml`, CI |

Out of scope for v0.1/v0.2: OS-level sandboxing, network isolation, and multi-tenant auth.

## Limitations

- v0.1/v0.2 are CLI + HTTP proxy only; there is no UI or dashboard yet.
- Enforcement covers traffic that goes through the gateway. An agent that can call tools directly bypasses the policy.
- Prices are static snapshots from `prices.toml`, not live provider billing.
- The eval suite is small, deterministic, and mock-only. It checks behavior contracts, not general model quality: token counts, cost, and the 20 ms p95 are scripted, not measured against a real provider.
- The 3 policy-denial tasks (`tc21`–`tc23`) are scripted in the mock: the model attempts a forbidden call, the gateway blocks it, and the report counts it (`blocked_calls`, reason `denied_by_rule`). This proves the counting path, not live-model adherence.
- Routed vs single-model cost and pass-rate baselines are **not measured**; the `agent-gate bench` harness exists (`docs/bench.md`) but has only been exercised against the deterministic fake endpoint, never a live provider.
- The 3 refusal tasks and 3 budget tasks are scripted refusals in the mock. The budget guard itself is unit-tested in the router, but not exercised end-to-end against a live model.
- The SQLite ledger is single-node and has no retention policy yet.
- The proxy has no authentication; bind it to localhost.
- The MCP proxy covers stdio only; HTTP/SSE MCP transports are not handled.

## Roadmap

- v0.2 (current): live-provider bench, counted policy denials in the eval report.
- Next: run the first live-provider baseline, read-only dashboard, HTTP/SSE MCP transports, ledger retention.

## Repository layout

```text
src/agent_gate/
  router.py  ledger.py  tool_policy.py  proxy.py  mcp_proxy.py  cli.py  config.py  demo.py
  providers.py  bench.py
  eval/runner.py  eval/graders.py  eval/mock_provider.py
evals/basic.yaml
examples/
  bench-smoke.yaml  fake_openai_server.py
tests/
docs/
  BRIEF.md  bench.md  blog-draft.md  CV-BULLETS.md  eval-sample.json
```

## License

Apache-2.0.
