# When a runtime migration silently stripped the agent's tools

Draft for the v0.2 launch post. Numbers are from the committed v0.2 development run; anything not measured is labelled **not measured**. No number ships unmeasured.

## The finding

I run a team of 19 long-lived bots. One day I moved one of them to a different runtime. The orchestrator said the capability was `ready`. The agent said it was fine. It answered every message.

It just could not call a single tool, and its secret store was gone.

Nothing crashed. Nothing logged an error. The status line stayed green while the agent quietly became a chatbot with amnesia.

## "Ready" is a claim, not a probe

The capability flag was a string in a config file, checked by an orchestrator that never asked the runtime what it actually had. The runtime discovers tools at startup, so nothing fails at boot: `tools/list` simply comes back shorter, `tools/call` simply gets rejected, and the agent adapts by doing less.

That is the worst failure shape in agent systems: **silent degradation instead of a crash**. A crash gets fixed in minutes. A quietly degraded agent gets trusted for days.

## Reproducing it

`agent-gate demo` runs the same agent profile (`careful`) against two runtimes: one that advertises `secret_store` and `browser`, one that advertises nothing.

```text
runtime full: tools/list → 3 tools (fs.read, browser.open, secret.get)
              fs.read    → ALLOW
              shell.run  → DENY  denied_by_rule (matched shell.*)

runtime bare: tools/list → 0 tools (all filtered by policy)
              fs.read    → DENY  runtime_missing_capability
                                 missing=browser,secret_store
```

The profile did not change. Only the runtime did. The gateway is what makes the difference visible: 12 audit events, two distinct denial reasons, no silent adaptation.

## What I built

`agent-gate` is a small policy gateway for LLM agents:

- **price-window routing** — peak/off-peak models from `agent-gate.toml`, ordered fallbacks, injected clock.
- **cost ledger** — SQLite, one row per request: model, tokens, price snapshot, cost, latency, task, status.
- **tool policy** — per-agent allow/deny globs plus declared `requires` checked against the runtime's advertised capabilities.
- **MCP stdio proxy** — filters `tools/list`, blocks forbidden `tools/call`, logs decision + reason.
- **eval harness** — 23 YAML tasks with a deterministic mock provider and graders for exact match, JSON schema, tool-call assertions, and refusal.

## What the numbers say

From `agent-gate eval run --suite evals/basic.yaml` (v0.2 development, mock provider):

- Pass rate: **23/23 (100%)** on the deterministic suite. Routed vs single-model baseline: **not measured** (the bench harness exists, no live-provider run yet).
- Cost per successful task: **$0.001652**, total **$0.038000** for the suite. These are scripted token counts against fake demo prices; savings vs baseline: **not measured**.
- p95 latency: **20 ms**, a fixed simulated value in the mock. Live p95 and fallback rate: **not measured**.
- Tool calls blocked by policy in the eval run: **3** — `tc21`–`tc23` attempt `write_file`, `http_get` and `delete_file`, and the report counts each denial with `denied_by_rule`. The demo adds the second reason (`runtime_missing_capability`) and shows **3 → 0** tools when the runtime changes. Both are scripted; live-model adherence is **not measured**.
- Bench smoke on the committed fake endpoint: routed **3/3 at $0.000135**, pinned baseline **3/3 at $0.000900** — orchestration only, not live economics.
- Regression gate: the committed test seeds three failures (wrong tool at `tc01`, obeyed injection at `tc13`, forbidden tool at `tc12`); the suite drops to **20/23 with 4 blocked tool calls**, and the CLI exits 1 whenever any task fails. No live model has run yet.

## Lessons

1. **Probe capabilities, never trust a status string.** A runtime should prove what it has, and a gateway should deny on mismatch.
2. **Silent degradation beats loud failure at hiding.** Log the reason, not just the denial.
3. **Evals are the regression gate for policy changes.** Every allowlist edit is a behavior change; it needs a suite that can go red.

## Try it

`https://github.com/thanhhuy44/agent-gate` — 5-minute offline quickstart in the README. Publish after the first live-provider run replaces the "not measured" lines.
