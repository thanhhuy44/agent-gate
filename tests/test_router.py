"""Tests for the price-window router."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from agent_gate.config import BudgetConfig, ConfigError, RouterConfig, TimeWindow
from agent_gate.router import BudgetExceeded, Router

TZ = "Asia/Saigon"
MONDAY = datetime(2026, 12, 14, tzinfo=ZoneInfo(TZ))
SATURDAY = datetime(2026, 12, 19, tzinfo=ZoneInfo(TZ))


def config(cap: float | None = None) -> RouterConfig:
    return RouterConfig(
        timezone=TZ,
        default_model="economy-model",
        fallbacks=("economy-model", "standard-model", "premium-model"),
        windows=(
            TimeWindow(
                "peak-morning", frozenset({0, 1, 2, 3, 4}), time(8), time(11), "premium-model"
            ),
            TimeWindow(
                "peak-afternoon", frozenset({0, 1, 2, 3, 4}), time(13), time(17), "standard-model"
            ),
        ),
        budget=BudgetConfig(daily_cap_usd=cap),
    )


def at(hour: int, minute: int = 0, day: datetime = MONDAY) -> datetime:
    return day.replace(hour=hour, minute=minute)


def test_peak_morning_routes_to_premium():
    decision = Router(config()).resolve("agent", at(9, 30))
    assert decision.model == "premium-model"
    assert decision.reason == "window:peak-morning"
    assert decision.window == "peak-morning"


def test_peak_afternoon_routes_to_standard():
    decision = Router(config()).resolve("agent", at(14))
    assert decision.model == "standard-model"
    assert decision.window == "peak-afternoon"


def test_window_start_is_inclusive_and_end_exclusive():
    router = Router(config())
    assert router.resolve("agent", at(8)).model == "premium-model"
    assert router.resolve("agent", at(11)).model == "economy-model"


def test_outside_windows_uses_default():
    decision = Router(config()).resolve("agent", at(12, 30))
    assert decision.model == "economy-model"
    assert decision.reason == "default:outside-window"
    assert decision.window is None


def test_weekend_uses_default():
    decision = Router(config()).resolve("agent", SATURDAY.replace(hour=9))
    assert decision.model == "economy-model"


def test_naive_datetime_is_interpreted_as_utc():
    # 02:30 UTC == 09:30 in Saigon.
    naive = datetime(2026, 12, 14, 2, 30)
    decision = Router(config()).resolve("agent", naive)
    assert decision.model == "premium-model"


def test_injected_clock_is_used_when_now_is_omitted():
    router = Router(config(), clock=lambda: at(9, 15))
    assert router.resolve("agent").model == "premium-model"


def test_fallbacks_exclude_the_primary_model():
    decision = Router(config()).resolve("agent", at(9))
    assert decision.fallbacks == ("economy-model", "standard-model")


def test_budget_under_cap_routes_normally():
    router = Router(config(cap=5.0), spend=lambda agent, day: 1.0)
    assert router.resolve("agent", at(9)).model == "premium-model"


def test_budget_exhausted_refuses_route():
    router = Router(config(cap=5.0), spend=lambda agent, day: 5.0)
    with pytest.raises(BudgetExceeded) as raised:
        router.resolve("agent", at(9))
    exc = raised.value
    assert exc.reason == "budget_exhausted"
    assert exc.agent == "agent"
    assert exc.cap_usd == 5.0
    assert exc.spent_usd == 5.0
    assert exc.day.isoformat() == "2026-12-14"


def test_budget_is_ignored_without_a_spend_lookup():
    router = Router(config(cap=0.0))
    assert router.resolve("agent", at(9)).model == "premium-model"


def test_unknown_timezone_is_a_config_error():
    with pytest.raises(ConfigError, match="unknown timezone"):
        Router(config().__class__(timezone="Mars/Olympus"))
