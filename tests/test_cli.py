"""Tests for the ``agent-gate`` CLI."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from agent_gate.cli import main
from agent_gate.ledger import Ledger, LedgerEntry

TZ = "Asia/Saigon"
PEAK = datetime(2026, 12, 14, 9, 30, tzinfo=ZoneInfo(TZ))

CONFIG = """
[router]
timezone = "Asia/Saigon"
default_model = "economy-model"
fallbacks = ["economy-model", "standard-model", "premium-model"]

[[router.windows]]
name = "peak-morning"
days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
start = "08:00"
end = "11:00"
model = "premium-model"

[router.budget]
daily_cap_usd = 5.0

[tool_policy.profiles.careful]
allow = ["fs.read", "browser.*"]
deny = ["shell.*"]
requires = ["secret_store"]

[tool_policy.runtimes.full]
capabilities = ["secret_store", "browser"]

[tool_policy.runtimes.bare]
capabilities = []
"""

PRICES = """
version = "cli-test"

[prices.premium-model]
input_per_mtok = 3.0
output_per_mtok = 15.0

[prices.economy-model]
input_per_mtok = 0.15
output_per_mtok = 0.6
"""


def write_config(tmp_path):
    (tmp_path / "agent-gate.toml").write_text(CONFIG, encoding="utf-8")
    (tmp_path / "prices.toml").write_text(PRICES, encoding="utf-8")
    return tmp_path / "agent-gate.toml"


def test_route_peak(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(["route", "--config", str(config), "--agent", "a", "--now", PEAK.isoformat()])
    out = capsys.readouterr().out
    assert code == 0
    assert "model:     premium-model" in out
    assert "window:    peak-morning" in out


def test_route_json(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(
        ["route", "--config", str(config), "--agent", "a", "--now", PEAK.isoformat(), "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["model"] == "premium-model"
    assert payload["fallbacks"] == ["economy-model", "standard-model"]


def test_route_outside_window(tmp_path, capsys):
    config = write_config(tmp_path)
    main(["route", "--config", str(config), "--now", "2026-12-14T12:30:00+07:00"])
    assert "economy-model" in capsys.readouterr().out


def test_route_refused_when_budget_is_exhausted(tmp_path, capsys):
    config = write_config(tmp_path)
    db = tmp_path / "cost.db"
    with Ledger(db, timezone_name=TZ) as ledger:
        ledger.record(LedgerEntry(agent="a", model="premium-model", ts=PEAK, cost_usd=5.0))
    code = main(
        [
            "route",
            "--config",
            str(config),
            "--agent",
            "a",
            "--now",
            PEAK.isoformat(),
            "--db",
            str(db),
        ]
    )
    out = capsys.readouterr().out
    assert code == 3
    assert "budget_exhausted" in out


def test_route_rejects_a_bad_timestamp(tmp_path):
    config = write_config(tmp_path)
    try:
        main(["route", "--config", str(config), "--now", "yesterday"])
    except SystemExit as exc:
        assert "invalid --now" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected SystemExit")


def test_ledger_report(tmp_path, capsys):
    db = tmp_path / "cost.db"
    with Ledger(db) as ledger:
        ledger.record(LedgerEntry(agent="agent-a", model="m", cost_usd=0.01, status="ok"))
        ledger.record(LedgerEntry(agent="agent-b", model="m", cost_usd=0.02, status="ok"))
    code = main(["ledger", "report", "--db", str(db)])
    out = capsys.readouterr().out
    assert code == 0
    assert "agent-a" in out
    assert "TOTAL" in out
    assert "cost per successful request" in out


def test_ledger_report_empty(tmp_path, capsys):
    code = main(["ledger", "report", "--db", str(tmp_path / "empty.db")])
    assert code == 0
    assert "no requests recorded" in capsys.readouterr().out


def test_ledger_report_json(tmp_path, capsys):
    db = tmp_path / "cost.db"
    with Ledger(db) as ledger:
        ledger.record(LedgerEntry(agent="agent-a", model="m", cost_usd=0.01, task_id="t1"))
    code = main(["ledger", "report", "--db", str(db), "--by", "task", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["rows"][0]["key"] == "t1"
    assert payload["totals"]["requests"] == 1


def test_policy_check_allowed(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(
        [
            "policy",
            "check",
            "--config",
            str(config),
            "--agent",
            "careful",
            "--tool",
            "fs.read",
            "--runtime",
            "full",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["allowed"] is True


def test_policy_check_denied(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(
        [
            "policy",
            "check",
            "--config",
            str(config),
            "--agent",
            "careful",
            "--tool",
            "shell.run",
            "--runtime",
            "full",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["reason"] == "denied_by_rule"


def test_policy_check_missing_capability(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(
        [
            "policy",
            "check",
            "--config",
            str(config),
            "--agent",
            "careful",
            "--tool",
            "fs.read",
            "--runtime",
            "bare",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["reason"] == "runtime_missing_capability"
    assert payload["missing_capabilities"] == ["secret_store"]


def test_mcp_proxy_requires_a_server_command(tmp_path, capsys):
    config = write_config(tmp_path)
    code = main(["mcp-proxy", "--config", str(config), "--agent", "careful"])
    assert code == 2
    assert "missing server command" in capsys.readouterr().err


def test_eval_run_reports_a_missing_provider(capsys):
    code = main(["eval", "run", "--suite", "x.yaml", "--provider", "no_such_module:Provider"])
    assert code == 2
    assert "not found" in capsys.readouterr().err


def test_run_with_the_offline_mock(tmp_path, capsys):
    config = write_config(tmp_path)
    db = tmp_path / "run.db"
    code = main(
        [
            "run",
            "--config",
            str(config),
            "--agent",
            "a",
            "--prompt",
            "hello",
            "--db",
            str(db),
            "--now",
            PEAK.isoformat(),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "premium-model" in out
    assert "mock reply" in out
    with Ledger(db) as ledger:
        assert ledger.totals()["requests"] == 1


def test_no_command_prints_help(capsys):
    code = main([])
    assert code == 0
    assert "usage: agent-gate" in capsys.readouterr().out
