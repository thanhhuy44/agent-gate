"""Tests for the minimal OpenAI-compatible provider client."""

from __future__ import annotations

import socket

import pytest

from agent_gate.config import Price, PriceBook
from agent_gate.providers import (
    OpenAICompatibleProvider,
    ProviderConfig,
    ProviderConfigError,
    ProviderError,
)
from fake_openai_server import FakeOpenAIServer

PRICES = PriceBook(
    version="test",
    prices={
        "model-a": Price("model-a", 1.0, 2.0),
        "model-b": Price("model-b", 3.0, 6.0),
    },
)


def config(base_url: str, model: str = "model-a", key: str = "sk-test") -> ProviderConfig:
    return ProviderConfig(base_url=base_url, model=model, api_key=key, retry_backoff=0.0)


def test_parses_text_usage_and_cost():
    with (
        FakeOpenAIServer() as server,
        OpenAICompatibleProvider(config(server.base_url), prices=PRICES) as client,
    ):
        result = client.complete("hello", tools=["read_file"])
    assert result.text == "fake answer"
    assert result.tokens_in == 100
    assert result.tokens_out == 50
    assert result.cost_usd == pytest.approx(100 * 1.0 / 1e6 + 50 * 2.0 / 1e6)
    assert result.attempts == 1
    request = server.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["authorization"] == "Bearer sk-test"
    assert request["body"]["model"] == "model-a"
    assert request["body"]["tools"][0]["function"]["name"] == "read_file"


def test_parses_tool_calls_with_json_arguments():
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path": "agent-gate.toml"}',
                            },
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    with (
        FakeOpenAIServer(response=response) as server,
        OpenAICompatibleProvider(config(server.base_url), prices=PRICES) as client,
    ):
        result = client.complete("read it")
    assert result.text == ""
    assert result.tool_calls == [
        {"name": "read_file", "arguments": {"path": "agent-gate.toml"}}
    ]


def test_malformed_tool_arguments_are_kept_raw():
    response = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": "not json"}}
                    ]
                }
            }
        ]
    }
    with (
        FakeOpenAIServer(response=response) as server,
        OpenAICompatibleProvider(config(server.base_url)) as client,
    ):
        result = client.complete("x")
    assert result.tool_calls[0]["arguments"] == {"_raw": "not json"}


def test_retries_once_on_429_then_succeeds():
    with (
        FakeOpenAIServer(failures=[429]) as server,
        OpenAICompatibleProvider(config(server.base_url), prices=PRICES) as client,
    ):
        result = client.complete("hello")
    assert result.attempts == 2
    assert len(server.requests) == 2


def test_two_500s_raise_after_one_retry():
    with (
        FakeOpenAIServer(failures=[500, 500]) as server,
        OpenAICompatibleProvider(config(server.base_url)) as client,
        pytest.raises(ProviderError) as raised,
    ):
        client.complete("hello")
    assert raised.value.status_code == 500
    assert raised.value.attempts == 2
    assert len(server.requests) == 2


def test_client_errors_are_not_retried():
    with (
        FakeOpenAIServer(failures=[400]) as server,
        OpenAICompatibleProvider(config(server.base_url)) as client,
        pytest.raises(ProviderError) as raised,
    ):
        client.complete("hello")
    assert raised.value.attempts == 1
    assert len(server.requests) == 1


def test_key_is_never_in_the_error_message():
    secret = "sk-super-secret-value"
    with (
        FakeOpenAIServer(failures=[500, 500]) as server,
        OpenAICompatibleProvider(config(server.base_url, key=secret)) as client,
        pytest.raises(ProviderError) as raised,
    ):
        client.complete("hello")
    assert secret not in str(raised.value)
    assert "Bearer" not in str(raised.value)


def test_transport_error_becomes_provider_error():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cfg = ProviderConfig(
        base_url=f"http://127.0.0.1:{port}/v1", model="model-a", timeout=0.5
    )
    with (
        OpenAICompatibleProvider(cfg) as client,
        pytest.raises(ProviderError, match="transport error"),
    ):
        client.complete("hello")


def test_non_json_body_is_a_provider_error():
    with (
        FakeOpenAIServer(raw_body=b"<html>nope</html>") as server,
        OpenAICompatibleProvider(config(server.base_url)) as client,
        pytest.raises(ProviderError, match="non-JSON"),
    ):
        client.complete("hello")


def test_empty_choices_is_a_provider_error():
    with (
        FakeOpenAIServer(responder=lambda body: {"choices": []}) as server,
        OpenAICompatibleProvider(config(server.base_url)) as client,
        pytest.raises(ProviderError, match="no choices"),
    ):
        client.complete("hello")


def test_from_env_reads_all_values():
    env = {
        "AGENT_GATE_BASE_URL": "https://example.test/v1",
        "AGENT_GATE_MODEL": "env-model",
        "AGENT_GATE_API_KEY": "env-key",
    }
    cfg = ProviderConfig.from_env(env=env)
    assert cfg.base_url == "https://example.test/v1"
    assert cfg.model == "env-model"
    assert cfg.api_key == "env-key"
    assert cfg.timeout == 30.0
    assert "env-key" not in repr(cfg)


def test_cli_model_overrides_the_env_model():
    env = {
        "AGENT_GATE_BASE_URL": "https://example.test/v1",
        "AGENT_GATE_MODEL": "env-model",
        "AGENT_GATE_API_KEY": "env-key",
    }
    assert ProviderConfig.from_env(model="cli-model", env=env).model == "cli-model"


def test_from_env_requires_base_url():
    with pytest.raises(ProviderConfigError, match="AGENT_GATE_BASE_URL"):
        ProviderConfig.from_env(env={"AGENT_GATE_MODEL": "m"}, require_key=True)


def test_from_env_requires_a_model():
    with pytest.raises(ProviderConfigError, match="AGENT_GATE_MODEL"):
        ProviderConfig.from_env(env={"AGENT_GATE_BASE_URL": "https://x/v1"})


def test_from_env_requires_a_key_when_asked():
    with pytest.raises(ProviderConfigError, match="AGENT_GATE_API_KEY"):
        ProviderConfig.from_env(
            env={"AGENT_GATE_BASE_URL": "https://x/v1", "AGENT_GATE_MODEL": "m"},
            require_key=True,
        )
