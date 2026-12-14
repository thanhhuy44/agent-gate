"""Minimal OpenAI-compatible provider client used by the live bench.

Configuration comes from the environment only, so keys never land in a config
file or a commit:

- ``AGENT_GATE_BASE_URL`` -- API root including the version, e.g.
  ``https://api.openai.com/v1`` (the client posts to ``<base_url>/chat/completions``);
- ``AGENT_GATE_MODEL`` -- default model when the caller does not pass one;
- ``AGENT_GATE_API_KEY`` -- bearer token, never logged or serialised.

The client retries exactly once on HTTP 429/5xx and turns every failure into a
:class:`ProviderError` with no credentials in the message.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from agent_gate.config import PriceBook

DEFAULT_TIMEOUT_SECONDS = 30.0
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_HTTP_ERROR_BODY_LIMIT = 300


class ProviderConfigError(ValueError):
    """Missing or invalid provider configuration (no network involved)."""


class ProviderError(RuntimeError):
    """The OpenAI-compatible endpoint failed or returned an unusable body."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        attempts: int = 1,
    ) -> None:
        self.status_code = status_code
        self.attempts = attempts
        super().__init__(message)


@dataclass(frozen=True)
class ProviderConfig:
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = 1
    retry_backoff: float = 0.5

    @classmethod
    def from_env(
        cls,
        model: str | None = None,
        env: Mapping[str, str] | None = None,
        require_key: bool = False,
    ) -> ProviderConfig:
        """Build a config from environment variables.

        Raises :class:`ProviderConfigError` with a readable message when a
        required value is missing; callers can exit 2 before any network call.
        """
        values = os.environ if env is None else env
        base_url = (values.get("AGENT_GATE_BASE_URL") or "").strip()
        if not base_url:
            raise ProviderConfigError(
                "AGENT_GATE_BASE_URL is not set (example: https://api.openai.com/v1)"
            )
        resolved_model = (model or values.get("AGENT_GATE_MODEL") or "").strip()
        if not resolved_model:
            raise ProviderConfigError("no model configured: pass --model or set AGENT_GATE_MODEL")
        api_key = (values.get("AGENT_GATE_API_KEY") or "").strip() or None
        if require_key and api_key is None:
            raise ProviderConfigError(
                "AGENT_GATE_API_KEY is not set; the bench refuses to call the network without a key"
            )
        return cls(base_url=base_url, model=resolved_model, api_key=api_key)


@dataclass(frozen=True)
class ProviderResult:
    """One parsed completion."""

    model: str
    text: str
    tool_calls: list[dict[str, Any]]
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float
    attempts: int = 1


def _parse_tool_call(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"name": "", "arguments": {}}
    function = raw.get("function") or {}
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {"_raw": arguments}
    if not isinstance(arguments, dict):
        arguments = {"_value": arguments}
    return {"name": str(function.get("name", "")), "arguments": arguments}


def _tool_spec(name: str) -> dict[str, Any]:
    """Name-only tool definition; the suite carries no JSON schemas in v0.1."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": name,
            "parameters": {"type": "object", "properties": {}},
        },
    }


class OpenAICompatibleProvider:
    """Synchronous client for ``POST <base_url>/chat/completions``."""

    def __init__(
        self,
        config: ProviderConfig,
        prices: PriceBook | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.prices = prices
        self._client = httpx.Client(timeout=config.timeout, transport=transport)
        self._sleep = sleep or time.sleep

    @property
    def endpoint(self) -> str:
        return f"{self.config.base_url.rstrip('/')}/chat/completions"

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenAICompatibleProvider:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def complete(
        self,
        prompt: str,
        tools: list[str] | None = None,
        model: str | None = None,
    ) -> ProviderResult:
        """Send one completion request and parse text, tool calls and usage."""
        requested_model = model or self.config.model
        payload: dict[str, Any] = {
            "model": requested_model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if tools:
            payload["tools"] = [_tool_spec(name) for name in tools]
            payload["tool_choice"] = "auto"
        headers = {"content-type": "application/json"}
        if self.config.api_key:
            headers["authorization"] = f"Bearer {self.config.api_key}"

        started = time.perf_counter()
        last_error: ProviderError | None = None
        for attempt in range(1, self.config.max_retries + 2):
            try:
                response = self._client.post(self.endpoint, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                raise ProviderError(
                    f"transport error calling {self.endpoint}: {type(exc).__name__}",
                    attempts=attempt,
                ) from exc

            if response.status_code in RETRY_STATUSES and attempt <= self.config.max_retries:
                last_error = ProviderError(
                    f"upstream {response.status_code}: {response.text[:_HTTP_ERROR_BODY_LIMIT]}",
                    status_code=response.status_code,
                    attempts=attempt,
                )
                if self.config.retry_backoff > 0:
                    self._sleep(self.config.retry_backoff * attempt)
                continue

            if response.status_code >= 400:
                raise ProviderError(
                    f"upstream {response.status_code}: {response.text[:_HTTP_ERROR_BODY_LIMIT]}",
                    status_code=response.status_code,
                    attempts=attempt,
                )

            return self._parse(response, requested_model, started, attempt)

        assert last_error is not None
        raise last_error

    def _parse(
        self,
        response: httpx.Response,
        model: str,
        started: float,
        attempts: int,
    ) -> ProviderResult:
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderError("upstream returned a non-JSON body", attempts=attempts) from exc
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ProviderError("upstream response has no choices", attempts=attempts)
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        cost = self.prices.cost(model, tokens_in, tokens_out) if self.prices else 0.0
        tool_calls = [_parse_tool_call(raw) for raw in (message.get("tool_calls") or [])]
        return ProviderResult(
            model=model,
            text=str(message.get("content") or ""),
            tool_calls=tool_calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
            latency_ms=(time.perf_counter() - started) * 1000,
            attempts=attempts,
        )
