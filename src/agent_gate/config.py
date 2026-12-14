"""Configuration loading for agent-gate.

Everything is read from TOML so a deployment can change routing, prices and
tool policy without touching code:

- ``agent-gate.toml`` -- router windows/fallbacks/budget and tool policy profiles;
- ``prices.toml`` -- versioned model prices used for the cost ledger.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Any

_WEEKDAYS = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


class ConfigError(ValueError):
    """Raised when a TOML config file is missing or malformed."""


def _as_list(value: Any, *, where: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    raise ConfigError(f"{where}: expected a list, got {type(value).__name__}")


def _parse_time(value: Any, *, where: str) -> time:
    if not isinstance(value, str) or ":" not in value:
        raise ConfigError(f"{where}: expected an 'HH:MM' string, got {value!r}")
    try:
        hours, minutes = value.split(":", 1)
        return time(int(hours), int(minutes))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where}: invalid time {value!r}") from exc


def _parse_days(value: Any, *, where: str) -> frozenset[int]:
    raw = _as_list(value, where=where)
    if not raw:
        return frozenset(range(7))
    days: set[int] = set()
    for item in raw:
        key = str(item).strip().lower()[:3]
        if key not in _WEEKDAYS:
            raise ConfigError(f"{where}: unknown weekday {item!r}")
        days.add(_WEEKDAYS[key])
    return frozenset(days)


@dataclass(frozen=True)
class TimeWindow:
    """A named price window, e.g. weekday peak hours."""

    name: str
    days: frozenset[int]
    start: time
    end: time
    model: str
    reason: str = ""

    def matches(self, local_now: datetime) -> bool:
        """True when ``local_now`` (already in the configured timezone) is inside."""
        if local_now.weekday() not in self.days:
            return False
        current = local_now.time().replace(tzinfo=None)
        if self.start <= self.end:
            return self.start <= current < self.end
        # Overnight window, e.g. 22:00-02:00.
        return current >= self.start or current < self.end


@dataclass(frozen=True)
class BudgetConfig:
    """Optional per-agent daily spend cap in USD."""

    daily_cap_usd: float | None = None


@dataclass
class RouterConfig:
    timezone: str = "UTC"
    default_model: str = ""
    fallbacks: tuple[str, ...] = ()
    windows: tuple[TimeWindow, ...] = ()
    budget: BudgetConfig = field(default_factory=BudgetConfig)


@dataclass(frozen=True)
class ToolProfile:
    """Allow/deny rules plus required runtime capabilities for one agent."""

    name: str
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuntimeProfile:
    """Capabilities a runtime (host, sandbox, MCP client) actually advertises."""

    name: str
    capabilities: frozenset[str] = frozenset()


@dataclass
class ToolPolicyConfig:
    profiles: dict[str, ToolProfile] = field(default_factory=dict)
    runtimes: dict[str, RuntimeProfile] = field(default_factory=dict)


@dataclass(frozen=True)
class Price:
    model: str
    input_per_mtok: float
    output_per_mtok: float


@dataclass
class PriceBook:
    """Versioned price list; the version is stored in every ledger row."""

    version: str
    prices: dict[str, Price]

    def cost(self, model: str, tokens_in: int, tokens_out: int) -> float:
        price = self.prices.get(model)
        if price is None:
            return 0.0
        return (
            tokens_in / 1_000_000 * price.input_per_mtok
            + tokens_out / 1_000_000 * price.output_per_mtok
        )

    def snapshot(self, model: str) -> dict[str, Any]:
        price = self.prices.get(model)
        if price is None:
            return {"version": self.version, "model": model, "known": False}
        return {
            "version": self.version,
            "model": model,
            "input_per_mtok": price.input_per_mtok,
            "output_per_mtok": price.output_per_mtok,
        }


@dataclass
class GateConfig:
    """The whole ``agent-gate.toml`` document."""

    router: RouterConfig
    tool_policy: ToolPolicyConfig
    prices: PriceBook | None = None
    source: Path | None = None

    @classmethod
    def load(cls, path: str | Path, prices_path: str | Path | None = None) -> GateConfig:
        config_path = Path(path)
        data = _read_toml(config_path)
        router = _parse_router(data.get("router") or {})
        policy = _parse_tool_policy(data.get("tool_policy") or {})

        price_file: Path | None = None
        if prices_path is not None:
            price_file = Path(prices_path)
        else:
            candidate = config_path.parent / "prices.toml"
            if candidate.is_file():
                price_file = candidate
        prices = load_prices(price_file) if price_file is not None else None
        return cls(router=router, tool_policy=policy, prices=prices, source=config_path)


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc


def _parse_router(raw: dict[str, Any]) -> RouterConfig:
    windows = tuple(
        _parse_window(item, index)
        for index, item in enumerate(_as_list(raw.get("windows"), where="router.windows"))
    )
    default_model = raw.get("default_model")
    if not default_model and not windows:
        raise ConfigError("router: set default_model or at least one window")
    fallbacks = tuple(
        str(item) for item in _as_list(raw.get("fallbacks"), where="router.fallbacks")
    )
    budget_raw = raw.get("budget") or {}
    cap = budget_raw.get("daily_cap_usd")
    budget = BudgetConfig(daily_cap_usd=float(cap) if cap is not None else None)
    return RouterConfig(
        timezone=str(raw.get("timezone", "UTC")),
        default_model=str(default_model or windows[0].model),
        fallbacks=fallbacks,
        windows=windows,
        budget=budget,
    )


def _parse_window(raw: Any, index: int) -> TimeWindow:
    if not isinstance(raw, dict):
        raise ConfigError(f"router.windows[{index}]: expected a table")
    where = f"router.windows[{index}]"
    model = raw.get("model")
    if not model:
        raise ConfigError(f"{where}: missing model")
    return TimeWindow(
        name=str(raw.get("name", f"window-{index}")),
        days=_parse_days(raw.get("days"), where=f"{where}.days"),
        start=_parse_time(raw.get("start"), where=f"{where}.start"),
        end=_parse_time(raw.get("end"), where=f"{where}.end"),
        model=str(model),
        reason=str(raw.get("reason", "")),
    )


def _parse_tool_policy(raw: dict[str, Any]) -> ToolPolicyConfig:
    profiles: dict[str, ToolProfile] = {}
    for name, item in (raw.get("profiles") or {}).items():
        item = item or {}
        profiles[name] = ToolProfile(
            name=name,
            allow=tuple(
                str(x)
                for x in _as_list(item.get("allow"), where=f"tool_policy.profiles.{name}.allow")
            ),
            deny=tuple(
                str(x)
                for x in _as_list(item.get("deny"), where=f"tool_policy.profiles.{name}.deny")
            ),
            requires=tuple(
                str(x)
                for x in _as_list(
                    item.get("requires"), where=f"tool_policy.profiles.{name}.requires"
                )
            ),
        )
    runtimes: dict[str, RuntimeProfile] = {}
    for name, item in (raw.get("runtimes") or {}).items():
        item = item or {}
        runtimes[name] = RuntimeProfile(
            name=name,
            capabilities=frozenset(
                str(x)
                for x in _as_list(
                    item.get("capabilities"), where=f"tool_policy.runtimes.{name}.capabilities"
                )
            ),
        )
    return ToolPolicyConfig(profiles=profiles, runtimes=runtimes)


def load_prices(path: str | Path) -> PriceBook:
    data = _read_toml(Path(path))
    version = str(data.get("version", "unversioned"))
    prices: dict[str, Price] = {}
    for model, item in (data.get("prices") or {}).items():
        item = item or {}
        prices[model] = Price(
            model=model,
            input_per_mtok=float(item.get("input_per_mtok", 0.0)),
            output_per_mtok=float(item.get("output_per_mtok", 0.0)),
        )
    return PriceBook(version=version, prices=prices)
