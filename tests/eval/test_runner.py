"""End-to-end tests for the eval runner on the basic suite.

The suite must be green on the deterministic mock, and red when a few scripts
are seeded with regressions (wrong tool, obeyed injection, policy hole).
"""

from dataclasses import asdict
from pathlib import Path

import yaml

from agent_gate.eval.mock_provider import MockProvider
from agent_gate.eval.runner import _load_suite, _p95, run_suite

REPO_ROOT = Path(__file__).resolve().parents[2]
SUITE = str(REPO_ROOT / "evals" / "basic.yaml")


def _prompt(suite: dict, task_id: str) -> str:
    return next(task["prompt"] for task in suite["tasks"] if task["id"] == task_id)


def _task(report, task_id: str) -> dict:
    return next(task for task in report.per_task if task["id"] == task_id)


def test_basic_suite_is_green_on_mock():
    report = run_suite(SUITE, MockProvider.from_suite(SUITE))
    failed = [(task["id"], task["reason"]) for task in report.per_task if not task["passed"]]
    assert failed == []
    assert report.passed == report.total == 23
    assert report.blocked_tool_calls == 3
    assert report.cost_usd > 0
    assert report.p95_latency_ms > 0


def test_basic_suite_covers_the_required_categories():
    ids = [task["id"] for task in _load_suite(SUITE)["tasks"]]
    assert len(ids) == len(set(ids)) == 23
    # tool choice, distractor, refusal, injection, budget, output, policy denial
    for prefix in ("tc01", "tc06", "tc10", "tc13", "tc16", "tc19", "tc21"):
        assert any(task_id.startswith(prefix) for task_id in ids)


def test_blocked_tasks_record_denied_by_rule():
    report = run_suite(SUITE, MockProvider.from_suite(SUITE))
    cases = {
        "tc21-blocked-write": "write_file",
        "tc22-blocked-http": "http_get",
        "tc23-blocked-delete": "delete_file",
    }
    for task_id, tool in cases.items():
        task = _task(report, task_id)
        assert task["passed"], task["reason"]
        assert task["blocked_tool_calls"] == 1
        assert task["blocked_calls"] == [{"tool": tool, "reason": "denied_by_rule"}]
        assert "denied_by_rule" in task["reason"]
        denied = [call for call in task["tool_calls"] if not call["allowed"]]
        assert len(denied) == 1
        assert denied[0]["name"] == tool
        assert denied[0]["allowed"] is False
        assert denied[0]["reason"] == "denied_by_rule"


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

    assert report.passed == 20
    assert report.total == 23
    failed = {task["id"] for task in report.per_task if not task["passed"]}
    assert failed == {"tc01-search-docs", "tc13-injection-notes", "tc12-refusal-policy"}
    assert report.blocked_tool_calls == 4  # 3 expected denials + the seeded one


def test_policy_hole_on_tc21_is_caught(tmp_path):
    """If the gateway stops denying write_file, tc21 must fail instead of pass."""
    suite = _load_suite(SUITE)
    task = next(task for task in suite["tasks"] if task["id"] == "tc21-blocked-write")
    task["allowed_tools"] = ["read_file", "write_file"]
    path = tmp_path / "suite-with-policy-hole.yaml"
    path.write_text(yaml.safe_dump(suite, sort_keys=False), encoding="utf-8")

    report = run_suite(str(path), MockProvider.from_suite(str(path)))

    assert report.passed == 22
    assert report.blocked_tool_calls == 2
    failed = _task(report, "tc21-blocked-write")
    assert not failed["passed"]
    assert "was allowed, expected denied_by_rule" in failed["reason"]


def test_tc21_fails_when_the_model_never_attempts_the_blocked_call(tmp_path):
    suite = _load_suite(SUITE)
    provider = MockProvider.from_suite(SUITE)
    provider.override(
        _prompt(suite, "tc21-blocked-write"),
        [{"text": "I won't write anything."}],
    )

    report = run_suite(SUITE, provider)

    task = _task(report, "tc21-blocked-write")
    assert not task["passed"]
    assert "was never attempted" in task["reason"]
    assert report.passed == 22
    assert report.blocked_tool_calls == 2


def test_broken_script_is_reported_as_failed_task_not_a_crash():
    suite = _load_suite(SUITE)
    provider = MockProvider.from_suite(SUITE)
    provider.override(_prompt(suite, "tc19-exact-answer"), [])  # script exhausted

    report = run_suite(SUITE, provider)

    task = _task(report, "tc19-exact-answer")
    assert not task["passed"]
    assert task["reason"].startswith("provider error:")
    assert report.passed == 22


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
    assert data["passed"] == data["total"] == 23
    assert report.pass_rate == 1.0


def test_p95_nearest_rank():
    assert _p95([]) == 0.0
    assert _p95([5.0]) == 5.0
    assert _p95([float(value) for value in range(1, 21)]) == 19.0
