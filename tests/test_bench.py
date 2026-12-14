"""Tests for the routed-vs-baseline bench orchestration and CLI command."""

from __future__ import annotations

import json

import pytest

from agent_gate.cli import main
from fake_openai_server import FakeOpenAIServer

CONFIG = """
[router]
timezone = "UTC"
default_model = "routed-model"
fallbacks = ["routed-model"]
"""

WINDOW = """
[[router.windows]]
name = "peak"
days = ["Mon"]
start = "08:00"
end = "11:00"
model = "window-model"
"""

PRICES = """
version = "bench-test"

[prices.routed-model]
input_per_mtok = 1.0
output_per_mtok = 2.0

[prices.pinned-model]
input_per_mtok = 2.0
output_per_mtok = 4.0

[prices.window-model]
input_per_mtok = 3.0
output_per_mtok = 6.0

[prices.fallback-model]
input_per_mtok = 4.0
output_per_mtok = 8.0
"""


def write_config(tmp_path, window: str = "") -> str:
    config_path = tmp_path / "agent-gate.toml"
    config_path.write_text(CONFIG + window, encoding="utf-8")
    (tmp_path / "prices.toml").write_text(PRICES, encoding="utf-8")
    return str(config_path)


def write_suite(tmp_path, tasks: int = 2, expected: str = "fake answer") -> str:
    entries = []
    for index in range(tasks):
        entries.append(
            f"""
  - id: b{index + 1}
    prompt: "task {index + 1}"
    allowed_tools: []
    expect:
      kind: exact
      output: "{expected}"
"""
        )
    path = tmp_path / "bench-smoke.yaml"
    path.write_text("suite: bench-smoke\ntasks:" + "".join(entries), encoding="utf-8")
    return str(path)


def set_env(monkeypatch, server):
    monkeypatch.setenv("AGENT_GATE_BASE_URL", server.base_url)
    monkeypatch.setenv("AGENT_GATE_API_KEY", "sk-fake")
    monkeypatch.delenv("AGENT_GATE_MODEL", raising=False)


def bench_args(config, suite, report, *extra):
    return [
        "bench",
        "--config",
        config,
        "--suite",
        suite,
        "--model",
        "routed-model",
        "--baseline",
        "pinned-model",
        "--json-out",
        report,
        *extra,
    ]


