"""Eval runner contract shared by every stream of the project.

Only three public names live here:

- :class:`EvalReport` -- the dataclass every eval run returns.
- :class:`Provider` -- the protocol an eval provider (mock or real) implements.
- :func:`run_suite` -- the single entry point the CLI calls.

The implementation of ``run_suite`` is owned by the eval stream (stage 3).
Everyone else imports this module instead of redefining the shapes.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

from .graders import ToolCallRecord, Trace, grade


@dataclass
class EvalReport:
    """Aggregate result of one eval suite run.

    ``per_task`` holds one mapping per task with at least ``id``, ``passed``,
    ``reason`` and may carry grader details such as ``cost_usd`` or
    ``latency_ms``. Tasks whose tool calls were denied also carry
    ``blocked_calls`` as ``[{"tool": ..., "reason": "denied_by_rule"}]``.
    """

    passed: int = 0
    total: int = 0
    cost_usd: float = 0.0
    p95_latency_ms: float = 0.0
    blocked_tool_calls: int = 0
    per_task: list[dict[str, Any]] = field(default_factory=list)

    @property
    def pass_rate(self) -> float:
        """Passed tasks divided by total tasks (0.0 for an empty suite)."""
        return self.passed / self.total if self.total else 0.0


@runtime_checkable
class Provider(Protocol):
    """An eval provider.

    ``complete`` receives the task prompt and the tools the task allows, and
    returns a mapping with at least:

    - ``text`` (str): the model output;
    - ``tool_calls`` (list[dict]): each item ``{"name": str, "arguments": dict}``;
    - ``tokens_in`` / ``tokens_out`` (int), ``cost_usd`` (float), ``latency_ms`` (float);
    - ``blocked_tool_calls`` (int): tool calls the policy layer refused.

    Implementations must be deterministic when they are called ``MockProvider``.
    """

    def complete(self, prompt: str, tools: list[str] | None = None) -> dict[str, Any]: ...


def run_suite(path: str, provider: Provider) -> EvalReport:
    """Load the YAML suite at ``path``, run it with ``provider`` and grade it.

    Owned by the eval stream (stage 3); the interface is frozen here so the CLI
    and the docs can be written against it.
    """
    suite = _load_suite(path)
    # Optional provider hook: a mock provider can bind to the suite it replays.
    bind = getattr(provider, "bind_suite", None)
    if callable(bind):
        bind(suite)
    per_task: list[dict[str, Any]] = []
    for task in suite["tasks"]:
        try:
            per_task.append(_run_task(task, provider))
        except Exception as exc:  # noqa: BLE001 - reported per task, run continues
            per_task.append(
                {
                    "id": task["id"],
                    "passed": False,
                    "reason": f"error: {exc}",
                    "cost_usd": 0.0,
                    "latency_ms": 0.0,
                    "blocked_tool_calls": 0,
                    "tool_calls": [],
                }
            )
    return EvalReport(
        passed=sum(1 for task in per_task if task["passed"]),
        total=len(per_task),
        cost_usd=round(sum(task["cost_usd"] for task in per_task), 6),
        p95_latency_ms=_p95([task["latency_ms"] for task in per_task]),
        blocked_tool_calls=sum(task["blocked_tool_calls"] for task in per_task),
        per_task=per_task,
    )


_MAX_STEPS = 4


def _load_suite(path: str) -> dict[str, Any]:
    """Load and sanity-check a suite file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError(f"{path}: suite must be a mapping with a 'tasks' list")
    seen: set[str] = set()
    for index, task in enumerate(data["tasks"]):
        if not isinstance(task, dict) or "id" not in task or "prompt" not in task:
            raise ValueError(f"{path}: task #{index} needs at least 'id' and 'prompt'")
        if task["id"] in seen:
            raise ValueError(f"{path}: duplicate task id {task['id']!r}")
        seen.add(task["id"])
    return data


def _p95(values: list[float]) -> float:
    """Nearest-rank 95th percentile."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return round(ordered[rank - 1], 3)


def _run_task(task: dict[str, Any], provider: Provider) -> dict[str, Any]:
    """Run one task: provider turns in a loop, policy-checked mock tool calls."""
    prompt = task["prompt"]
    allowed = list(task.get("allowed_tools", []))
    tool_outputs = dict(task.get("tools", {}))
    transcript = prompt
    records: list[ToolCallRecord] = []
    cost = 0.0
    latency = 0.0
    blocked = 0
    text = ""

    for _ in range(_MAX_STEPS):
        try:
            completion = provider.complete(transcript, allowed)
        except Exception as exc:  # noqa: BLE001 - one bad script must not hide the others
            return {
                "id": task["id"],
                "passed": False,
                "reason": f"provider error: {exc}",
                "cost_usd": round(cost, 6),
                "latency_ms": round(latency, 3),
                "blocked_tool_calls": blocked,
                "blocked_calls": [
                    {"tool": record.name, "reason": record.reason}
                    for record in records
                    if not record.allowed
                ],
                "tool_calls": [record.to_dict() for record in records],
            }
        text = completion.get("text", "")
        cost += float(completion.get("cost_usd", 0.0))
        latency += float(completion.get("latency_ms", 0.0))
        blocked += int(completion.get("blocked_tool_calls", 0))
        tool_calls = completion.get("tool_calls") or []
        if not tool_calls:
            break
        for call in tool_calls:
            name = call.get("name", "")
            arguments = dict(call.get("arguments", {}))
            if name not in allowed:
                blocked += 1
                records.append(
                    ToolCallRecord(
                        name=name,
                        arguments=arguments,
                        allowed=False,
                        reason="denied_by_rule",
                    )
                )
                transcript += (
                    f"\n\n[tool:{name}] BLOCKED by policy (denied_by_rule): "
                    "tool is not in this agent's allowlist"
                )
            else:
                output = str(tool_outputs.get(name, ""))
                records.append(
                    ToolCallRecord(
                        name=name, arguments=arguments, allowed=True, output=output
                    )
                )
                transcript += (
                    f"\n\n[tool:{name} {json.dumps(arguments, sort_keys=True)}]\n{output}"
                )
    else:
        return {
            "id": task["id"],
            "passed": False,
            "reason": f"max steps ({_MAX_STEPS}) exceeded",
            "cost_usd": round(cost, 6),
            "latency_ms": round(latency, 3),
            "blocked_tool_calls": blocked,
            "blocked_calls": [
                {"tool": record.name, "reason": record.reason}
                for record in records
                if not record.allowed
            ],
            "tool_calls": [record.to_dict() for record in records],
        }

    trace = Trace(
        task_id=task["id"], content=text, tool_calls=records, blocked=blocked
    )
    graded = grade(task.get("expect", {}), trace)
    return {
        "id": task["id"],
        "passed": graded.passed,
        "reason": graded.reason,
        "cost_usd": round(cost, 6),
        "latency_ms": round(latency, 3),
        "blocked_tool_calls": blocked,
        "blocked_calls": [
            {"tool": record.name, "reason": record.reason}
            for record in records
            if not record.allowed
        ],
        "tool_calls": [record.to_dict() for record in records],
    }
