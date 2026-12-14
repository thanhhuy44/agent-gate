"""OpenAI-compatible proxy: route, fall back, write the ledger.

``POST /v1/chat/completions`` accepts the usual OpenAI payload (plus optional
``agent`` and ``task_id`` fields), resolves a model with the router, tries the
fallback chain and records every attempt in the cost ledger.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request

from agent_gate import __version__
from agent_gate.config import GateConfig, PriceBook
from agent_gate.ledger import Ledger, LedgerEntry
from agent_gate.router import BudgetExceeded, RouteDecision, Router

Clock = Callable[[], datetime]


class UpstreamError(RuntimeError):
    """The upstream model endpoint answered with an error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


class AllModelsFailed(RuntimeError):
    """Every model in the route + fallback chain failed."""

    def __init__(self, tried: list[str], last_error: Exception | None) -> None:
        self.tried = tried
        self.last_error = last_error
        super().__init__(f"all models failed: {', '.join(tried) or '(none)'}")


class Upstream(Protocol):
    """Minimal model endpoint used by the proxy (mockable in tests)."""

    async def chat(self, payload: dict[str, Any], model: str) -> dict[str, Any]: ...


class HTTPUpstream:
    """Talk to any OpenAI-compatible ``/v1/chat/completions`` endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    async def chat(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        body = {**payload, "model": model}
        async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
            response = await client.post("/v1/chat/completions", json=body, headers=headers)
        if response.status_code >= 400:
            raise UpstreamError(
                f"upstream returned {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        return response.json()


class MockUpstream:
    """Deterministic offline upstream for tests and the demo."""

    def __init__(self, reply: str = "mock reply", fail_models: tuple[str, ...] = ()) -> None:
        self.reply = reply
        self.fail_models = set(fail_models)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        self.calls.append({"model": model, "payload": payload})
        if model in self.fail_models:
            raise UpstreamError(f"mock upstream refuses model {model}", status_code=503)
        return {
            "id": f"chatcmpl-mock-{len(self.calls)}",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": self.reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


def _now(clock: Clock | None) -> datetime:
    return (clock or (lambda: datetime.now(UTC)))()


def _price(
    prices: PriceBook | None, model: str, tokens_in: int, tokens_out: int
) -> tuple[float, dict[str, Any]]:
    if prices is None:
        return 0.0, {}
    return prices.cost(model, tokens_in, tokens_out), prices.snapshot(model)


async def complete_with_routing(
    agent: str,
    payload: dict[str, Any],
    router: Router,
    upstream: Upstream,
    ledger: Ledger,
    prices: PriceBook | None = None,
    clock: Clock | None = None,
    decision: RouteDecision | None = None,
    task_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one completion through the route + fallback chain.

    Returns ``(response, meta)``. Raises :class:`BudgetExceeded` or
    :class:`AllModelsFailed`.
    """
    route = decision or router.resolve(agent)
    tried: list[str] = []
    last_error: Exception | None = None
    for model in (route.model, *route.fallbacks):
        started = time.perf_counter()
        try:
            response = await upstream.chat(payload, model)
        except UpstreamError as exc:
            last_error = exc
            tried.append(model)
            ledger.record(
                LedgerEntry(
                    agent=agent,
                    model=model,
                    ts=_now(clock),
                    latency_ms=(time.perf_counter() - started) * 1000,
                    status="error",
                    task_id=task_id,
                )
            )
            continue
        latency_ms = (time.perf_counter() - started) * 1000
        usage = response.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        cost, snapshot = _price(prices, model, tokens_in, tokens_out)
        ledger.record(
            LedgerEntry(
                agent=agent,
                model=model,
                ts=_now(clock),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                price_snapshot=snapshot,
                cost_usd=cost,
                latency_ms=latency_ms,
                status="ok",
                task_id=task_id,
            )
        )
        meta = {
            "agent": agent,
            "model": model,
            "reason": route.reason,
            "window": route.window,
            "fallbacks_tried": tried,
        }
        response["agent_gate"] = meta
        return response, meta
    raise AllModelsFailed(tried, last_error)


def create_app(
    config: GateConfig,
    ledger: Ledger,
    router: Router | None = None,
    upstream: Upstream | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    """Build the FastAPI app; every collaborator is injectable for tests."""
    app = FastAPI(title="agent-gate", version=__version__)
    app.state.config = config
    app.state.ledger = ledger
    app.state.router = router or Router(
        config.router,
        clock=clock,
        spend=lambda agent, day: ledger.daily_spend(agent, day),
    )
    app.state.upstream = upstream or MockUpstream()
    app.state.clock = clock

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "agent-gate", "version": __version__}

    @app.get("/v1/ledger/summary")
    def ledger_summary() -> dict[str, Any]:
        return {
            "totals": ledger.totals(),
            "by_agent": ledger.summary("agent"),
            "tool_denials": ledger.tool_denials(),
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> dict[str, Any]:
        try:
            raw = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="body must be JSON") from exc
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        payload = dict(raw)
        agent = str(
            request.headers.get("x-agent-gate-agent") or payload.pop("agent", None) or "default"
        )
        task_id = payload.pop("task_id", None)
        try:
            response, _meta = await complete_with_routing(
                agent=agent,
                payload=payload,
                router=app.state.router,
                upstream=app.state.upstream,
                ledger=ledger,
                prices=config.prices,
                clock=clock,
                task_id=str(task_id) if task_id is not None else None,
            )
        except BudgetExceeded as exc:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": exc.reason,
                    "agent": exc.agent,
                    "cap_usd": exc.cap_usd,
                    "spent_usd": exc.spent_usd,
                    "day": exc.day.isoformat(),
                },
            ) from exc
        except AllModelsFailed as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "error": "all_models_failed",
                    "tried": exc.tried,
                    "last_error": str(exc.last_error) if exc.last_error else None,
                },
            ) from exc
        return response

    return app


def local_day(now: datetime, timezone_name: str) -> str:
    """Helper used by CLI reports: the local calendar day of ``now``."""
    return now.astimezone(ZoneInfo(timezone_name)).date().isoformat()
