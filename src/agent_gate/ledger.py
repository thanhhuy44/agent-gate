"""SQLite cost ledger.

One row per model request (tokens, price snapshot, cost, latency, status) plus
one row per tool decision, so policy denials are auditable. Schema changes go
through the numbered migrations below and ``PRAGMA user_version``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA_VERSION = 1

_MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        day TEXT NOT NULL,
        agent TEXT NOT NULL,
        model TEXT NOT NULL,
        tokens_in INTEGER NOT NULL DEFAULT 0,
        tokens_out INTEGER NOT NULL DEFAULT 0,
        price_snapshot TEXT NOT NULL DEFAULT '{}',
        cost_usd REAL NOT NULL DEFAULT 0,
        task_id TEXT,
        latency_ms REAL,
        status TEXT NOT NULL DEFAULT 'ok'
    );
    CREATE INDEX idx_requests_agent_day ON requests(agent, day);
    CREATE INDEX idx_requests_task ON requests(task_id);
    CREATE INDEX idx_requests_day ON requests(day);

    CREATE TABLE tool_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        agent TEXT NOT NULL,
        tool TEXT NOT NULL,
        decision TEXT NOT NULL,
        reason TEXT NOT NULL,
        runtime TEXT,
        task_id TEXT
    );
    CREATE INDEX idx_tool_events_agent ON tool_events(agent);
    CREATE INDEX idx_tool_events_decision ON tool_events(decision);
    """,
}


class LedgerError(RuntimeError):
    """Raised when the ledger file is on an unsupported schema version."""


@dataclass(frozen=True)
class LedgerEntry:
    """One request row. ``ts`` defaults to now (UTC) and ``day`` is derived."""

    agent: str
    model: str
    ts: datetime | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    price_snapshot: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    task_id: str | None = None
    latency_ms: float | None = None
    status: str = "ok"


def _utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


class Ledger:
    """Thin, synchronous wrapper around a SQLite database.

    ``timezone`` decides which calendar day a request belongs to (the budget
    guard and the per-day report both use it).
    """

    def __init__(self, path: str | Path = ":memory:", timezone_name: str = "UTC") -> None:
        self.path = str(path)
        try:
            self._zone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise LedgerError(f"unknown timezone {timezone_name!r}") from exc
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    # -- lifecycle ---------------------------------------------------------
    def _migrate(self) -> None:
        current = self.schema_version
        if current > SCHEMA_VERSION:
            raise LedgerError(
                f"ledger schema v{current} is newer than this agent-gate (v{SCHEMA_VERSION})"
            )
        for version in range(current + 1, SCHEMA_VERSION + 1):
            self._conn.executescript(_MIGRATIONS[version])
            self._conn.execute(f"PRAGMA user_version = {version}")
            self._conn.commit()

    @property
    def schema_version(self) -> int:
        row = self._conn.execute("PRAGMA user_version").fetchone()
        return int(row[0])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- writes ------------------------------------------------------------
    def record(self, entry: LedgerEntry) -> int:
        """Insert one request row and return its id."""
        ts = _utc(entry.ts or datetime.now(UTC))
        day = ts.astimezone(self._zone).date().isoformat()
        cursor = self._conn.execute(
            """
            INSERT INTO requests
                (ts, day, agent, model, tokens_in, tokens_out, price_snapshot,
                 cost_usd, task_id, latency_ms, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts.isoformat(timespec="seconds"),
                day,
                entry.agent,
                entry.model,
                entry.tokens_in,
                entry.tokens_out,
                json.dumps(entry.price_snapshot, sort_keys=True),
                entry.cost_usd,
                entry.task_id,
                entry.latency_ms,
                entry.status,
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    def record_tool_event(
        self,
        agent: str,
        tool: str,
        decision: str,
        reason: str,
        runtime: str | None = None,
        task_id: str | None = None,
        ts: datetime | None = None,
    ) -> int:
        """Insert one tool allow/deny row and return its id."""
        moment = _utc(ts or datetime.now(UTC)).isoformat(timespec="seconds")
        cursor = self._conn.execute(
            """
            INSERT INTO tool_events (ts, agent, tool, decision, reason, runtime, task_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (moment, agent, tool, decision, reason, runtime, task_id),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    # -- reads -------------------------------------------------------------
    def daily_spend(self, agent: str, day: date) -> float:
        """Total cost booked for ``agent`` on local calendar ``day``."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM requests WHERE agent = ? AND day = ?",
            (agent, day.isoformat()),
        ).fetchone()
        return float(row[0])

    def summary(self, by: str = "agent") -> list[dict[str, Any]]:
        """Aggregate requests grouped by ``agent``, ``model``, ``day`` or ``task``."""
        columns = {
            "agent": "agent",
            "model": "model",
            "day": "day",
            "task": "COALESCE(task_id, '(none)')",
        }
        if by not in columns:
            raise ValueError(f"unknown grouping {by!r}; expected one of {sorted(columns)}")
        expr = columns[by]
        rows = self._conn.execute(
            f"""
            SELECT {expr} AS key,
                   COUNT(*) AS requests,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out,
                   COALESCE(SUM(cost_usd), 0) AS cost_usd,
                   COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS successes,
                   COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
            FROM requests
            GROUP BY key
            ORDER BY key
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def totals(self) -> dict[str, Any]:
        """Overall counters used by ``/v1/ledger/summary`` and the CLI."""
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS requests,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out,
                   COALESCE(SUM(cost_usd), 0) AS cost_usd,
                   COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS successes,
                   COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
            FROM requests
            """
        ).fetchone()
        blocked = self._conn.execute(
            "SELECT COUNT(*) FROM tool_events WHERE decision = 'deny'"
        ).fetchone()[0]
        data = dict(row)
        data["blocked_tool_calls"] = int(blocked)
        data["cost_per_success"] = (
            data["cost_usd"] / data["successes"] if data["successes"] else None
        )
        return data

    def cost_per_successful_task(self) -> float | None:
        """Average total cost of every task that had at least one success.

        Requests without a ``task_id`` are ignored here; use
        ``totals()['cost_per_success']`` for the request-level number.
        """
        row = self._conn.execute(
            """
            WITH ok_tasks AS (
                SELECT DISTINCT task_id FROM requests
                WHERE status = 'ok' AND task_id IS NOT NULL
            )
            SELECT SUM(r.cost_usd) / NULLIF((SELECT COUNT(*) FROM ok_tasks), 0)
            FROM requests r
            WHERE r.task_id IN (SELECT task_id FROM ok_tasks)
            """
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def tool_denials(self) -> list[dict[str, Any]]:
        """Denied tool calls grouped by reason, most frequent first."""
        rows = self._conn.execute(
            """
            SELECT reason, COUNT(*) AS count
            FROM tool_events WHERE decision = 'deny'
            GROUP BY reason ORDER BY count DESC, reason
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def iter_requests(self) -> Iterator[dict[str, Any]]:
        """All request rows, oldest first (used by reports and tests)."""
        for row in self._conn.execute("SELECT * FROM requests ORDER BY id"):
            yield dict(row)

    def iter_tool_events(self) -> Iterator[dict[str, Any]]:
        """All tool decision rows, oldest first."""
        for row in self._conn.execute("SELECT * FROM tool_events ORDER BY id"):
            yield dict(row)
