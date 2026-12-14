# agent-gate — project brief (v0.1)

## One line

An open-source policy gateway for LLM agents: price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate.

## Why this exists (the CV story)

The hiring market for AI/agent engineers rewards public, runnable artefacts with measured results, not demos:
- Supabase lists "an MCP server, an evaluation harness, or writing on agent reliability" as a strong signal.
- Anthropic's FDE listing asks for MCP servers, sub-agents, and evaluation frameworks.
- Multiple 2026 portfolio guides rank "agent with guardrails + eval harness" and "cost/latency write-up" at the top.

The founder's real finding from operating a 19-bot agent team: **moving an agent to a different runtime silently strips tool access and secrets, while the orchestrator still reports the capability as "ready"**. Nobody documents this. This project turns that finding into a product-shaped artefact with numbers.

## Non-goals

- Not a trading system. No crypto, no orders, no exchange code. Nothing copied from private client repos.
- Not another chatbot / RAG demo / agent framework.
- No UI in v0.1 (CLI + HTTP proxy only). A small read-only dashboard is v0.2 at the earliest.
- No paid API required for tests or CI.

## v0.1 scope (what must exist)

### 1. Router (`agent_gate/router.py`)
- Rules loaded from `agent-gate.toml`: time windows (e.g. peak 08:00–11:00, 13:00–17:00 Mon–Fri, Asia/Saigon), model per window, ordered fallback chain.
- `resolve(agent, now)` returns a `RouteDecision(model, reason, fallbacks, window)`.
- Injected clock for deterministic tests.
- Optional budget guard: refuse a route when the agent's daily spend cap is exhausted.

### 2. Cost ledger (`agent_gate/ledger.py`)
- SQLite. One row per request: ts, agent, model, tokens_in, tokens_out, price snapshot, cost_usd, task_id, latency_ms, status.
- Aggregations: per task, per agent, per day; cost per successful task.
- Prices come from a versioned `prices.toml`, not hardcoded.

### 3. Tool policy (`agent_gate/tool_policy.py`)
- Profile per agent/runtime in `agent-gate.toml`: allowed tools (glob patterns), denied tools, required capabilities (`secret_store`, `browser`, `mcp`).
- `check(agent, tool)` → allow/deny with a machine-readable reason.
- Denial is logged to the ledger and surfaced in traces.
- This is where the runtime-migration failure mode is encoded: a profile declares `requires = ["secret_store"]`; the runtime advertises which capabilities it has; mismatch = deny with `runtime_missing_capability`.

### 4. Evaluate harness (`agent_gate/eval/`)
- Suite files in YAML: task id, prompt, allowed tools, expected outcome.
- Graders: exact match, JSON-schema validation, tool-call assertions (called / not called / arg subset), refusal-expected.
- `agent-gate eval run --suite evals/basic.yaml` prints a table and writes JSON.
- Exit code 1 on regression. Runnable in CI with a deterministic `MockProvider`.
- 20 tasks minimum across: correct tool choice, wrong-tool distractor, refusal when out of scope, injection-in-tool-output, budget exhaustion.

### 5. OpenAI-compatible proxy (`agent_gate/proxy.py`)
- FastAPI + httpx: `POST /v1/chat/completions` passthrough that applies routing/fallback and writes the ledger.
- `GET /healthz`, `GET /v1/ledger/summary`.
- Works against any OpenAI-compatible base URL; `MockProvider` for tests.

### 6. MCP stdio proxy (`agent_gate/mcp_proxy.py`) — core differentiator
- Spawn an MCP server, speak JSON-RPC over stdio, filter `tools/list` by policy and block `tools/call` that the profile forbids.
- Log every call with decision + reason.
- Demo: same agent profile against two "runtimes" (one with secret_store, one without) → tool list shrinks, calls are denied with a readable reason.

### 7. CLI (`agent-gate`)
`route`, `run`, `eval`, `ledger`, `policy check`, `mcp-proxy`.

### 8. Docs
- README: what/why, 5-minute quickstart, ASCII architecture, threat model, limitations, roadmap.
- `docs/blog-draft.md`: the runtime-migration story with measured numbers (fill from real runs).
- `docs/CV-BULLETS.md`: three bullets with placeholders for numbers.

## Acceptance criteria (v0.1 done)

- `pip install -e .` (or `uv sync`) then `agent-gate demo` works offline, end to end, in under 5 minutes.
- `pytest -q` ≥ 40 tests, all green, no network.
- `agent-gate eval run --suite evals/basic.yaml` produces a stable report: pass rate, cost/success, p95 latency, blocked-tool count.
- `ruff check .` clean; GitHub Actions workflow runs lint + tests + eval.
- README quickstart verified from a clean shell (recording the exact commands in the README).
- No secrets, no client code, Apache-2.0.

## Milestones

| Stage | Owner | Deliverable | Check |
|---|---|---|---|
| 1. Skeleton + router + ledger | BE Dev | package installs, `agent-gate route` + `ledger report` work | pytest on router/ledger; demo with fake clock |
| 2. Tool policy + MCP proxy | BE Dev | filtered tools/list, denied calls logged | 6 scenario tests incl. runtime-missing-capability |
| 3. Eval harness + 20 tasks | QC | `agent-gate eval run` + JSON report | suite green on mock, red on seeded regression |
| 4. Proxy + CLI polish + demo | BE Dev | `agent-gate demo` offline | fresh-clone quickstart < 5 min |
| 5. Docs + numbers | PM | README, blog draft, CV bullets | numbers copied from real eval output |

## Working rules

- Repo: this one. Python 3.12+. `ruff` + `pytest`.
- Conventional commits, one concern per commit.
- Every claim in docs must be reproducible by a command in the repo.
- No secrets in the repo, ever. Config examples use fake values.
- If blocked on a decision: write the options + recommendation in the group, do not stall silently.

## Numbers we want to publish (v1)

- cost per successful task, routed vs single-model baseline (% saved)
- pass rate, routed vs baseline (must not regress)
- fallback rate and p95 latency
- tool calls blocked by policy, by reason
- one real failure found by the eval suite before release
