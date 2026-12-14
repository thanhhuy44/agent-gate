"""Tests for the offline demo."""

from __future__ import annotations

from agent_gate.demo import demo_config, run_demo


def test_demo_config_is_self_consistent():
    config = demo_config()
    assert config.prices is not None
    assert set(config.prices.prices) == {"economy-model", "standard-model", "premium-model"}
    assert "careful" in config.tool_policy.profiles
    assert set(config.tool_policy.runtimes) == {"full", "bare"}


def test_demo_runs_end_to_end():
    lines: list[str] = []
    assert run_demo(out=lines.append) == 0
    text = "\n".join(lines)
    assert "demo complete" in text
    assert "[1/5]" in text
    assert "[4/5]" in text
    # MCP section really spawned the demo server and filtered the tool list.
    assert "runtime=full tools/list -> ['fs.read', 'browser.open', 'secret.get']" in text
    assert "runtime=bare tools/list -> [] (all filtered)" in text
    # Proxy section routed to the peak model and wrote the ledger.
    assert "model=premium-model" in text
