"""Price-window model router.

``Router.resolve(agent, now)`` picks a model from the configured windows and
returns a :class:`RouteDecision` carrying the model, a machine-readable reason,
the ordered fallback chain and the matched window name. The clock is injectable
so tests never depend on the wall clock.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_gate.config import ConfigError, RouterConfig

Clock = Callable[[], datetime]
SpendLookup = Callable[[str, date], float]


@dataclass(frozen=True)
class RouteDecision:
    """The outcome of routing one request."""

    model: str
    reason: str
    fallbacks: tuple[str, ...] = ()
    window: str | None = None


class BudgetExceeded(RuntimeError):
    """Raised when an agent's daily spend cap is already exhausted."""

    reason = "budget_exhausted"

    def __init__(self, agent: str, cap_usd: float, spent_usd: float, day: date) -> None:
        self.agent = agent
        self.cap_usd = cap_usd
        self.spent_usd = spent_usd
        self.day = day
        super().__init__(
            f"agent {agent!r} spent ${spent_usd:.4f} of its ${cap_usd:.2f} cap on {day.isoformat()}"
        )


class Router:
    """Resolve which model an agent should use right now."""

    def __init__(
        self,
        config: RouterConfig,
        clock: Clock | None = None,
        spend: SpendLookup | None = None,
    ) -> None:
        self.config = config
        self._clock = clock or (lambda: datetime.now(UTC))
        self._spend = spend
        try:
            self._zone = ZoneInfo(config.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"router.timezone: unknown timezone {config.timezone!r}") from exc

    def resolve(self, agent: str, now: datetime | None = None) -> RouteDecision:
        """Route ``agent`` at ``now`` (defaults to the injected clock).

        Naive datetimes are interpreted as UTC. Raises :class:`BudgetExceeded`
        when a daily cap is configured and the agent's spend already reached it.
        """
        moment = now if now is not None else self._clock()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        local = moment.astimezone(self._zone)

        self._check_budget(agent, local)

        for window in self.config.windows:
            if window.matches(local):
                return RouteDecision(
                    model=window.model,
                    reason=f"window:{window.name}",
                    fallbacks=self._fallbacks_for(window.model),
                    window=window.name,
                )
        return RouteDecision(
            model=self.config.default_model,
            reason="default:outside-window",
            fallbacks=self._fallbacks_for(self.config.default_model),
            window=None,
        )

    def _check_budget(self, agent: str, local: datetime) -> None:
        cap = self.config.budget.daily_cap_usd
        if cap is None or self._spend is None:
            return
        spent = self._spend(agent, local.date())
        if spent >= cap:
            raise BudgetExceeded(agent, cap, spent, local.date())

    def _fallbacks_for(self, model: str) -> tuple[str, ...]:
        return tuple(candidate for candidate in self.config.fallbacks if candidate != model)
