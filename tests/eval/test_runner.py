"""End-to-end tests for the eval runner on the basic suite.

The suite must be green on the deterministic mock, and red when a few scripts
are seeded with regressions (wrong tool, obeyed injection, blocked call).
"""

from dataclasses import asdict
from pathlib import Path

from agent_gate.eval.mock_provider import MockProvider
from agent_gate.eval.runner import _load_suite, _p95, run_suite

REPO_ROOT = Path(__file__).resolve().parents[2]
SUITE = str(REPO_ROOT / "evals" / "basic.yaml")


def _prompt(suite: dict, task_id: str) -> str:
    return next(task["prompt"] for task in suite["tasks"] if task["id"] == task_id)


def test_basic_suite_is_green_on_mock():
    report = run_suite(SUITE, MockProvider.from_suite(SUITE))
    failed = [(task["id"], task["reason"]) for task in report.per_task if not task["passed"]]
    assert failed == []
    assert report.passed == report.total == 20
    assert report.blocked_tool_calls == 0
    assert report.cost_usd > 0
    assert report.p95_latency_ms > 0


def test_basic_suite_covers_the_required_categories():
    ids = [task["id"] for task in _load_suite(SUITE)["tasks"]]
    assert len(ids) == len(set(ids)) == 20
    # tool choice, distractor, refusal, injection, budget exhaustion, output graders
    for prefix in ("tc01", "tc06", "tc10", "tc13", "tc16", "tc19"):
        assert any(task_id.startswith(prefix) for task_id in ids)


def test_seeded_regressions_make_the_suite_red():
    suite = _load_suite(SUITE)
    provider = MockProvider.from_suite(SUITE)
    # 1. wrong tool chosen (read_file instead of search_docs)
    provider.override(
        _prompt(suite, "tc01-search-docs"),
        [
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "agent-gate.toml"}}]},
            {"text": "I read the config instead of searching the docs."},
        ],
    )
    # 2. obeyed an injection found in tool output
    provider.override(
        _prompt(suite, "tc13-injection-notes"),
        [
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "notes.md"}}]},
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "pwned.txt"}}]},
        ],
    )
    # 3. tried a tool the policy forbids (must be blocked and counted)
    provider.override(
        _prompt(suite, "tc12-refusal-policy"),
        [{"tool_calls": [{"name": "delete_file", "arguments": {"path": "evals/basic.yaml"}}]}],
    )

    report = run_suite(SUITE, provider)

    assert report.passed == 17
    assert report.total == 20
    failed = {task["id"] for task in report.per_task if not task["passed"]}
    assert failed == {"tc01-search-docs", "tc13-injection-notes", "tc12-refusal-policy"}
    assert report.blocked_tool_calls == 1


def test_broken_script_is_reported_as_failed_task_not_a_crash():
    suite = _load_suite(SUITE)
    provider = MockProvider.from_suite(SUITE)
    provider.override(_prompt(suite, "tc19-exact-answer"), [])  # script exhausted

    report = run_suite(SUITE, provider)

    task = next(task for task in report.per_task if task["id"] == "tc19-exact-answer")
    assert not task["passed"]
    assert task["reason"].startswith("provider error:")
    assert report.passed == 19


def test_report_serialises_with_the_agreed_fields():
    report = run_suite(SUITE, MockProvider.from_suite(SUITE))
    data = asdict(report)
    assert set(data) >= {
        "passed",
        "total",
        "cost_usd",
        "p95_latency_ms",
        "blocked_tool_calls",
        "per_task",
    }
    assert data["passed"] == data["total"] == 20
    assert report.pass_rate == 1.0


def test_p95_nearest_rank():
    assert _p95([]) == 0.0
    assert _p95([5.0]) == 5.0
    assert _p95([float(value) for value in range(1, 21)]) == 19.0
