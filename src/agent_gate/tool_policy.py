"""Per-agent tool allowlists and runtime capability checks.

The interesting failure mode this encodes: a profile says it needs
``secret_store``, the runtime moved the agent somewhere that does not advertise
it, and every tool then has to fail with ``runtime_missing_capability`` instead
of silently losing secrets.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fnmatch import fnmatchcase

from agent_gate.config import ToolPolicyConfig
from agent_gate.ledger import Ledger

Clock = Callable[[], datetime]

# Machine-readable reason codes.
ALLOWED = "allowed"
DENIED_BY_RULE = "denied_by_rule"
NOT_ALLOWLISTED = "not_allowlisted"
RUNTIME_MISSING_CAPABILITY = "runtime_missing_capability"
UNKNOWN_PROFILE = "unknown_profile"
UNKNOWN_RUNTIME = "unknown_runtime"


@dataclass(frozen=True)
class PolicyDecision:
    """Allow/deny plus everything a trace needs to explain it."""

    allowed: bool
    reason: str
    profile: str | None = None
    runtime: str | None = None
    matched: str | None = None
    missing_capabilities: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "profile": self.profile,
            "runtime": self.runtime,
            "matched": self.matched,
            "missing_capabilities": list(self.missing_capabilities),
        }


def _matches(tool: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        if fnmatchcase(tool, pattern):
            return pattern
    return None


@dataclass
class ToolPolicy:
    """Check tool calls against the configured profiles.

    When a ledger is attached, every checked call is written to ``tool_events``
    (decision + reason), which is what makes denials auditable later.
    """

    config: ToolPolicyConfig
    ledger: Ledger | None = None
    clock: Clock | None = field(default=None)

    def check(
        self,
        agent: str,
        tool: str,
        runtime: str | None = None,
        task_id: str | None = None,
        log: bool = True,
    ) -> PolicyDecision:
        decision = self._decide(agent, tool, runtime)
        if log and self.ledger is not None:
            moment = (self.clock or (lambda: datetime.now(UTC)))()
            self.ledger.record_tool_event(
                agent=agent,
                tool=tool,
                decision="allow" if decision.allowed else "deny",
                reason=decision.reason,
                runtime=runtime,
                task_id=task_id,
                ts=moment,
            )
        return decision

    def _decide(self, agent: str, tool: str, runtime: str | None) -> PolicyDecision:
        profile = self.config.profiles.get(agent)
        if profile is None:
            return PolicyDecision(
                allowed=False,
                reason=UNKNOWN_PROFILE,
                profile=None,
                runtime=runtime,
            )

        runtime_profile = None
        if runtime is not None:
            runtime_profile = self.config.runtimes.get(runtime)
            if runtime_profile is None:
                return PolicyDecision(
                    allowed=False,
                    reason=UNKNOWN_RUNTIME,
                    profile=profile.name,
                    runtime=runtime,
                )

        if profile.requires:
            capabilities = runtime_profile.capabilities if runtime_profile else frozenset()
            missing = tuple(sorted(set(profile.requires) - capabilities))
            if missing:
                return PolicyDecision(
                    allowed=False,
                    reason=RUNTIME_MISSING_CAPABILITY,
                    profile=profile.name,
                    runtime=runtime,
                    missing_capabilities=missing,
                )

        denied = _matches(tool, profile.deny)
        if denied is not None:
            return PolicyDecision(
                allowed=False,
                reason=DENIED_BY_RULE,
                profile=profile.name,
                runtime=runtime,
                matched=denied,
            )

        allowed = _matches(tool, profile.allow)
        if allowed is not None:
            return PolicyDecision(
                allowed=True,
                reason=ALLOWED,
                profile=profile.name,
                runtime=runtime,
                matched=allowed,
            )

        return PolicyDecision(
            allowed=False,
            reason=NOT_ALLOWLISTED,
            profile=profile.name,
            runtime=runtime,
        )
