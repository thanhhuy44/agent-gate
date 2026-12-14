# When a runtime migration silently stripped the agent's tools

Draft skeleton for the v0.1 launch post. Every `{X}` is filled from a real `agent-gate eval run` output before publishing. No number ships unmeasured.

## The finding

I run a team of {X} long-lived bots. One day I moved one of them to a different runtime. The orchestrator said the capability was `ready`. The agent said it was fine. It answered every message.

It just could not call a single tool, and its secret store was gone.

Nothing crashed. Nothing logged an error. The status line stayed green while the agent quietly became a chatbot with amnesia.

## "Ready" is a claim, not a probe

The capability flag was a string in a config file, checked by an orchestrator that never asked the runtime what it actually had. The runtime discovers tools at startup, so nothing fails at boot: `tools/list` simply comes back shorter, `tools/call` simply gets rejected, and the agent adapts by doing less.

That is the worst failure shape in agent systems: **silent degradation instead of a crash**. A crash gets fixed in minutes. A quietly degraded agent gets trusted for days.

## Reproducing it

`agent-gate mcp-proxy` runs the same agent profile against two runtimes: one that advertises `secret_store`, one that does not.

```text
runtime A: tools/list → {X} tools, secret_store present → {X}/{X} calls allowed
runtime B: tools/list → {X} tools, secret_store missing → {X} calls denied
           reason: runtime_missing_capability
```

The profile did not change. Only the runtime did. The gateway is what makes the difference visible.

## What I built

`agent-gate` is a small policy gateway for LLM agents:

- **price-window routing** — peak/off-peak models from `agent-gate.toml`, ordered fallbacks, injected clock.
- **cost ledger** — SQLite, one row per request: model, tokens, price snapshot, cost, latency, task, status.
- **tool policy** — per-agent allow/deny globs plus declared `requires` checked against the runtime's advertised capabilities.
- **MCP stdio proxy** — filters `tools/list`, blocks forbidden `tools/call`, logs decision + reason.
- **eval harness** — 20 YAML tasks with deterministic mock provider and graders for exact match, JSON schema, tool-call assertions, refusal, and budget exhaustion.

## What the numbers say

From `agent-gate eval run --suite evals/basic.yaml` (real output pasted before publishing):

- Pass rate, routed vs single-model baseline: `{X}%` vs `{X}%`
- Cost per successful task: `${X}` vs `${X}` → `{X}%` saved
- p95 latency: `{X} ms`; fallback rate `{X}%`
- Tool calls blocked by policy: `{X}`, broken down by reason: `{X}`
- One real failure the suite caught before release: `{describe}`

## Lessons

1. **Probe capabilities, never trust a status string.** A runtime should prove what it has, and a gateway should deny on mismatch.
2. **Silent degradation beats loud failure at hiding.** Log the reason, not just the denial.
3. **Evals are the regression gate for policy changes.** Every allowlist edit is a behavior change; it needs a suite that can go red.

## Try it

`{REPO_URL}` — 5-minute offline quickstart in the README.
