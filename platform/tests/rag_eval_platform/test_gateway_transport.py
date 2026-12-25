"""Managed transport must neither retry a call nor fall back to a direct provider."""

import asyncio

import httpx
import pytest

from rag_eval.adapters.generation import post_model
from rag_eval.managed.gateway import GatewayFailure, gateway_scope, managed_call


@pytest.mark.asyncio
async def test_gateway_permit_is_local_to_the_worker_rpc(monkeypatch):
    calls = {}

    async def send(self, url, *, headers, json):
        await asyncio.sleep(0)
        calls[json["model"]] = (url, headers)
        return httpx.Response(200, json={"model": json["model"]})

    monkeypatch.setattr(httpx.AsyncClient, "post", send)

    async def invoke(model, route):
        permit = {"x-gateway-url": "https://gateway", "x-gateway-token": model}
        permit["x-trace-id"] = traces[model]
        with gateway_scope(permit):
            await asyncio.sleep(0)
            return await post_model(
                "https://provider", route, {"model": model}, "secret"
            )

    traces = {"chat": "tr_aaaa", "embed": "tr_bbbb", "rank": "tr_cccc"}
    routes = {"chat": "/chat/completions", "embed": "/embeddings", "rank": "/rerank"}
    await asyncio.gather(*(invoke(model, route) for model, route in routes.items()))
    assert not managed_call()
    assert len({headers["Idempotency-Key"] for _, headers in calls.values()}) == 3
    for model, route in routes.items():
        url, headers = calls[model]
        assert url == "https://gateway/v1" + route
        assert headers["Authorization"] == "Bearer " + model
        assert headers["X-Trace-Id"] == traces[model]


@pytest.mark.asyncio
async def test_missing_permit_and_uncertain_gateway_reply_never_replay(monkeypatch):
    sends = []

    async def send(self, url, **kwargs):
        sends.append(url)
        return httpx.Response(
            502, json={"code": "INDETERMINATE", "indeterminate": True}
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    headers = {"x-gateway-url": "https://gateway"}
    with (
        gateway_scope(headers),
        pytest.raises(GatewayFailure, match="gateway_rejected"),
    ):
        await post_model("https://provider", "/embeddings", {}, "secret")
    assert not sends
    headers["x-gateway-token"] = "scoped"
    with (
        gateway_scope(headers),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        await post_model("https://provider", "/embeddings", {}, "secret")
    assert sends == ["https://gateway/v1/embeddings"]
    assert not managed_call()
    monkeypatch.setenv("RAG_EVAL_MANAGED_WORKER", "1")
    with pytest.raises(GatewayFailure, match="gateway_rejected"):
        await post_model("https://provider", "/embeddings", {}, "secret")
    assert sends == ["https://gateway/v1/embeddings"]
