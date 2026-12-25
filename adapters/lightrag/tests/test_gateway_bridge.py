"""Exercise the native loopback bridge with a synthetic control plane."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import test_lightrag_modes as modes
from aiohttp import web
from aiohttp.test_utils import TestServer
from rag_eval.managed.gateway import GatewayFailure, gateway_scope
from rag_eval.review_policy import can_review_answer, support_unavailable_reason
from rag_eval.runs.plans import digest_json
from rag_eval_lightrag_adapter.adapter import (
    LightRAGAdapter,
    build_server_environment,
    ingestion_identity,
    resolve_config,
)
from rag_eval_lightrag_adapter.gateway_bridge import NativeGateway, _validate_response

native_adapter = modes.target

CHAT = {"model": "chat", "messages": [{"role": "user", "content": "question"}]}
EMBED = {"model": "embed", "input": ["passage"], "encoding_format": "float"}
VECTOR = [0.5] * 1536
MODELS = {
    "llm_binding": "openai",
    "llm_model": "chat",
    "query_llm_binding": "openai",
    "query_llm_model": "chat",
    "embedding_binding": "openai",
    "embedding_model": "embed",
}
ROLES = ("extract", "keyword", "query", "vlm")
CONFIG = {"model": MODELS, "embedding_dimension": len(VECTOR)}


def _runtime_identity(endpoint):
    identity = {
        "binding": "openai",
        "host": endpoint,
        "model": "chat",
        "is_cross_provider": False,
    }
    return {
        **{key: value for key, value in MODELS.items() if not key.startswith("query_")},
        "llm_binding_host": endpoint,
        "embedding_binding_host": endpoint,
        "role_llm_config": {
            role: {**identity, "metadata": {**identity, "provider_options": {}}}
            for role in ROLES
        },
    }


@pytest.fixture
def bindings(monkeypatch):
    models = {
        role: {
            **({"dimensions": len(VECTOR)} if role == "embedding" else {}),
            "provider": f"{role}-provider",
            "model": model,
            "revision": "v1",
            "artifact": {
                "display_name": model,
                "requested_ref": model,
                "revision": "v1",
                "resolver": "synthetic",
                "resolved_at": "2026-01-01T00:00:00Z",
                "verified": True,
            },
        }
        for role, model in (("llm", "chat"), ("embedding", "embed"))
    }
    monkeypatch.setenv("RAG_EVAL_MANAGED_WORKER", "1")
    monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(models))
    return models


class Controller:
    def __init__(self):
        self.requests = []
        self.response = None
        self.chat_started = asyncio.Event()
        self.allow_chat = asyncio.Event()
        self.allow_chat.set()

    def scope(self, token):
        return gateway_scope({"x-gateway-url": self.url, "x-gateway-token": token})

    async def receive(self, request):
        body = await request.json()
        self.requests.append((request.path, request.headers, body))
        if self.response is not None:
            return self.response
        if request.path == "/v1/chat/completions":
            self.chat_started.set()
            await self.allow_chat.wait()
            return web.json_response(
                {
                    "model": "chat",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "answer"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )
        return web.json_response(
            {"model": "embed", "data": [{"index": 0, "embedding": VECTOR}]}
        )


@pytest_asyncio.fixture
async def control_plane():
    control = Controller()
    app = web.Application()
    app.router.add_post("/{path:.*}", control.receive)
    async with TestServer(app, host="127.0.0.1") as server:
        control.url = str(server.make_url("/")).rstrip("/")
        yield control


@pytest_asyncio.fixture
async def bridge(bindings, control_plane):
    control = control_plane
    gateway = NativeGateway()
    # A listener outlives the RPC that starts it. Its original permit
    # must never become the default for subsequent requests.
    with control.scope("startup"):
        await gateway.start()
    try:
        env = {}
        gateway.configure(env, resolve_config(CONFIG))
        async with httpx.AsyncClient(
            base_url=gateway.endpoint + "/",
            headers={"Authorization": "Bearer " + env["LLM_BINDING_API_KEY"]},
            trust_env=False,
        ) as child:
            yield gateway, child, control
    finally:
        control.allow_chat.set()
        await gateway.close()


@pytest_asyncio.fixture
async def managed_query(bindings, control_plane, native_adapter, tmp_path):
    """Replace only the native child and drive its real loopback transport."""
    adapter = native_adapter()
    document = modes._document(tmp_path / "source")
    env = {}

    async def start(_root):
        adapter._gateway.configure(env, resolve_config(CONFIG))
        return {"configuration": _runtime_identity(env["LLM_BINDING_HOST"])}

    async with httpx.AsyncClient(trust_env=False) as native:

        async def call(role, route, body):
            response = await native.post(
                env["LLM_BINDING_HOST"] + route,
                headers={"Authorization": "Bearer " + env[role + "_BINDING_API_KEY"]},
                json=body,
            )
            response.raise_for_status()
            return response.json()

        async def index(_track):
            await call("EMBEDDING", "/embeddings", EMBED)

        async def chat(role, metadata):
            choice = {"message": {"content": "25%"}, **metadata}
            control_plane.response = web.json_response(
                {"model": "chat", "choices": [choice]}
            )
            reply = await call(role, "/chat/completions", CHAT)
            assert reply["choices"] == [choice]
            return reply["choices"][0]["message"]["content"]

        async def run(replies, native_truncated, *, native_answer=None):
            async def query(_path, _payload):
                await call("EMBEDDING", "/embeddings", EMBED)
                for metadata in replies:
                    answer = await chat("QUERY_LLM", metadata)
                # Non-answer roles must not overwrite the query's evidence.
                await chat("KEYWORD_LLM", {"finish_reason": "stop"})
                return {
                    **modes._response(adapter),
                    "response": answer if native_answer is None else native_answer,
                    "response_truncated": native_truncated,
                }

            adapter._post_json.side_effect = query
            with control_plane.scope("query"):
                return await adapter.query(prepared, modes.REQUEST)

        adapter._start_server.side_effect = start
        adapter._wait_for_ingestion.side_effect = index
        try:
            with control_plane.scope("prepare"):
                prepared = await adapter.prepare(
                    document, modes._config(tmp_path / "work", CONFIG)
                )
            yield run, modes._gold(document)
        finally:
            await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies, native_truncated, expected",
    [
        pytest.param([{"finish_reason": None}], False, "unknown", id="null"),
        pytest.param([{}], False, "unknown", id="missing"),
        pytest.param(
            [{"finish_reason": "private-stop"}], False, "unknown", id="unknown"
        ),
        pytest.param([{"finish_reason": "stop"}], False, "complete", id="stop"),
        pytest.param([{"finish_reason": "length"}], False, "truncated", id="length"),
        pytest.param([{"finish_reason": "stop"}], True, "truncated", id="native-limit"),
        pytest.param(
            [{"finish_reason": "length"}, {"finish_reason": "stop"}],
            False,
            "unknown",
            id="multiple-answer-calls",
        ),
    ],
)
async def test_query_role_completion_reaches_real_adapter_grading(
    managed_query, evaluate_native_result, replies, native_truncated, expected
):
    run, gold = managed_query
    result = await run(replies, native_truncated)
    case = evaluate_native_result(result, gold, adapter_id="lightrag", depth=20)
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1
    assert result.trace.answer.content == "25%"
    assert result.trace.answer.completeness == expected
    assert "private-stop" not in result.model_dump_json()
    complete = expected == "complete"
    assert case.answer_judgment.status == ("observed" if complete else "unavailable")
    assert case.answer_judgment.value == ("correct" if complete else None)
    assert can_review_answer(case) == complete
    assert support_unavailable_reason(case) == (
        None if complete else "answer_unavailable"
    )


@pytest.mark.asyncio
async def test_query_role_stop_cannot_certify_changed_native_answer(
    managed_query, evaluate_native_result
):
    run, gold = managed_query
    result = await run([{"finish_reason": "stop"}], False, native_answer="25")
    case = evaluate_native_result(result, gold, adapter_id="lightrag", depth=20)
    assert result.trace.answer.content == "25"
    assert result.trace.answer.completeness == "unknown"
    assert case.answer_judgment.status == "unavailable"
    assert not can_review_answer(case)
    assert support_unavailable_reason(case) == "answer_unavailable"
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1


@pytest.mark.asyncio
async def test_concurrent_operations_forward_only_the_current_permit(bridge):
    gateway, child, control = bridge

    async def operation(label):
        with control.scope(label + "-permit"):
            async with gateway.operation(require_chat=True):
                chat, embed = await asyncio.gather(
                    child.post(
                        "chat/completions",
                        json={**CHAT, "messages": [{"role": "user", "content": label}]},
                        headers={"X-Provider": "override", "Idempotency-Key": "caller"},
                    ),
                    child.post("embeddings", json={**EMBED, "input": [label]}),
                )
                assert chat.json()["choices"][0]["message"]["content"] == "answer"
                assert embed.json()["data"][0]["embedding"] == VECTOR

    await asyncio.gather(
        *(operation(label) for label in ("prepare", "warmup", "query"))
    )
    assert len(control.requests) == 6
    ids = set()
    labels = []
    for path, headers, body in control.requests:
        if path == "/v1/chat/completions":
            assert headers["X-Provider"] == "llm-provider"
            label = body["messages"][0]["content"]
        else:
            assert path == "/v1/embeddings"
            assert headers["X-Provider"] == "embedding-provider"
            assert body["encoding_format"] == "float"
            label = body["input"][0]
        assert headers["Authorization"] == f"Bearer {label}-permit"
        ids.add(UUID(headers["Idempotency-Key"]))
        labels.append(label)
    assert len(ids) == 6
    assert set(labels) == {"prepare", "warmup", "query"}
    assert labels[::2] == labels[1::2]


@pytest.mark.asyncio
async def test_idle_missing_authority_and_snapshot_mount_cannot_call_models(bridge):
    gateway, child, control = bridge
    assert (await child.post("embeddings", json=EMBED)).status_code == 403
    for headers in ({}, {"x-gateway-url": control.url}):
        with (
            gateway_scope(headers),
            pytest.raises(GatewayFailure, match="gateway_rejected"),
        ):
            async with gateway.operation():
                pytest.fail("entered without a permit")
    # An ordinary mount can succeed offline, but no model request may escape.
    async with gateway.operation(mount=True):
        pass
    with (
        control.scope("unused"),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        async with gateway.operation(mount=True):
            assert (await child.post("embeddings", json=EMBED)).status_code == 400
    assert not control.requests


@pytest.mark.asyncio
async def test_local_permit_is_required_even_during_an_active_operation(bridge):
    gateway, child, control = bridge
    with control.scope("valid"):
        async with gateway.operation():
            for key in ("", "Bearer valid", "Bearer " + gateway.server_key):
                reply = await child.post(
                    "embeddings", json=EMBED, headers={"Authorization": key}
                )
                assert reply.status_code == 403
            assert (await child.post("embeddings", json=EMBED)).status_code == 200
    assert len(control.requests) == 1


@pytest.mark.asyncio
async def test_query_credentials_apply_generation_settings_only_to_answers(bridge):
    gateway, child, control = bridge
    settings = {"temperature": 0.25, "seed": 731}
    env = {}
    gateway.configure(env, resolve_config({**CONFIG, "generation": settings}))
    query_key = env["QUERY_LLM_BINDING_API_KEY"]
    ordinary = {**CHAT, "response_format": {"type": "json_object"}}
    with control.scope("query"):
        async with gateway.operation(require_chat=True, require_answer=True):
            assert (await child.post("embeddings", json=EMBED)).status_code == 200
            assert (
                await child.post("chat/completions", json=ordinary)
            ).status_code == 200
            answer = await child.post(
                "chat/completions",
                json=CHAT,
                headers={"Authorization": f"Bearer {query_key}"},
            )
            assert answer.status_code == 200
    # Reuse the listener and the connection under another RPC after a query.
    with control.scope("next"):
        async with gateway.operation(require_chat=True):
            assert (
                await child.post("chat/completions", json=ordinary)
            ).status_code == 200
            assert (await child.post("embeddings", json=EMBED)).status_code == 200
    assert [body for _, _, body in control.requests] == [
        EMBED,
        ordinary,
        {**CHAT, **settings},
        ordinary,
        EMBED,
    ]
    assert [headers["Authorization"] for _, headers, _ in control.requests] == (
        ["Bearer query"] * 3 + ["Bearer next"] * 2
    )


@pytest.mark.asyncio
async def test_query_credentials_cannot_authorize_embeddings(bridge):
    gateway, child, control = bridge
    env = {}
    gateway.configure(env, resolve_config(CONFIG))
    with (
        control.scope("query"),
        pytest.raises(GatewayFailure, match="gateway_rejected"),
    ):
        async with gateway.operation():
            reply = await child.post(
                "embeddings",
                json=EMBED,
                headers={"Authorization": "Bearer " + env["QUERY_LLM_BINDING_API_KEY"]},
            )
            assert (
                reply.status_code == 400 and reply.headers["x-should-retry"] == "false"
            )
    assert not control.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body,headers,error",
    [
        ("embeddings", {**EMBED, "model": "chat"}, {}, "gateway_rejected"),
        ("chat/completions", {**CHAT, "model": "embed"}, {}, "gateway_rejected"),
        ("embeddings", {**EMBED, "dimensions": 1024}, {}, "gateway_rejected"),
        ("chat/completions", {**CHAT, "dimensions": 1536}, {}, "gateway_rejected"),
        ("chat/completions", {**CHAT, "stream": True}, {}, "gateway_rejected"),
        ("embeddings?provider=override", EMBED, {}, "gateway_rejected"),
        (
            "embeddings",
            EMBED,
            {"X-Stainless-Retry-Count": "1"},
            "gateway_indeterminate",
        ),
    ],
    ids=[
        "cross-chat",
        "cross-embed",
        "resize",
        "chat-dimension",
        "stream",
        "query",
        "sdk-retry",
    ],
)
async def test_invalid_native_call_never_reaches_control(
    bridge, path, body, headers, error
):
    gateway, child, control = bridge
    with control.scope("permit"), pytest.raises(GatewayFailure, match=error):
        async with gateway.operation():
            reply = await child.post(path, json=body, headers=headers)
            assert (
                reply.status_code == 400 and reply.headers["x-should-retry"] == "false"
            )
            assert (await child.post("embeddings", json=EMBED)).status_code == 403
    assert not control.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,data,error",
    [
        (429, {"code": "UPSTREAM_429", "indeterminate": False}, "gateway_rejected"),
        (503, {"code": "UNKNOWN", "indeterminate": False}, "gateway_indeterminate"),
        (502, {"code": "UPSTREAM_502", "indeterminate": True}, "gateway_indeterminate"),
        (
            200,
            {"model": "other", "data": [{"index": 0, "embedding": VECTOR}]},
            "gateway_indeterminate",
        ),
        (200, {"model": "embed", "data": []}, "gateway_indeterminate"),
        (
            200,
            {"model": "chat", "choices": [{"message": {"content": " "}}]},
            "gateway_indeterminate",
        ),
        (200, {"data": [{"index": 0, "embedding": VECTOR}]}, "gateway_indeterminate"),
        (
            200,
            {
                "model": "embed",
                "model_revision": "v2",
                "data": [{"index": 0, "embedding": VECTOR}],
            },
            "gateway_indeterminate",
        ),
        (
            200,
            {"model": "embed", "data": [{"index": 0, "embedding": VECTOR[:-1]}]},
            "gateway_indeterminate",
        ),
        (
            200,
            {
                "model": "embed",
                "data": [{"index": 0, "embedding": [float("inf"), *VECTOR[1:]]}],
            },
            "gateway_indeterminate",
        ),
        (
            200,
            {
                "model": "embed",
                "data": [{"index": 0, "embedding": ["0.5", *VECTOR[1:]]}],
            },
            "gateway_indeterminate",
        ),
        (
            200,
            {
                "model": "embed",
                "data": [{"index": i, "embedding": VECTOR} for i in (1, 0)],
            },
            "gateway_indeterminate",
        ),
    ],
    ids=[
        "rejection",
        "unknown",
        "uncertain",
        "wrong-model",
        "missing-vector",
        "empty-answer",
        "missing-model",
        "wrong-revision",
        "wrong-dimension",
        "nonfinite",
        "nonnumeric",
        "wrong-index",
    ],
)
async def test_failure_stops_forwarding_and_prevents_retry(bridge, status, data, error):
    gateway, child, control = bridge
    control.response = web.json_response(
        {**data, "details": "private error"}, status=status
    )
    chat = data.get("model") == "chat"
    embedding_request = (
        {**EMBED, "input": ["first", "second"]}
        if len(data.get("data", [])) == 2
        else EMBED
    )
    with control.scope("original"), pytest.raises(GatewayFailure, match=error):
        async with gateway.operation():
            reply = await child.post(
                "chat/completions" if chat else "embeddings",
                json=CHAT if chat else embedding_request,
            )
            assert (
                reply.status_code == 400 and reply.headers["x-should-retry"] == "false"
            )
            assert "private error" not in reply.text
            assert (await child.post("embeddings", json=EMBED)).status_code == 403
    with (
        control.scope("later"),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        async with gateway.operation():
            pytest.fail("failed worker reused with a later permit")
    assert len(control.requests) == 1


@pytest.mark.asyncio
async def test_unfinished_requests_prevent_handoff_to_the_next_permit(bridge):
    gateway, child, control = bridge
    control.allow_chat.clear()
    with (
        control.scope("first"),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        async with gateway.operation():
            assert (await child.post("embeddings", json=EMBED)).status_code == 200
            pending = asyncio.create_task(child.post("chat/completions", json=CHAT))
            await asyncio.wait_for(control.chat_started.wait(), timeout=3)
    control.allow_chat.set()
    await pending
    with (
        control.scope("next"),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        async with gateway.operation():
            pytest.fail("unsettled operation released the worker")
    assert [headers["Authorization"] for _, headers, _ in control.requests] == [
        "Bearer first"
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["chat", "embed", "answer"])
async def test_missing_required_model_calls_invalidate_the_operation(bridge, missing):
    gateway, child, control = bridge
    with (
        control.scope("permit"),
        pytest.raises(GatewayFailure, match="gateway_indeterminate"),
    ):
        async with gateway.operation(
            require_chat=True, require_answer=missing == "answer"
        ):
            if missing != "embed":
                await child.post("embeddings", json=EMBED)
            if missing != "chat":
                await child.post("chat/completions", json=CHAT)


@pytest.mark.asyncio
async def test_managed_environment_and_health_pin_all_native_roles(
    bridge, bindings, tmp_path, monkeypatch
):
    gateway, _, _ = bridge
    for name in (
        "LLM_BINDING_HOST",
        "QUERY_LLM_BINDING_API_KEY",
        "EMBEDDING_BINDING_API_KEY",
        "RAG_EVAL_SERVICE_SECRET",
        "RAG_EVAL_WORKER_TOKEN",
        "HTTP_PROXY",
        "https_proxy",
    ):
        monkeypatch.setenv(name, "private-input")
    config = resolve_config(CONFIG)
    env = build_server_environment(config, tmp_path)
    gateway.configure(env, config)
    assert "private-input" not in repr(env)
    assert "RAG_EVAL_MANAGED_MODELS" not in env
    assert env["EMBEDDING_USE_BASE64"] == "false" and env["RERANK_BINDING"] == "null"
    assert env["EMBEDDING_DIM"] == "1536" and env["EMBEDDING_SEND_DIM"] == "false"
    assert env["LIGHTRAG_API_KEY"] == gateway.server_key != env["LLM_BINDING_API_KEY"]
    assert env["QUERY_LLM_BINDING_API_KEY"] not in (
        gateway.server_key,
        env["LLM_BINDING_API_KEY"],
    )
    assert gateway.endpoint.startswith("http://127.0.0.1:")
    for prefix in ("LLM", "EMBEDDING", *(role.upper() + "_LLM" for role in ROLES)):
        assert env[prefix + "_BINDING"] == "openai"
        assert env[prefix + "_MODEL"] == ("embed" if prefix == "EMBEDDING" else "chat")
        assert env[prefix + "_BINDING_HOST"] == gateway.endpoint
        if prefix != "QUERY_LLM":
            assert env[prefix + "_BINDING_API_KEY"] == env["LLM_BINDING_API_KEY"]
    assert gateway.details == {
        "model_transport": "gateway",
        "managed_models_digest": digest_json(bindings),
    }
    runtime = _runtime_identity(gateway.endpoint)
    assert gateway.verify_runtime(runtime) == MODELS
    for key in (
        "llm_model",
        "embedding_binding_host",
        "embedding_binding",
        "role_llm_config",
    ):
        with pytest.raises(RuntimeError):
            gateway.verify_runtime({**runtime, key: "drift"})
    for role in ROLES:
        for key in ("binding", "model", "host", "is_cross_provider"):
            changed = deepcopy(runtime)
            changed["role_llm_config"][role][key] = "drift"
            with pytest.raises(RuntimeError):
                gateway.verify_runtime(changed)


def test_managed_config_rejects_direct_services_reranking_and_provider_overrides(
    bindings,
):
    gateway = NativeGateway()
    with pytest.raises(ValueError):
        LightRAGAdapter(
            connection_mode="direct_service", service_url="http://127.0.0.1:9"
        )
    for overrides in (
        {"connection_mode": "direct_service", "service_url": "http://127.0.0.1:9"},
        {"enable_rerank": True, "rerank_model": "other"},
        {"model": {**MODELS, "llm_host": "http://127.0.0.1:9"}},
        {"model": {**MODELS, "query_llm_binding": "ollama"}},
        {"model": {**MODELS, "embedding_model": "other"}},
    ):
        config = resolve_config({**CONFIG, **overrides})
        with pytest.raises(ValueError):
            gateway.validate_config(config)


def test_missing_or_mismatched_model_artifacts_block_initialization(
    bindings, monkeypatch
):
    monkeypatch.delenv("RAG_EVAL_MANAGED_MODELS")
    with pytest.raises(ValueError):
        NativeGateway()
    unpinned = deepcopy(bindings)
    del unpinned["embedding"]["dimensions"]
    for invalid in (
        unpinned,
        {"llm": bindings["llm"]},
        {**bindings, "llm": {**bindings["llm"], "revision": "v2"}},
        {**bindings, "embedding": {**bindings["embedding"], "model": "other"}},
    ):
        monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(invalid))
        with pytest.raises(ValueError):
            NativeGateway()


def test_pinned_native_vectors_bind_the_index_and_reject_drift(bindings, monkeypatch):
    bindings["embedding"]["dimensions"] = 1024
    monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(bindings))
    gateway = NativeGateway()
    gateway.endpoint = "http://127.0.0.1:9000/v1"
    env = {}
    config = resolve_config({"model": MODELS, "embedding_dimension": 1024})
    gateway.configure(env, config)
    assert env["EMBEDDING_DIM"] == "1024" and env["EMBEDDING_SEND_DIM"] == "false"
    assert ingestion_identity(config)["embedding_dimension"] == 1024
    for extra in ({}, {"embedding_dimension": 1536}):
        drifted = resolve_config({"model": MODELS, **extra})
        assert ingestion_identity(config) != ingestion_identity(drifted)
        with pytest.raises(ValueError, match="embedding dimension"):
            gateway.validate_config(drifted)
    binding = gateway.bindings["embedding"]
    data = {"model": "embed", "data": [{"index": 0, "embedding": VECTOR[:1024]}]}
    _validate_response("/v1/embeddings", EMBED, data, binding)
    data["data"][0]["embedding"] = VECTOR
    with pytest.raises(GatewayFailure, match="indeterminate"):
        _validate_response("/v1/embeddings", EMBED, data, binding)
