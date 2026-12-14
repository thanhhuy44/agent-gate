"""Tests for the OpenAI-compatible FastAPI proxy."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from agent_gate.config import (
    BudgetConfig,
    GateConfig,
    Price,
    PriceBook,
    RouterConfig,
    TimeWindow,
    ToolPolicyConfig,
)
from agent_gate.ledger import Ledger, LedgerEntry
from agent_gate.proxy import MockUpstream, create_app

TZ = "Asia/Saigon"
MONDAY_PEAK = datetime(2026, 12, 14, 9, 30, tzinfo=ZoneInfo(TZ))


def config(cap: float | None = 10.0) -> GateConfig:
    router = RouterConfig(
        timezone=TZ,
        default_model="economy-model",
        fallbacks=("economy-model", "standard-model", "premium-model"),
        windows=(
            TimeWindow(
                "peak-morning", frozenset({0, 1, 2, 3, 4}), time(8), time(11), "premium-model"
            ),
        ),
        budget=BudgetConfig(daily_cap_usd=cap),
    )
    prices = PriceBook(
        version="test-v1",
        prices={
            "premium-model": Price("premium-model", 3.0, 15.0),
            "standard-model": Price("standard-model", 1.0, 4.0),
            "economy-model": Price("economy-model", 0.15, 0.6),
        },
    )
    return GateConfig(router=router, tool_policy=ToolPolicyConfig(), prices=prices)


def client(
    cap: float | None = 10.0, upstream=None, ledger=None, clock=None
) -> tuple[TestClient, Ledger]:
    ledger = ledger or Ledger(timezone_name=TZ)
    app = create_app(
        config(cap),
        ledger,
        clock=clock or (lambda: MONDAY_PEAK),
        upstream=upstream or MockUpstream(),
    )
    return TestClient(app), ledger


def test_healthz():
    test_client, ledger = client()
    response = test_client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    ledger.close()


def test_empty_ledger_summary():
    test_client, ledger = client()
    body = test_client.get("/v1/ledger/summary").json()
    assert body["totals"]["requests"] == 0
    assert body["by_agent"] == []
    ledger.close()


def test_chat_completions_routes_and_records():
    upstream = MockUpstream()
    test_client, ledger = client(upstream=upstream)
    response = test_client.post(
        "/v1/chat/completions",
        json={"agent": "agent-a", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["agent_gate"]["model"] == "premium-model"
    assert body["agent_gate"]["reason"] == "window:peak-morning"
    assert upstream.calls[0]["model"] == "premium-model"

    row = next(ledger.iter_requests())
    assert row["agent"] == "agent-a"
    assert row["model"] == "premium-model"
    assert row["tokens_in"] == 10
    assert row["tokens_out"] == 5
    # 10 in * $3/Mtok + 5 out * $15/Mtok
    assert row["cost_usd"] == pytest.approx(0.000105)
    ledger.close()


def test_the_payload_model_is_overridden_by_the_router():
    upstream = MockUpstream()
    test_client, ledger = client(upstream=upstream)
    test_client.post(
        "/v1/chat/completions",
        json={"model": "user-supplied-model", "messages": []},
    )
    assert upstream.calls[0]["model"] == "premium-model"
    assert upstream.calls[0]["payload"]["model"] == "user-supplied-model"
    ledger.close()


def test_agent_can_come_from_a_header():
    test_client, ledger = client()
    test_client.post(
        "/v1/chat/completions",
        headers={"x-agent-gate-agent": "header-agent"},
        json={"messages": []},
    )
    assert next(ledger.iter_requests())["agent"] == "header-agent"
    ledger.close()


def test_task_id_is_recorded():
    test_client, ledger = client()
    test_client.post("/v1/chat/completions", json={"task_id": "task-9", "messages": []})
    assert next(ledger.iter_requests())["task_id"] == "task-9"
    ledger.close()


def test_fallback_is_used_when_the_first_model_fails():
    upstream = MockUpstream(fail_models=("premium-model",))
    test_client, ledger = client(upstream=upstream)
    response = test_client.post("/v1/chat/completions", json={"messages": []})
    body = response.json()
    assert response.status_code == 200
    assert body["agent_gate"]["model"] == "economy-model"
    assert body["agent_gate"]["fallbacks_tried"] == ["premium-model"]
    statuses = [(row["model"], row["status"]) for row in ledger.iter_requests()]
    assert statuses == [
        ("premium-model", "error"),
        ("economy-model", "ok"),
    ]
    ledger.close()


def test_all_models_failing_returns_502():
    upstream = MockUpstream(fail_models=("premium-model", "economy-model", "standard-model"))
    test_client, ledger = client(upstream=upstream)
    response = test_client.post("/v1/chat/completions", json={"messages": []})
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail["error"] == "all_models_failed"
    assert detail["tried"] == ["premium-model", "economy-model", "standard-model"]
    assert ledger.totals()["requests"] == 3
    ledger.close()


def test_budget_exhausted_returns_429():
    ledger = Ledger(timezone_name=TZ)
    ledger.record(
        LedgerEntry(
            agent="agent-a",
            model="premium-model",
            ts=MONDAY_PEAK,
            cost_usd=10.0,
            status="ok",
        )
    )
    test_client, _ = client(cap=10.0, ledger=ledger)
    response = test_client.post("/v1/chat/completions", json={"agent": "agent-a", "messages": []})
    assert response.status_code == 429
    assert response.json()["detail"]["error"] == "budget_exhausted"
    ledger.close()


def test_invalid_json_body_is_400():
    test_client, ledger = client()
    response = test_client.post(
        "/v1/chat/completions", content="not json", headers={"content-type": "application/json"}
    )
    assert response.status_code == 400
    ledger.close()


def test_non_object_json_body_is_400():
    test_client, ledger = client()
    response = test_client.post("/v1/chat/completions", json=[1, 2, 3])
    assert response.status_code == 400
    ledger.close()


def test_summary_after_requests():
    test_client, ledger = client()
    test_client.post("/v1/chat/completions", json={"agent": "a", "messages": []})
    test_client.post("/v1/chat/completions", json={"agent": "a", "messages": []})
    body = test_client.get("/v1/ledger/summary").json()
    assert body["totals"]["requests"] == 2
    assert body["by_agent"][0]["key"] == "a"
    assert body["by_agent"][0]["requests"] == 2
    ledger.close()
