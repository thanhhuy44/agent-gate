"""Live-provider bench: routed model window vs one pinned baseline model.

Both runs go through the same eval suite and the same deterministic graders;
the only difference is model selection. The routed run resolves its price
window once at bench start, so a long bench cannot silently switch models at a
window boundary. The report includes per-task detail and the models actually
used.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from agent_gate.eval.runner import EvalReport, run_suite
from agent_gate.providers import (
    OpenAICompatibleProvider,
    ProviderError,
    ProviderResult,
)
from agent_gate.router import RouteDecision, Router


def to_eval_dict(result: ProviderResult) -> dict[str, Any]:
    """Convert a client result into the eval runner's provider contract."""
    return {
        "text": result.text,
        "tool_calls": result.tool_calls,
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
        "cost_usd": result.cost_usd,
        "latency_ms": result.latency_ms,
        "blocked_tool_calls": 0,
        "model": result.model,
    }


class RoutedProvider:
    """Provider that uses the route decision captured at bench start.

    Falls back through the configured chain when a model fails; the model that
    actually answered is recorded for the report.
    """

    def __init__(self, provider: OpenAICompatibleProvider, decision: RouteDecision) -> None:
        self.provider = provider
        self.decision = decision
        self.models: list[str] = []

    def complete(self, prompt: str, tools: list[str] | None = None) -> dict[str, Any]:
        errors: list[str] = []
        for model in (self.decision.model, *self.decision.fallbacks):
            try:
                result = self.provider.complete(prompt, tools=tools, model=model)
            except ProviderError as exc:
                errors.append(f"{model}: {exc}")
                continue
            self.models.append(model)
            return to_eval_dict(result)
        raise ProviderError("all routed models failed: " + " | ".join(errors))


class PinnedProvider:
    """Provider that always asks for one model (the baseline)."""

    def __init__(self, provider: OpenAICompatibleProvider, model: str) -> None:
        self.provider = provider
        self.model = model
        self.models: list[str] = []

    def complete(self, prompt: str, tools: list[str] | None = None) -> dict[str, Any]:
        result = self.provider.complete(prompt, tools=tools, model=self.model)
        self.models.append(self.model)
        return to_eval_dict(result)


def run_bench(
    suite_path: str,
    routed: RoutedProvider,
    baseline: PinnedProvider,
    *,
    agent: str,
    baseline_model: str,
) -> dict[str, Any]:
    """Run the suite twice and return the JSON-ready report."""
    routed_report = run_suite(suite_path, routed)
    baseline_report = run_suite(suite_path, baseline)
    decision = routed.decision
    return {
        "suite": str(suite_path),
        "agent": agent,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "route": {
            "model": decision.model,
            "reason": decision.reason,
            "window": decision.window,
            "fallbacks": list(decision.fallbacks),
        },
        "baseline_model": baseline_model,
        "routed": _summarise(routed_report, routed.models),
        "baseline": _summarise(baseline_report, baseline.models),
    }


def _summarise(report: EvalReport, models: list[str]) -> dict[str, Any]:
    return {
        "passed": report.passed,
        "total": report.total,
        "pass_rate": report.pass_rate,
        "cost_usd": round(report.cost_usd, 6),
        "cost_per_success": (round(report.cost_usd / report.passed, 6) if report.passed else None),
        "p95_latency_ms": report.p95_latency_ms,
        "blocked_tool_calls": report.blocked_tool_calls,
        "models_used": dict(Counter(models)),
        "per_task": report.per_task,
    }


def resolve_route(router: Router, agent: str, now: datetime | None = None) -> RouteDecision:
    """Resolve the route once, so both runs see the same price window."""
    return router.resolve(agent, now)
