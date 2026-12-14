"""Tests for the shared eval runner contract."""

from __future__ import annotations

from agent_gate.eval.runner import EvalReport, Provider


def test_eval_report_defaults():
    report = EvalReport()
    assert report.passed == 0
    assert report.total == 0
    assert report.cost_usd == 0.0
    assert report.p95_latency_ms == 0.0
    assert report.blocked_tool_calls == 0
    assert report.per_task == []


def test_eval_report_pass_rate():
    assert EvalReport(passed=3, total=4).pass_rate == 0.75
    assert EvalReport().pass_rate == 0.0


def test_provider_protocol_accepts_a_complete_method():
    class FakeProvider:
        def complete(self, prompt, tools=None):
            return {"text": prompt, "tool_calls": []}

    assert isinstance(FakeProvider(), Provider)
