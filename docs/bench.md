# Live provider bench: routed vs pinned baseline

The v0.1 results came from a deterministic mock provider, so the README could
not answer the one question that matters for the "cheaper models" claim: does
the routed policy still pass the suite, and what does it cost with a real
endpoint? `agent-gate bench` measures exactly that.

It runs the same suite twice, with the same graders:

- **routed** — resolve the price window once at bench start, use that model,
  fall back through the configured chain when a call fails;
- **baseline** — pin one model for every task.

The table reports pass/total, total cost, cost per successful task, p95
latency and blocked tool calls for both runs.

## Requirements

- Python 3.12+ and the package installed (`pip install -e .`);
- an OpenAI-compatible endpoint and an API key, provided through the
  environment only:

  ```bash
  export AGENT_GATE_BASE_URL=https://api.openai.com/v1   # include the version
  export AGENT_GATE_API_KEY=...                          # never committed
  export AGENT_GATE_MODEL=...                            # optional default
  ```

  The client posts to `<AGENT_GATE_BASE_URL>/chat/completions`, uses a 30 s
  timeout and retries once on HTTP 429/5xx. The key is never logged, including
  in error messages.

- model prices for both models in `prices.toml`; unknown models are recorded
  with cost `0.0`.

If the key or base URL is missing the command exits `2` before any network
call.

## Reproducible smoke run (no key, no cost)

The repo ships a deterministic fake endpoint and a three-task suite so the
orchestration can be verified offline:

```bash
python examples/fake_openai_server.py --port 18765 &
AGENT_GATE_BASE_URL=http://127.0.0.1:18765/v1 \
AGENT_GATE_API_KEY=fake-key \
agent-gate bench \
  --suite examples/bench-smoke.yaml \
  --model economy-model \
  --baseline standard-model \
  --json-out bench-report.json
kill %1
```

Output captured from that run (2026-12-14, prices from this repo's
`prices.toml`, fake usage 100 input + 50 output tokens per task):

```text
suite: examples/bench-smoke.yaml
route: economy-model (default:outside-window)  baseline: standard-model
run       pass/total   cost_usd  cost/success   p95_ms  blocked
---------------------------------------------------------------
routed           3/3   0.000135      0.000045        5        0
baseline         3/3   0.000900      0.000300        2        0
models: routed={'economy-model': 3} baseline={'standard-model': 3}
```

Every number above is mechanical: 3 tasks × (100×0.15 + 50×0.60)/1M =
`0.000135` for the routed model, against 3 × (100×1.00 + 50×4.00)/1M =
`0.000900` for the pinned one. The fake server makes no claim about model
quality; it proves the wiring and the arithmetic.

The captured table is one run. `pass` and `cost` reproduce exactly, but `p95`
is wall-clock timing: the same command on the same host returned 3 ms for the
baseline on a later run. Re-run and compare pass/cost; treat p95 on the fake
endpoint as indicative only.

## Real run

```bash
agent-gate bench \
  --suite evals/basic.yaml \
  --model economy-model \
  --baseline premium-model \
  --json-out bench-report.json
```

- `--model` is the routed run's model **outside** a matching price window; it
  overrides `router.default_model` for this bench only. Inside a window the
  configured window model wins.
- `--baseline` is the pinned model for run (b).
- `--now 2026-12-14T09:30:00+07:00` freezes the window lookup (useful to
  compare peak vs off-peak without waiting).
- `--agent` labels the run in the report (default `bench`).

The route is resolved once, before the first task, so a long run cannot switch
models halfway when a window boundary passes. If the routed model fails, the
next model in the fallback chain is tried; `models_used` shows what actually
answered.

`bench-report.json` is written next to the working directory and is
gitignored. It holds the route decision, both summaries (pass, total, pass
rate, cost, cost per success, p95, blocked calls, models used) and the
per-task detail from the eval runner.

Exit codes: `0` means the bench completed (whatever the pass rate), `2` means
missing key/base URL/config/suite or an invalid suite.

## Limits (read before quoting numbers)

- The suite's exact-match and refusal tasks were written for a scripted mock
  provider. A live model can fail them for wording reasons; that is a real
  signal for the gateway, but it is not a model-quality benchmark.
- Tools are advertised to the provider with names only (the suite has no JSON
  schemas), so some live models will not call them. Treat tool-choice
  comparisons as indicative.
- Cost comes from provider-reported usage × `prices.toml`. It is only as
  accurate as those prices; failed fallback attempts before a success are not
  in the report even though the provider may bill them.
- p95 over a 23-task suite is noisy and is not a latency SLO.
- Calls are sequential, with one retry on 429/5xx; there is no streaming and
  no concurrency.
- The bench does not touch the budget guard or the cost ledger; it is a
  read-only measurement that writes only the JSON report.
- CI covers the fake-server orchestration; a real-provider run is a manual
  step because it needs a key and spends money.
