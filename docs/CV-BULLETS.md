# CV bullets (draft)

Numbers are from the v0.2 development run. Anything not measured stays labelled, not guessed. Version-qualify the mock numbers if a reader might assume live-provider results.

- Built **agent-gate**, an open-source policy gateway for LLM agents (Python 3.12, FastAPI, SQLite, MCP stdio proxy) with price-window model routing, per-agent tool allowlists, a cost ledger, and an eval regression gate; **151 tests** green, `ruff` clean, CI runs lint + tests + eval on every push to main.

- Designed a **23-task** eval harness covering tool choice, distractors, refusals, injection in tool output, budget exhaustion, and counted policy denials, with deterministic mock providers and four grader types; the suite passes **23/23**, and seeded regressions (wrong tool, obeyed injection, forbidden tool) drop it to **20/23 with 4 blocked calls** and a non-zero exit. Routed vs single-model cost/pass baselines: **not measured** (bench harness ready, no live-provider run yet).

- Encoded a silent runtime-migration failure mode — the orchestrator reports a capability as `ready` while the runtime has stripped tools and secrets — as `runtime_missing_capability` denials with machine-readable reasons; the demo shrinks the tool surface from **3 tools to 0** across two runtimes and records **12 audit events** with two denial reasons.
