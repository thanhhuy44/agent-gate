# CV bullets (draft)

Numbers are from v0.1.0. Anything not measured stays labelled, not guessed. Version-qualify the mock numbers if a reader might assume live-provider results.

- Built **agent-gate**, an open-source policy gateway for LLM agents (Python 3.12, FastAPI, SQLite, MCP stdio proxy) with price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate; **118 tests** green, `ruff` clean, CI runs lint + tests + eval on every push.

- Designed a **20-task** eval harness covering tool choice, distractors, refusals, injection in tool output, and budget exhaustion with deterministic mock providers and four grader types; the suite passes **20/20**, and seeded regressions (wrong tool, obeyed injection, forbidden tool) drop it to **17/20 with 1 blocked call** and a non-zero exit. Routed vs single-model cost/pass baselines: **not measured** (no live-provider run yet).

- Encoded a silent runtime-migration failure mode — the orchestrator reports a capability as `ready` while the runtime has stripped tools and secrets — as `runtime_missing_capability` denials with machine-readable reasons; the demo shrinks the tool surface from **3 tools to 0** across two runtimes and records **12 audit events** with two denial reasons.
