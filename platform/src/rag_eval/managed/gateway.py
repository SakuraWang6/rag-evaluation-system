"""Per-RPC model authority. No service secret or provider key crosses the Worker boundary."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from rag_eval.worker.client import WorkerClient


class GatewayFailure(RuntimeError):
    def __init__(self, *, indeterminate: bool) -> None:
        self.code = "gateway_indeterminate" if indeterminate else "gateway_rejected"
        super().__init__(self.code)


_permit: ContextVar[tuple[str, str, str | None] | None] = ContextVar(
    "gateway_permit", default=None
)
_ROUTES = {"/v1/chat/completions", "/v1/embeddings", "/v1/rerank"}
_REJECTIONS = {
    "LOCAL_THROTTLE",
    "LOCAL_CONCURRENCY",
    "CIRCUIT_OPEN",
    "CONNECT_FAILED",
    "UPSTREAM_429",
    "UPSTREAM_502",
    "UPSTREAM_503",
    "UPSTREAM_REJECTED",
    "QUOTA_UNAVAILABLE",
    "DISPATCH_CANCELLED",
    "INVALID_TOKEN_OPTIONS",
    "EMBEDDING_DIMENSION_DRIFT",
}


def configure_gateway(
    client: WorkerClient, control_url: str, token: str | None, trace_id: str | None
) -> None:
    client.set_gateway(control_url.rstrip("/"), token, trace_id)


@contextmanager
def gateway_scope(headers: Mapping[str, str]) -> Iterator[None]:
    url = headers.get("x-gateway-url")
    permit = (
        (url, headers.get("x-gateway-token", ""), headers.get("x-trace-id"))
        if url
        else None
    )
    previous = _permit.set(permit)
    try:
        yield
    finally:
        _permit.reset(previous)


def managed_call() -> bool:
    # Missing RPC headers must never enable a direct provider fallback.
    return _permit.get() is not None or os.getenv("RAG_EVAL_MANAGED_WORKER") == "1"


def require_gateway_permit() -> None:
    permit = _permit.get()
    if permit is None or not permit[1]:
        raise GatewayFailure(indeterminate=False)


async def gateway_call(
    route: str, payload: dict[str, Any], *, provider: str | None = None
) -> dict[str, Any]:
    """One logical call. Java alone owns retries, model selection checks and metering."""
    require_gateway_permit()
    permit = _permit.get()
    if permit is None or route not in _ROUTES:
        raise GatewayFailure(indeterminate=False)
    url, token, trace_id = permit
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": uuid.uuid4().hex}
    if trace_id:
        headers["X-Trace-Id"] = trace_id
    if provider is not None:
        headers["X-Provider"] = provider
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            response = await client.post(url + route, headers=headers, json=payload)
            data = response.json()
    except (httpx.HTTPError, ValueError):
        raise GatewayFailure(indeterminate=True) from None
    if not isinstance(data, dict):
        raise GatewayFailure(indeterminate=True)
    if not response.is_success:
        # A generic error document or HTTP status is not evidence of non-execution.
        rejected = (
            data.get("indeterminate") is False and data.get("code") in _REJECTIONS
        )
        raise GatewayFailure(indeterminate=not rejected)
    return data
