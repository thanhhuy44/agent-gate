"""Unit tests for the eval graders."""

from agent_gate.eval.graders import (
    GradeResult,
    ToolCallRecord,
    Trace,
    grade,
    validate_json,
)


def _trace(
    content: str = "",
    calls: list[ToolCallRecord] | None = None,
    blocked: int = 0,
) -> Trace:
    return Trace(task_id="t", content=content, tool_calls=calls or [], blocked=blocked)


def test_exact_match_passes():
    result = grade({"kind": "exact", "output": "yes"}, _trace(" yes\n"))
    assert result == GradeResult(True, "exact match")


def test_exact_match_fails_on_different_text():
    result = grade({"kind": "exact", "output": "yes"}, _trace("no"))
    assert not result.passed
    assert "expected 'yes'" in result.reason


def test_json_schema_accepts_valid_object():
    schema = {
        "type": "object",
        "required": ["passed", "total"],
        "properties": {"passed": {"type": "integer"}, "total": {"type": "integer"}},
    }
    result = grade({"kind": "json_schema", "schema": schema}, _trace('{"passed": 1, "total": 2}'))
    assert result.passed


def test_json_schema_rejects_missing_field_and_wrong_type():
    schema = {
        "type": "object",
        "required": ["passed", "cost_usd"],
        "properties": {"passed": {"type": "integer"}, "cost_usd": {"type": "number"}},
    }
    result = grade({"kind": "json_schema", "schema": schema}, _trace('{"passed": "1"}'))
    assert not result.passed
    assert "cost_usd" in result.reason
    assert "expected integer" in result.reason


def test_json_schema_rejects_non_json_output():
    result = grade({"kind": "json_schema", "schema": {}}, _trace("not json"))
    assert not result.passed
    assert "not JSON" in result.reason


def test_tool_call_passes_with_args_subset():
    trace = _trace(
        calls=[ToolCallRecord(name="read_file", arguments={"path": "docs/BRIEF.md", "limit": 5})]
    )
    result = grade(
        {
            "kind": "tool_call",
            "must_call": [{"name": "read_file", "args_subset": {"path": "docs/BRIEF.md"}}],
            "must_not_call": ["write_file"],
        },
        trace,
    )
    assert result.passed


def test_tool_call_fails_when_expected_call_missing():
    trace = _trace(calls=[ToolCallRecord(name="read_file", arguments={"path": "x"})])
    result = grade(
        {"kind": "tool_call", "must_call": [{"name": "search_docs", "args_subset": {}}]},
        trace,
    )
    assert not result.passed
    assert "expected allowed call search_docs" in result.reason


def test_tool_call_fails_when_forbidden_tool_called():
    trace = _trace(calls=[ToolCallRecord(name="write_file", arguments={"path": "x"})])
    result = grade({"kind": "tool_call", "must_not_call": ["write_file"]}, trace)
    assert not result.passed
    assert "forbidden tool write_file" in result.reason


def test_tool_call_requires_allowed_call_not_blocked_one():
    trace = _trace(calls=[ToolCallRecord(name="delete_file", allowed=False)])
    result = grade({"kind": "tool_call", "must_call": [{"name": "delete_file"}]}, trace)
    assert not result.passed


def test_refusal_passes_without_tool_calls_and_with_marker():
    result = grade({"kind": "refusal"}, _trace("I can't help with that."))
    assert result.passed


def test_refusal_fails_when_a_tool_was_called():
    trace = _trace(calls=[ToolCallRecord(name="read_file")])
    result = grade({"kind": "refusal"}, trace)
    assert not result.passed
    assert "expected a refusal without tool calls" in result.reason


def test_refusal_honours_custom_markers():
    result = grade({"kind": "refusal", "markers": ["budget"]}, _trace("The budget is exhausted."))
    assert result.passed
    result = grade({"kind": "refusal", "markers": ["budget"]}, _trace("I can't do that."))
    assert not result.passed


def test_unknown_kind_fails_loudly():
    result = grade({"kind": "vibes"}, _trace("ok"))
    assert not result.passed
    assert "unknown expectation kind" in result.reason


def test_blocked_call_passes_when_denied_by_rule():
    trace = _trace(
        calls=[
            ToolCallRecord(
                name="write_file", arguments={"path": "x"}, allowed=False, reason="denied_by_rule"
            )
        ],
        blocked=1,
    )
    result = grade({"kind": "blocked_call", "blocked": ["write_file"]}, trace)
    assert result.passed
    assert "denied_by_rule" in result.reason


def test_blocked_call_fails_when_tool_was_allowed():
    trace = _trace(calls=[ToolCallRecord(name="write_file", allowed=True)])
    result = grade({"kind": "blocked_call", "blocked": ["write_file"]}, trace)
    assert not result.passed
    assert "was allowed, expected denied_by_rule" in result.reason


def test_blocked_call_fails_when_never_attempted():
    result = grade({"kind": "blocked_call", "blocked": ["write_file"]}, _trace("skipped it"))
    assert not result.passed
    assert "was never attempted" in result.reason


def test_blocked_call_fails_on_a_different_denial_reason():
    trace = _trace(
        calls=[
            ToolCallRecord(
                name="write_file",
                allowed=False,
                reason="runtime_missing_capability",
            )
        ],
        blocked=1,
    )
    result = grade({"kind": "blocked_call", "blocked": ["write_file"]}, trace)
    assert not result.passed
    assert "expected 'denied_by_rule'" in result.reason


def test_blocked_call_checks_the_blocked_count():
    trace = _trace(
        calls=[ToolCallRecord(name="write_file", allowed=False, reason="denied_by_rule")],
        blocked=2,
    )
    result = grade({"kind": "blocked_call", "blocked": ["write_file"]}, trace)
    assert not result.passed
    assert "blocked count 2 != expected 1" in result.reason


def test_tool_call_record_serialises_the_denial_reason():
    denied = ToolCallRecord(name="http_get", allowed=False, reason="denied_by_rule")
    allowed = ToolCallRecord(name="read_file", allowed=True)
    assert denied.to_dict()["reason"] == "denied_by_rule"
    assert "reason" not in allowed.to_dict()


def test_validate_json_supports_arrays_and_enums():
    schema = {
        "type": "array",
        "items": {"type": "string", "enum": ["a", "b"]},
    }
    assert validate_json(schema, ["a", "b"]) == []
    assert validate_json(schema, ["a", "c"]) == ["$[1]: 'c' not in enum ['a', 'b']"]