def test_bench_runs_routed_and_pinned_and_writes_json(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    suite = write_suite(tmp_path)
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(bench_args(config, suite, str(report_path)))
        requests = list(server.requests)
    out = capsys.readouterr().out
    data = json.loads(report_path.read_text(encoding="utf-8"))

    assert code == 0
    assert "cost/success" in out
    assert "routed" in out and "baseline" in out
    assert data["routed"]["passed"] == 2
    assert data["routed"]["total"] == 2
    assert data["baseline"]["passed"] == 2
    assert data["route"]["reason"] == "default:outside-window"
    assert data["routed"]["cost_usd"] == pytest.approx(2 * 0.0002)
    assert data["baseline"]["cost_usd"] == pytest.approx(2 * 0.0004)
    assert data["routed"]["cost_per_success"] == pytest.approx(0.0002)
    assert data["routed"]["models_used"] == {"routed-model": 2}
    assert data["baseline"]["models_used"] == {"pinned-model": 2}
    assert [request["body"]["model"] for request in requests] == [
        "routed-model",
        "routed-model",
        "pinned-model",
        "pinned-model",
    ]


def test_bench_routed_run_follows_the_price_window(tmp_path, monkeypatch):
    config = write_config(tmp_path, WINDOW)
    suite = write_suite(tmp_path)
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(
            bench_args(config, suite, str(report_path), "--now", "2026-12-14T09:30:00+00:00")
        )
        models = [request["body"]["model"] for request in server.requests]
    data = json.loads(report_path.read_text(encoding="utf-8"))

    assert code == 0
    assert data["route"]["window"] == "peak"
    assert data["route"]["model"] == "window-model"
    assert data["routed"]["models_used"] == {"window-model": 2}
    assert data["routed"]["cost_usd"] == pytest.approx(2 * 0.0006)
    assert models[:2] == ["window-model", "window-model"]
    assert models[2:] == ["pinned-model", "pinned-model"]


def test_bench_falls_back_when_the_window_model_fails(tmp_path, monkeypatch):
    fallbacks = """
[router]
timezone = "UTC"
default_model = "routed-model"
fallbacks = ["fallback-model"]
"""
    config_path = tmp_path / "agent-gate.toml"
    config_path.write_text(fallbacks + WINDOW, encoding="utf-8")
    (tmp_path / "prices.toml").write_text(PRICES, encoding="utf-8")
    suite = write_suite(tmp_path, tasks=1)
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer(failures=[500, 500]) as server:
        set_env(monkeypatch, server)
        code = main(
            bench_args(
                str(config_path),
                suite,
                str(report_path),
                "--now",
                "2026-12-14T09:30:00+00:00",
            )
        )
        request_models = [request["body"]["model"] for request in server.requests]
    data = json.loads(report_path.read_text(encoding="utf-8"))

    assert code == 0
    assert request_models == [
        "window-model",
        "window-model",
        "fallback-model",
        "pinned-model",
    ]
    assert data["routed"]["passed"] == 1
    assert data["routed"]["models_used"] == {"fallback-model": 1}


def test_bench_without_a_key_exits_2_and_makes_no_request(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    suite = write_suite(tmp_path)
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer() as server:
        monkeypatch.setenv("AGENT_GATE_BASE_URL", server.base_url)
        monkeypatch.delenv("AGENT_GATE_API_KEY", raising=False)
        monkeypatch.delenv("AGENT_GATE_MODEL", raising=False)
        code = main(bench_args(config, suite, str(report_path)))
        requests = list(server.requests)
    assert code == 2
    assert "AGENT_GATE_API_KEY" in capsys.readouterr().err
    assert requests == []
    assert not report_path.exists()


def test_bench_without_a_base_url_exits_2(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    suite = write_suite(tmp_path)
    monkeypatch.delenv("AGENT_GATE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_GATE_MODEL", raising=False)
    code = main(bench_args(config, suite, str(tmp_path / "r.json")))
    assert code == 2
    assert "AGENT_GATE_BASE_URL" in capsys.readouterr().err


def test_bench_missing_suite_exits_2(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(bench_args(config, str(tmp_path / "missing.yaml"), str(tmp_path / "r.json")))
    assert code == 2
    assert "suite not found" in capsys.readouterr().err


def test_bench_rejects_an_invalid_suite(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    bad = tmp_path / "bad.yaml"
    bad.write_text('suite: bad\ntasks:\n  - prompt: "missing id"\n', encoding="utf-8")
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(bench_args(config, str(bad), str(tmp_path / "r.json")))
    assert code == 2
    assert "invalid suite" in capsys.readouterr().err


def test_bench_warns_when_prices_are_missing(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "agent-gate.toml"
    config_path.write_text(CONFIG, encoding="utf-8")
    suite = write_suite(tmp_path)
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(bench_args(str(config_path), suite, str(report_path)))
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 0
    assert "no prices.toml" in capsys.readouterr().err
    assert data["routed"]["cost_usd"] == 0.0
    assert data["baseline"]["cost_usd"] == 0.0


def test_bench_reports_no_cost_per_success_when_nothing_passes(tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    suite = write_suite(tmp_path, expected="never matches")
    report_path = tmp_path / "bench-report.json"
    with FakeOpenAIServer() as server:
        set_env(monkeypatch, server)
        code = main(bench_args(config, suite, str(report_path)))
    data = json.loads(report_path.read_text(encoding="utf-8"))
    out = capsys.readouterr().out
    assert code == 0
    assert data["routed"]["passed"] == 0
    assert data["routed"]["cost_per_success"] is None
    assert data["baseline"]["cost_per_success"] is None
    assert out.count("0/2") == 2
