"""Tests for the TOML config layer."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from agent_gate.config import ConfigError, GateConfig, TimeWindow, load_prices

BASE = """
[router]
timezone = "Asia/Saigon"
default_model = "economy-model"
fallbacks = ["economy-model", "standard-model"]

[[router.windows]]
name = "peak-morning"
days = ["Mon", "Tue"]
start = "08:00"
end = "11:00"
model = "premium-model"

[[router.windows]]
name = "night"
start = "22:00"
end = "02:00"
model = "night-model"

[router.budget]
daily_cap_usd = 2.5

[tool_policy.profiles.careful]
allow = ["fs.*"]
deny = ["shell.*"]
requires = ["secret_store"]

[tool_policy.runtimes.local]
capabilities = ["secret_store", "mcp"]
"""

PRICES = """
version = "test-v1"

[prices.premium-model]
input_per_mtok = 3.0
output_per_mtok = 15.0
"""


def write(tmp_path, content: str, name: str = "agent-gate.toml"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_loads_router_windows_budget_and_policy(tmp_path):
    config = GateConfig.load(write(tmp_path, BASE))
    router = config.router
    assert router.timezone == "Asia/Saigon"
    assert router.default_model == "economy-model"
    assert router.fallbacks == ("economy-model", "standard-model")
    assert router.budget.daily_cap_usd == 2.5
    assert [w.name for w in router.windows] == ["peak-morning", "night"]
    assert router.windows[0].days == frozenset({0, 1})
    assert router.windows[0].start == time(8)
    assert config.tool_policy.profiles["careful"].allow == ("fs.*",)
    assert config.tool_policy.runtimes["local"].capabilities == frozenset({"secret_store", "mcp"})
    assert config.source == tmp_path / "agent-gate.toml"


def test_prices_are_loaded_next_to_the_config(tmp_path):
    write(tmp_path, BASE)
    write(tmp_path, PRICES, name="prices.toml")
    config = GateConfig.load(tmp_path / "agent-gate.toml")
    assert config.prices is not None
    assert config.prices.version == "test-v1"
    assert config.prices.cost("premium-model", 1_000_000, 0) == pytest.approx(3.0)
    assert config.prices.cost("premium-model", 0, 1_000_000) == pytest.approx(15.0)


def test_explicit_prices_path_wins(tmp_path):
    config_path = write(tmp_path, BASE)
    other = write(tmp_path, PRICES, name="elsewhere.toml")
    config = GateConfig.load(config_path, prices_path=other)
    assert config.prices is not None and config.prices.version == "test-v1"


def test_no_prices_file_means_no_price_book(tmp_path):
    config = GateConfig.load(write(tmp_path, BASE))
    assert config.prices is None


def test_missing_config_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        GateConfig.load(tmp_path / "nope.toml")


def test_invalid_toml_raises(tmp_path):
    with pytest.raises(ConfigError, match="invalid TOML"):
        GateConfig.load(write(tmp_path, "[router\nbad ="))


def test_window_without_model_raises(tmp_path):
    content = """
[router]
default_model = "economy-model"

[[router.windows]]
start = "08:00"
end = "09:00"
"""
    with pytest.raises(ConfigError, match="missing model"):
        GateConfig.load(write(tmp_path, content))


def test_invalid_time_raises(tmp_path):
    content = """
[router]
default_model = "economy-model"

[[router.windows]]
start = "8am"
end = "09:00"
model = "x"
"""
    with pytest.raises(ConfigError, match="HH:MM"):
        GateConfig.load(write(tmp_path, content))


def test_invalid_weekday_raises(tmp_path):
    content = """
[router]
default_model = "economy-model"

[[router.windows]]
days = ["Funday"]
start = "08:00"
end = "09:00"
model = "x"
"""
    with pytest.raises(ConfigError, match="unknown weekday"):
        GateConfig.load(write(tmp_path, content))


def test_router_needs_a_default_or_a_window(tmp_path):
    with pytest.raises(ConfigError, match="default_model"):
        GateConfig.load(write(tmp_path, "[router]\ntimezone = 'UTC'\n"))


def test_default_model_falls_back_to_first_window(tmp_path):
    content = """
[router]

[[router.windows]]
start = "08:00"
end = "09:00"
model = "premium-model"
"""
    config = GateConfig.load(write(tmp_path, content))
    assert config.router.default_model == "premium-model"


def test_window_days_default_to_every_day(tmp_path):
    content = """
[router]
default_model = "x"

[[router.windows]]
start = "08:00"
end = "09:00"
model = "x"
"""
    config = GateConfig.load(write(tmp_path, content))
    assert config.router.windows[0].days == frozenset(range(7))


def test_window_matches_inside_outside_and_boundaries():
    window = TimeWindow(name="peak", days=frozenset({0}), start=time(8), end=time(11), model="m")
    monday = datetime(2026, 12, 14, tzinfo=ZoneInfo("Asia/Saigon"))
    assert window.matches(monday.replace(hour=8))
    assert window.matches(monday.replace(hour=10, minute=59))
    assert not window.matches(monday.replace(hour=11))
    assert not window.matches(monday.replace(hour=7, minute=59))
    assert not window.matches(monday.replace(day=15, hour=9))  # Tuesday


def test_overnight_window_matches_both_sides():
    window = TimeWindow(
        name="night", days=frozenset(range(7)), start=time(22), end=time(2), model="m"
    )
    monday = datetime(2026, 12, 14, tzinfo=ZoneInfo("Asia/Saigon"))
    assert window.matches(monday.replace(hour=23))
    assert window.matches(monday.replace(hour=1))
    assert not window.matches(monday.replace(hour=12))


def test_unknown_model_is_free_but_marked_unknown():
    from agent_gate.config import Price, PriceBook

    book = PriceBook(version="v", prices={"m": Price("m", 1.0, 2.0)})
    assert book.cost("unknown", 1000, 1000) == 0.0
    assert book.snapshot("unknown")["known"] is False
    assert book.snapshot("m")["version"] == "v"


def test_load_prices_from_file(tmp_path):
    path = write(tmp_path, PRICES, name="prices.toml")
    book = load_prices(path)
    assert book.version == "test-v1"
    assert book.snapshot("premium-model")["input_per_mtok"] == 3.0
