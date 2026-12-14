# CV bullets (draft)

Numbers marked `{X}` are placeholders; each is replaced with a value copied from a real eval run before use. Do not ship a bullet with a guessed number.

- Built **agent-gate**, an open-source policy gateway for LLM agents (Python 3.12, FastAPI, SQLite, MCP stdio proxy) with price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate; {X} tests green, `ruff` clean, CI runs lint + tests + eval.

- Designed a 20-task eval harness covering tool choice, distractors, refusals, injection in tool output, and budget exhaustion; routed configuration held pass rate at {X}% (baseline {X}%) while cutting cost per successful task by {X}% (${X} → ${X}).

- Diagnosed and encoded a silent runtime-migration failure mode — the orchestrator reports a capability as `ready` while the runtime has stripped tools and secrets — as `runtime_missing_capability` policy denials with machine-readable reasons; {X} tool calls blocked, p95 latency {X} ms.
