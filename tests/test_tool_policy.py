"""Tests for per-agent tool allowlists and capability checks."""

from __future__ import annotations

import json

from agent_gate.config import RuntimeProfile, ToolPolicyConfig, ToolProfile
from agent_gate.ledger import Ledger
from agent_gate.tool_policy import (
    ALLOWED,
    DENIED_BY_RULE,
    NOT_ALLOWLISTED,
    RUNTIME_MISSING_CAPABILITY,
    UNKNOWN_PROFILE,
    UNKNOWN_RUNTIME,
    ToolPolicy,
)


def config() -> ToolPolicyConfig:
    return ToolPolicyConfig(
        profiles={
            "careful": ToolProfile(
                name="careful",
                allow=("fs.read", "browser.*", "shell.git"),
                deny=("shell.*", "fs.write"),
                requires=("secret_store", "browser"),
            ),
            "simple": ToolProfile(name="simple", allow=("fs.*",)),
        },
        runtimes={
            "full": RuntimeProfile("full", frozenset({"secret_store", "browser", "mcp"})),
            "partial": RuntimeProfile("partial", frozenset({"secret_store"})),
            "bare": RuntimeProfile("bare", frozenset()),
        },
    )


def test_allowlisted_tool_is_allowed_by_glob():
    decision = ToolPolicy(config()).check("careful", "browser.open", "full")
    assert decision.allowed
    assert decision.reason == ALLOWED
    assert decision.matched == "browser.*"


def test_deny_wins_over_allow():
    decision = ToolPolicy(config()).check("careful", "shell.git", "full")
    assert not decision.allowed
    assert decision.reason == DENIED_BY_RULE
    assert decision.matched == "shell.*"


def test_tool_outside_allowlist_is_denied():
    decision = ToolPolicy(config()).check("careful", "net.fetch", "full")
    assert not decision.allowed
    assert decision.reason == NOT_ALLOWLISTED


def test_unknown_profile_is_denied():
    decision = ToolPolicy(config()).check("ghost", "fs.read", "full")
    assert not decision.allowed
    assert decision.reason == UNKNOWN_PROFILE
    assert decision.profile is None


def test_missing_runtime_capability_is_reported():
    decision = ToolPolicy(config()).check("careful", "fs.read", "partial")
    assert not decision.allowed
    assert decision.reason == RUNTIME_MISSING_CAPABILITY
    assert decision.missing_capabilities == ("browser",)


def test_bare_runtime_misses_every_required_capability():
    decision = ToolPolicy(config()).check("careful", "fs.read", "bare")
    assert decision.missing_capabilities == ("browser", "secret_store")


def test_no_runtime_means_capabilities_cannot_be_proven():
    decision = ToolPolicy(config()).check("careful", "fs.read")
    assert not decision.allowed
    assert decision.reason == RUNTIME_MISSING_CAPABILITY
    assert decision.missing_capabilities == ("browser", "secret_store")


def test_profile_without_requirements_needs_no_runtime():
    decision = ToolPolicy(config()).check("simple", "fs.read")
    assert decision.allowed


def test_unknown_runtime_is_denied():
    decision = ToolPolicy(config()).check("careful", "fs.read", "toaster")
    assert not decision.allowed
    assert decision.reason == UNKNOWN_RUNTIME


def test_denials_are_logged_to_the_ledger():
    ledger = Ledger()
    policy = ToolPolicy(config(), ledger=ledger)
    policy.check("careful", "shell.rm", "full", task_id="t1")
    row = next(ledger.iter_tool_events())
    assert row["decision"] == "deny"
    assert row["reason"] == DENIED_BY_RULE
    assert row["runtime"] == "full"
    assert row["task_id"] == "t1"
    ledger.close()


def test_log_false_skips_the_ledger():
    ledger = Ledger()
    ToolPolicy(config(), ledger=ledger).check("careful", "shell.rm", "full", log=False)
    assert ledger.totals()["blocked_tool_calls"] == 0
    ledger.close()


def test_decision_serialises_to_json():
    decision = ToolPolicy(config()).check("careful", "fs.read", "partial")
    data = json.loads(json.dumps(decision.as_dict()))
    assert data["reason"] == RUNTIME_MISSING_CAPABILITY
    assert data["missing_capabilities"] == ["browser"]
