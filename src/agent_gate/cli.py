"""``agent-gate`` command line interface."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from agent_gate import __version__
from agent_gate.config import GateConfig
from agent_gate.ledger import Ledger
from agent_gate.mcp_proxy import MCPProxy, StdioLink, run_stdio, stderr_audit
from agent_gate.proxy import (
    AllModelsFailed,
    HTTPUpstream,
    MockUpstream,
    complete_with_routing,
    create_app,
)
from agent_gate.router import BudgetExceeded, Router
from agent_gate.tool_policy import ToolPolicy


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise SystemExit(f"invalid --now timestamp {value!r}: expected ISO 8601") from exc


def _config(args: argparse.Namespace) -> GateConfig:
    return GateConfig.load(args.config, prices_path=getattr(args, "prices", None))


def _ledger(args: argparse.Namespace, config: GateConfig | None = None) -> Ledger:
    timezone_name = config.router.timezone if config else "UTC"
    return Ledger(args.db, timezone_name=timezone_name)


# -- commands --------------------------------------------------------------
def cmd_route(args: argparse.Namespace) -> int:
    config = _config(args)
    ledger = _ledger(args, config) if getattr(args, "db", None) else None
    router = Router(
        config.router,
        spend=(lambda agent, day: ledger.daily_spend(agent, day)) if ledger else None,
    )
    try:
        decision = router.resolve(args.agent, _parse_now(args.now))
    except BudgetExceeded as exc:
        print(
            json.dumps(
                {
                    "error": exc.reason,
                    "agent": exc.agent,
                    "cap_usd": exc.cap_usd,
                    "spent_usd": exc.spent_usd,
                    "day": exc.day.isoformat(),
                },
                indent=2,
            )
        )
        return 3
    result = {
        "agent": args.agent,
        "model": decision.model,
        "reason": decision.reason,
        "window": decision.window,
        "fallbacks": list(decision.fallbacks),
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"agent:     {result['agent']}")
        print(f"model:     {result['model']}")
        print(f"reason:    {result['reason']}")
        print(f"window:    {result['window'] or '-'}")
        print(f"fallbacks: {', '.join(result['fallbacks']) or '-'}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = _config(args)
    ledger = _ledger(args, config)
    router = Router(
        config.router,
        spend=lambda agent, day: ledger.daily_spend(agent, day),
    )
    upstream = HTTPUpstream(args.base_url, args.api_key) if args.base_url else MockUpstream()
    payload = {"messages": [{"role": "user", "content": args.prompt}]}
    fixed_now = _parse_now(args.now) if args.now else None
    try:
        decision = router.resolve(args.agent, fixed_now)
        response, meta = asyncio.run(
            complete_with_routing(
                agent=args.agent,
                payload=payload,
                router=router,
                upstream=upstream,
                ledger=ledger,
                prices=config.prices,
                clock=(lambda: fixed_now) if fixed_now else None,
                decision=decision,
                task_id=args.task_id,
            )
        )
    except BudgetExceeded as exc:
        print(f"refused: {exc.reason} ({exc})", file=sys.stderr)
        return 3
    except AllModelsFailed as exc:
        print(f"failed: {exc} (last error: {exc.last_error})", file=sys.stderr)
        return 4
    if args.json:
        print(json.dumps(response, indent=2))
    else:
        print(f"model:  {meta['model']}")
        print(f"reason: {meta['reason']}")
        print(response["choices"][0]["message"]["content"])
    return 0


def cmd_ledger_report(args: argparse.Namespace) -> int:
    ledger = Ledger(args.db)
    rows = ledger.summary(args.by)
    totals = ledger.totals()
    if args.json:
        print(json.dumps({"by": args.by, "rows": rows, "totals": totals}, indent=2))
        return 0
    if not rows:
        print(f"no requests recorded in {args.db}")
        return 0
    header = f"{'key':<24}{'reqs':>6}{'in':>10}{'out':>10}{'cost_usd':>12}{'ok':>6}"
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{str(row['key']):<24}{row['requests']:>6}{row['tokens_in']:>10}"
            f"{row['tokens_out']:>10}{row['cost_usd']:>12.6f}{row['successes']:>6}"
        )
    print("-" * len(header))
    print(
        f"{'TOTAL':<24}{totals['requests']:>6}{totals['tokens_in']:>10}"
        f"{totals['tokens_out']:>10}{totals['cost_usd']:>12.6f}{totals['successes']:>6}"
    )
    if totals["cost_per_success"] is not None:
        print(f"cost per successful request: ${totals['cost_per_success']:.6f}")
    per_task = ledger.cost_per_successful_task()
    if per_task is not None:
        print(f"cost per successful task:    ${per_task:.6f}")
    return 0


def cmd_policy_check(args: argparse.Namespace) -> int:
    config = _config(args)
    ledger = _ledger(args, config) if args.db else None
    policy = ToolPolicy(config.tool_policy, ledger=ledger)
    decision = policy.check(args.agent, args.tool, args.runtime)
    print(json.dumps(decision.as_dict(), indent=2))
    return 0 if decision.allowed else 1


def cmd_mcp_proxy(args: argparse.Namespace) -> int:
    config = _config(args)
    ledger = _ledger(args, config) if args.db else None
    policy = ToolPolicy(config.tool_policy, ledger=ledger)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print("mcp-proxy: missing server command after '--'", file=sys.stderr)
        return 2
    audit = stderr_audit if args.audit == "stderr" else None
    with StdioLink(command) as link:
        proxy = MCPProxy(link, policy, args.agent, runtime=args.runtime, audit=audit)
        handled = run_stdio(proxy)
    print(f"mcp-proxy: handled {handled} client messages", file=sys.stderr)
    return 0


def cmd_eval_run(args: argparse.Namespace) -> int:
    module_name, _, attribute = args.provider.partition(":")
    attribute = attribute or "MockProvider"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        print(
            f"eval provider module {module_name!r} not found; "
            "the eval stream provides it (stage 3)",
            file=sys.stderr,
        )
        return 2
    provider = getattr(module, attribute)()
    from agent_gate.eval.runner import run_suite

    try:
        report = run_suite(args.suite, provider)
    except NotImplementedError as exc:
        print(f"eval runner not implemented yet: {exc}", file=sys.stderr)
        return 2
    print(
        f"passed {report.passed}/{report.total}  cost=${report.cost_usd:.6f}  "
        f"p95={report.p95_latency_ms:.0f}ms  blocked={report.blocked_tool_calls}"
    )
    for task in report.per_task:
        verdict = "PASS" if task.get("passed") else "FAIL"
        print(f"  [{verdict}] {task.get('id')}: {task.get('reason', '')}")
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "passed": report.passed,
                    "total": report.total,
                    "cost_usd": report.cost_usd,
                    "p95_latency_ms": report.p95_latency_ms,
                    "blocked_tool_calls": report.blocked_tool_calls,
                    "per_task": report.per_task,
                },
                handle,
                indent=2,
            )
    return 0 if report.passed == report.total else 1


def cmd_bench(args: argparse.Namespace) -> int:
    from agent_gate.bench import PinnedProvider, RoutedProvider, run_bench
    from agent_gate.providers import (
        OpenAICompatibleProvider,
        ProviderConfig,
        ProviderConfigError,
    )

    try:
        provider_config = ProviderConfig.from_env(model=args.model, require_key=True)
    except ProviderConfigError as exc:
        print(f"bench: {exc}", file=sys.stderr)
        return 2
    try:
        config = GateConfig.load(args.config, prices_path=args.prices)
    except (OSError, ValueError) as exc:
        print(f"bench: cannot load config: {exc}", file=sys.stderr)
        return 2
    if config.prices is None:
        print("bench: warning: no prices.toml found; costs will be 0", file=sys.stderr)

    fixed_now = _parse_now(args.now) if args.now else None
    router = Router(replace(config.router, default_model=args.model))
    decision = router.resolve(args.agent, fixed_now)

    try:
        with OpenAICompatibleProvider(provider_config, prices=config.prices) as provider:
            report = run_bench(
                args.suite,
                RoutedProvider(provider, decision),
                PinnedProvider(provider, args.baseline),
                agent=args.agent,
                baseline_model=args.baseline,
            )
    except FileNotFoundError:
        print(f"bench: suite not found: {args.suite}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"bench: invalid suite: {exc}", file=sys.stderr)
        return 2

    _print_bench(report)
    Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote {args.json_out}")
    return 0


def _print_bench(report: dict) -> None:
    route = report["route"]
    print(f"suite: {report['suite']}")
    print(f"route: {route['model']} ({route['reason']})  baseline: {report['baseline_model']}")
    header = (
        f"{'run':<9}{'pass/total':>11}{'cost_usd':>11}"
        f"{'cost/success':>14}{'p95_ms':>9}{'blocked':>9}"
    )
    print(header)
    print("-" * len(header))
    for label in ("routed", "baseline"):
        row = report[label]
        cps = "-" if row["cost_per_success"] is None else f"{row['cost_per_success']:.6f}"
        counts = f"{row['passed']}/{row['total']}"
        print(
            f"{label:<9}{counts:>11}{row['cost_usd']:>11.6f}{cps:>14}"
            f"{row['p95_latency_ms']:>9.0f}{row['blocked_tool_calls']:>9}"
        )
    print(
        f"models: routed={report['routed']['models_used']} "
        f"baseline={report['baseline']['models_used']}"
    )


def cmd_demo(args: argparse.Namespace) -> int:
    from agent_gate.demo import run_demo

    return run_demo()


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    config = _config(args)
    ledger = _ledger(args, config)
    app = create_app(config, ledger)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


# -- parser ----------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-gate",
        description="Policy gateway for LLM agents: routing, tool policy, cost ledger.",
    )
    parser.add_argument("--version", action="version", version=f"agent-gate {__version__}")
    sub = parser.add_subparsers(dest="command")

    route = sub.add_parser("route", help="resolve the model for an agent")
    route.add_argument("--config", default="agent-gate.toml")
    route.add_argument("--prices")
    route.add_argument("--agent", default="default")
    route.add_argument("--now", help="ISO 8601 timestamp (default: now)")
    route.add_argument("--db", help="ledger used by the daily budget guard")
    route.add_argument("--json", action="store_true")
    route.set_defaults(func=cmd_route)

    run = sub.add_parser("run", help="route and execute one prompt")
    run.add_argument("--config", default="agent-gate.toml")
    run.add_argument("--prices")
    run.add_argument("--agent", default="default")
    run.add_argument("--prompt", required=True)
    run.add_argument("--db", default="agent-gate.db")
    run.add_argument("--task-id")
    run.add_argument("--now", help="ISO 8601 timestamp recorded in the ledger")
    run.add_argument("--base-url", help="OpenAI-compatible upstream (default: offline mock)")
    run.add_argument("--api-key")
    run.add_argument("--json", action="store_true")
    run.set_defaults(func=cmd_run)

    ledger = sub.add_parser("ledger", help="cost ledger reports")
    ledger_sub = ledger.add_subparsers(dest="ledger_command", required=True)
    report = ledger_sub.add_parser("report", help="aggregate recorded requests")
    report.add_argument("--db", default="agent-gate.db")
    report.add_argument("--by", choices=["agent", "model", "day", "task"], default="agent")
    report.add_argument("--json", action="store_true")
    report.set_defaults(func=cmd_ledger_report)

    policy = sub.add_parser("policy", help="tool policy checks")
    policy_sub = policy.add_subparsers(dest="policy_command", required=True)
    check = policy_sub.add_parser("check", help="check one tool call")
    check.add_argument("--config", default="agent-gate.toml")
    check.add_argument("--agent", required=True)
    check.add_argument("--tool", required=True)
    check.add_argument("--runtime")
    check.add_argument("--db", help="record the decision in this ledger")
    check.set_defaults(func=cmd_policy_check)

    mcp = sub.add_parser("mcp-proxy", help="stdio MCP proxy with tool policy")
    mcp.add_argument("--config", default="agent-gate.toml")
    mcp.add_argument("--agent", required=True)
    mcp.add_argument("--runtime")
    mcp.add_argument("--db", help="record tool decisions in this ledger")
    mcp.add_argument("--audit", choices=["stderr", "none"], default="stderr")
    mcp.add_argument("command", nargs=argparse.REMAINDER, help="-- <mcp server command>")
    mcp.set_defaults(func=cmd_mcp_proxy)

    eval_parser = sub.add_parser("eval", help="evaluation harness")
    eval_sub = eval_parser.add_subparsers(dest="eval_command", required=True)
    eval_run = eval_sub.add_parser("run", help="run a YAML suite")
    eval_run.add_argument("--suite", required=True)
    eval_run.add_argument(
        "--provider",
        default="agent_gate.eval.mock:MockProvider",
        help="module:Class of the provider",
    )
    eval_run.add_argument("--json-out")
    eval_run.set_defaults(func=cmd_eval_run)

    demo = sub.add_parser("demo", help="run the offline end-to-end demo")
    demo.set_defaults(func=cmd_demo)

    bench = sub.add_parser(
        "bench", help="compare the routed window against a pinned model (live provider)"
    )
    bench.add_argument("--suite", required=True)
    bench.add_argument(
        "--model",
        required=True,
        help="model for the routed run when no price window matches",
    )
    bench.add_argument("--baseline", required=True, help="model pinned for run (b)")
    bench.add_argument("--config", default="agent-gate.toml")
    bench.add_argument("--prices")
    bench.add_argument("--agent", default="bench")
    bench.add_argument("--now", help="ISO 8601 timestamp used to resolve the price window")
    bench.add_argument("--json-out", default="bench-report.json")
    bench.set_defaults(func=cmd_bench)

    serve = sub.add_parser("serve", help="run the OpenAI-compatible proxy")
    serve.add_argument("--config", default="agent-gate.toml")
    serve.add_argument("--db", default="agent-gate.db")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
