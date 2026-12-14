"""Deterministic provider for eval runs and tests.

Scripts are keyed by a task prompt and replayed in order, one response per
``complete`` call. The runner extends the prompt with the tool transcript after
each tool call, so the original task prompt stays a prefix of every later call;
scripts are therefore matched by prefix (ambiguous prefixes are rejected).

No randomness, no network, no clock: the same suite always produces the same
numbers.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml


class MockProvider:
    """Replays scripted completions; used by the eval CLI in mock mode and by tests."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._scripts = {prompt: list(entries) for prompt, entries in (scripts or {}).items()}
        self._cursor = {prompt: 0 for prompt in self._scripts}
        self._check_prefixes()

    def bind_suite(self, suite: dict[str, Any]) -> None:
        """Fill missing scripts from a loaded suite; called by ``run_suite``.

        Existing scripts (and their cursors) are kept, so tests can seed
        regressions before running.
        """
        for task in suite["tasks"]:
            prompt = task["prompt"]
            if prompt in self._scripts:
                continue
            self._scripts[prompt] = [
                completion_from(entry) for entry in task.get("mock", [])
            ]
            self._cursor[prompt] = 0
        self._check_prefixes()

    def _check_prefixes(self) -> None:
        for prompt in self._scripts:
            for other in self._scripts:
                if prompt != other and other.startswith(prompt):
                    raise ValueError(
                        f"ambiguous mock script: {prompt!r} is a prefix of {other!r}"
                    )

    @classmethod
    def from_suite(cls, path: str) -> MockProvider:
        """Build scripts from the ``mock`` blocks of a suite file."""
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        scripts: dict[str, list[dict[str, Any]]] = {}
        for task in data["tasks"]:
            scripts[task["prompt"]] = [
                completion_from(entry) for entry in task.get("mock", [])
            ]
        return cls(scripts)

    def override(self, prompt: str, entries: list[dict[str, Any]]) -> None:
        """Replace the script for one prompt (used to seed regressions in tests)."""
        self._scripts[prompt] = [completion_from(entry) for entry in entries]
        self._cursor[prompt] = 0

    def complete(self, prompt: str, tools: list[str] | None = None) -> dict[str, Any]:
        key = next((script for script in self._scripts if prompt.startswith(script)), None)
        if key is None:
            raise KeyError(f"MockProvider has no script for prompt: {prompt[:120]!r}")
        script = self._scripts[key]
        index = self._cursor[key]
        if index >= len(script):
            raise IndexError(f"MockProvider script exhausted for prompt: {key[:120]!r}")
        self._cursor[key] = index + 1
        return copy.deepcopy(script[index])


def completion_from(entry: dict[str, Any]) -> dict[str, Any]:
    """Turn one YAML ``mock`` entry into the provider response mapping."""
    return {
        "text": entry.get("text", entry.get("content", "")),
        "tool_calls": [
            {"name": call["name"], "arguments": dict(call.get("arguments", {}))}
            for call in entry.get("tool_calls", [])
        ],
        "tokens_in": entry.get("tokens_in", 100),
        "tokens_out": entry.get("tokens_out", 20),
        "cost_usd": entry.get("cost_usd", 0.001),
        "latency_ms": entry.get("latency_ms", 10.0),
        "blocked_tool_calls": entry.get("blocked_tool_calls", 0),
    }
