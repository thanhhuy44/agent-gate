"""Tests for the SQLite cost ledger."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from agent_gate.ledger import Ledger, LedgerEntry, LedgerError

TZ = "Asia/Saigon"


def entry(
    agent: str = "agent-a",
    model: str = "model-a",
    ts: datetime | None = None,
    cost: float = 0.01,
    task: str | None = "task-1",
    status: str = "ok",
    tokens_in: int = 100,
    tokens_out: int = 50,
) -> LedgerEntry:
    return LedgerEntry(
        agent=agent,
        model=model,
        ts=ts,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        price_snapshot={"version": "v1", "model": model},
        cost_usd=cost,
        task_id=task,
        latency_ms=100.0,
        status=status,
    )


def test_record_and_read_back():
    ledger = Ledger()
    row_id = ledger.record(entry())
    rows = list(ledger.iter_requests())
    assert row_id == rows[0]["id"]
    assert rows[0]["agent"] == "agent-a"
    assert rows[0]["tokens_in"] == 100
    assert rows[0]["status"] == "ok"
    ledger.close()


def test_default_timestamp_is_now():
    ledger = Ledger()
    ledger.record(entry(ts=None))
    row = next(ledger.iter_requests())
    assert row["ts"].startswith(str(datetime.now(UTC).year))
    ledger.close()


def test_day_uses_the_ledger_timezone():
    ledger = Ledger(timezone_name=TZ)
    # 00:30 in Saigon is still the previous day in UTC.
    moment = datetime(2026, 12, 14, 0, 30, tzinfo=ZoneInfo(TZ))
    ledger.record(entry(ts=moment, cost=1.5))
    assert next(ledger.iter_requests())["day"] == "2026-12-14"
    assert ledger.daily_spend("agent-a", date(2026, 12, 14)) == pytest.approx(1.5)
    assert ledger.daily_spend("agent-a", date(2026, 12, 13)) == 0.0
    ledger.close()


def test_summary_by_agent_model_task_and_day():
    ledger = Ledger(timezone_name=TZ)
    moment = datetime(2026, 12, 14, 9, tzinfo=ZoneInfo(TZ))
    ledger.record(entry(agent="a", model="m1", ts=moment, cost=0.1, task="t1"))
    ledger.record(entry(agent="a", model="m2", ts=moment, cost=0.2, task="t1"))
    ledger.record(entry(agent="b", model="m1", ts=moment, cost=0.3, task=None))

    by_agent = {row["key"]: row for row in ledger.summary("agent")}
    assert by_agent["a"]["requests"] == 2
    assert by_agent["a"]["cost_usd"] == pytest.approx(0.3)
    assert by_agent["b"]["requests"] == 1

    by_model = {row["key"]: row for row in ledger.summary("model")}
    assert by_model["m1"]["requests"] == 2

    by_task = {row["key"]: row for row in ledger.summary("task")}
    assert set(by_task) == {"t1", "(none)"}

    by_day = {row["key"]: row for row in ledger.summary("day")}
    assert by_day["2026-12-14"]["requests"] == 3
    ledger.close()


def test_unknown_grouping_raises():
    ledger = Ledger()
    with pytest.raises(ValueError, match="unknown grouping"):
        ledger.summary("nonsense")
    ledger.close()


def test_totals_and_cost_per_success():
    ledger = Ledger()
    ledger.record(entry(cost=0.2, status="ok"))
    ledger.record(entry(cost=0.1, status="error"))
    totals = ledger.totals()
    assert totals["requests"] == 2
    assert totals["successes"] == 1
    assert totals["cost_usd"] == pytest.approx(0.3)
    assert totals["cost_per_success"] == pytest.approx(0.3)
    ledger.close()


def test_cost_per_success_is_none_without_successes():
    ledger = Ledger()
    ledger.record(entry(status="error"))
    assert ledger.totals()["cost_per_success"] is None
    assert ledger.cost_per_successful_task() is None
    ledger.close()


def test_cost_per_successful_task_averages_tasks_with_a_success():
    ledger = Ledger()
    ledger.record(entry(task="t1", cost=0.1, status="ok"))
    ledger.record(entry(task="t1", cost=0.1, status="ok"))
    ledger.record(entry(task="t2", cost=0.2, status="ok"))
    ledger.record(entry(task="t3", cost=0.4, status="error"))
    # t1 costs 0.2 in total, t2 costs 0.2; t3 never succeeded and is ignored.
    assert ledger.cost_per_successful_task() == pytest.approx(0.2)
    ledger.close()


def test_tool_events_are_counted_and_grouped():
    ledger = Ledger()
    ledger.record_tool_event("a", "shell.run", "deny", "denied_by_rule")
    ledger.record_tool_event("a", "fs.write", "deny", "not_allowlisted")
    ledger.record_tool_event("a", "fs.read", "allow", "allowed")
    assert ledger.totals()["blocked_tool_calls"] == 2
    denials = {row["reason"]: row["count"] for row in ledger.tool_denials()}
    assert denials == {"denied_by_rule": 1, "not_allowlisted": 1}
    ledger.close()


def test_price_snapshot_round_trips_as_json():
    import json

    ledger = Ledger()
    ledger.record(entry())
    row = next(ledger.iter_requests())
    assert json.loads(row["price_snapshot"]) == {"version": "v1", "model": "model-a"}
    ledger.close()


def test_migrations_are_idempotent_and_keep_data(tmp_path):
    path = tmp_path / "cost.db"
    first = Ledger(path)
    assert first.schema_version == 1
    first.record(entry())
    first.close()

    second = Ledger(path)
    assert second.schema_version == 1
    assert second.totals()["requests"] == 1
    second.close()


def test_newer_schema_is_rejected(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(LedgerError, match="newer"):
        Ledger(path)


def test_context_manager_returns_self():
    with Ledger() as ledger:
        assert ledger.schema_version == 1


def test_unknown_timezone_is_rejected():
    with pytest.raises(LedgerError, match="timezone"):
        Ledger(timezone_name="Mars/Olympus")
