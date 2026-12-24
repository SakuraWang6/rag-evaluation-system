"""Exercise the bridge through the real Worker 2.0 HTTP client and app."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from rag_eval.adapters.target import check_lightrag_target
from rag_eval.contracts.native import (
    NativeQueryV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import ObservationCompleteness, ObservationStatus
from rag_eval.runs.plans import digest_json
from rag_eval.worker.app import create_worker_app
from rag_eval.worker.client import WorkerClient, WorkerRemoteError
from rag_eval_lightrag_adapter import adapter

QUERY = NativeQueryV2(
    case_id="case",
    question="What latency?",
    generate_answer=True,
    retrieval_candidate_k=9,
    final_context_k=3,
    max_context_tokens=5000,
    generation_options={},
)


def test_direct_launch_requires_a_service_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    monkeypatch.delenv("RAG_EVAL_SERVICE_URL", raising=False)
    with pytest.raises(ValueError, match="service URL"):
        adapter.create_worker_definition()


@dataclass
class DirectWorker:
    client: WorkerClient
    health: dict[str, object]
    calls: list[tuple[str, str]]
    original: OriginalDocumentV2
    root: Path

    def prepare(self, **options: str) -> PreparedSystemV2:
        config = {
            "connection_mode": "direct_service",
            "service_url": "https://service.invalid",
            **options,
        }
        resolved = ResolvedAdapterConfigV2(
            run_id="test",
            work_dir=str(self.root / "work"),
            source_dir=str(self.root / "source"),
            platform_version="test",
            seed=0,
            repetition=1,
            adapter_config=config,
            adapter_config_digest=digest_json(config),
        )
        return self.client.prepare(self.original, resolved)


@pytest.fixture
def direct_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[DirectWorker]:
    calls: list[tuple[str, str]] = []
    health: dict[str, object] = {"status": "healthy", "version": "untrusted"}

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "service.invalid"
        assert request.headers["X-API-Key"] == "example-key"
        calls.append((request.method, request.url.path))
        if request.url.path == "/health":
            return httpx.Response(200, json=health)
        assert request.url.path == "/query"
        payload = json.loads(request.content)
        assert payload["retrieval_candidate_k"] == 9
        assert payload["chunk_top_k"] == 3
        assert payload["max_total_tokens"] == 5000
        assert payload["evaluation_trace"] is False
        assert payload["include_references"] is False
        assert payload["include_chunk_content"] is False
        return httpx.Response(
            200,
            json={"response": "42 ms", "evaluation_trace": {"private": "example-key"}},
        )

    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    monkeypatch.setenv("RAG_EVAL_SERVICE_URL", "https://service.invalid/")
    monkeypatch.setenv("LIGHTRAG_API_KEY", "example-key")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(serve)),
    )
    monkeypatch.setattr(
        adapter,
        "lightrag_server_available",
        lambda: pytest.fail("unexpected local engine probe"),
    )
    definition = adapter.create_worker_definition()
    app = create_worker_app(definition, token="token", run_id="test")
    source = tmp_path / "source"
    source.mkdir()
    (source / "input.docx").write_bytes(b"synthetic input")
    (source / "canonical.jsonl").write_bytes(b"{}")
    original = OriginalDocumentV2(
        document_id="doc",
        source_path="input.docx",
        original_name="input.docx",
        source_sha256=hashlib.sha256(b"synthetic input").hexdigest(),
        canonical_catalog_path="canonical.jsonl",
        canonical_catalog_sha256=hashlib.sha256(b"{}").hexdigest(),
    )

    with TestClient(app, headers={"Authorization": "Bearer token"}) as local:
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: local)
        client = WorkerClient("http://worker.invalid", token="token", run_id="test")
        yield DirectWorker(client, health, calls, original, tmp_path)
        client.close_adapter()


def test_direct_worker_probes_before_prepare_and_keeps_external_identity(
    direct_worker: DirectWorker,
) -> None:
    client = direct_worker.client
    direct_worker.health["status"] = "degraded"
    assert not client.health().ready
    direct_worker.health["status"] = "healthy"
    health = client.health()
    assert health.ready
    assert health.details["evaluation_capabilities"] == {}
    check_lightrag_target({}, health.details, direct=True)
    with pytest.raises(ValueError, match="mix"):
        check_lightrag_target({"query_mode": "mix"}, health.details, direct=True)
    assert health.identity.system_version == "external-lightrag-unverified"
    with pytest.raises(WorkerRemoteError, match="launch configuration"):
        direct_worker.prepare(service_url="https://changed.invalid")
    prepared = direct_worker.prepare()
    assert prepared.ingestion_receipt.ingested_documents == 0
    assert prepared.runtime_profile.system_version == health.identity.system_version
    assert "service.invalid" not in str(prepared.effective_config)
    assert "example-key" not in str(prepared.effective_config)
    result = client.query(prepared, QUERY)
    assert result.system_version == health.identity.system_version
    assert result.trace.answer.content == "42 ms"
    assert result.trace.answer.completeness == ObservationCompleteness.UNKNOWN
    assert (
        result.trace.raw_retrieval.observation_status == ObservationStatus.UNSUPPORTED
    )
    assert "example-key" not in result.model_dump_json()
    assert direct_worker.calls == [("GET", "/health")] * 3 + [("POST", "/query")]


def test_direct_worker_exposes_only_supported_query_capabilities(
    direct_worker: DirectWorker,
) -> None:
    direct_worker.health.update(
        core_version="example-key",
        target_source_digest="sha256:" + "a" * 64,
        configuration={"api_key": "example-key"},
        evaluation_capabilities={
            "query_modes": ["mix", "example-key", "naive", "mix", "local"],
            "context_policies": ["protected_text_kg", "native", "example-key"],
            "protected_text_modes": ["naive", "mix", "example-key"],
            "stage_trace_modes": ["mix"],
            "trace_schema_version": "1.2",
            "credential": "example-key",
        },
    )
    report = direct_worker.client.health()
    expected = {
        "query_modes": ["naive", "local", "mix"],
        "context_policies": ["native", "protected_text_kg"],
        "protected_text_modes": ["mix"],
    }
    assert report.details == {
        "endpoint": "external_service",
        "prepared": False,
        "provenance_capability": "answer_only",
        "evaluation_capabilities": expected,
    }
    options = {"query_mode": "mix", "context_policy": "protected_text_kg"}
    check_lightrag_target(options, report.details, direct=True)
    with pytest.raises(ValueError, match="stage_trace_modes"):
        check_lightrag_target(options, report.details)
    prepared = direct_worker.prepare(**options)
    assert prepared.effective_config["runtime"]["evaluation_capabilities"] == expected
    assert "example-key" not in prepared.model_dump_json()
    assert prepared.observation_profile.capabilities.answer
    assert not prepared.observation_profile.capabilities.provenance
    assert not prepared.observation_profile.capabilities.prompt_trace
    assert not prepared.observation_profile.capabilities.candidate_retrieval
    result = direct_worker.client.query(prepared, QUERY)
    assert result.trace.answer.content == "42 ms"
    assert (
        result.trace.final_context.observation_status == ObservationStatus.UNSUPPORTED
    )
    assert "example-key" not in result.model_dump_json()
    assert direct_worker.calls == [("GET", "/health")] * 2 + [("POST", "/query")]


def test_direct_worker_rejects_malformed_capability_declarations(
    direct_worker: DirectWorker,
) -> None:
    direct_worker.health["status"] = "example-key"
    report = direct_worker.client.health()
    assert not report.ready
    assert report.status == "unknown"
    assert "example-key" not in report.model_dump_json()
    direct_worker.health["status"] = "healthy"
    for declaration in (
        None,
        ["naive"],
        {"stage_trace_modes": ["naive"]},
        {"query_modes": "naive", "context_policies": ["native"]},
        {
            "query_modes": ["naive", {"secret": "example-key"}],
            "context_policies": ["native"],
        },
    ):
        direct_worker.health["evaluation_capabilities"] = declaration
        report = direct_worker.client.health()
        assert report.details["evaluation_capabilities"] == {
            "query_modes": [],
            "context_policies": [],
            "protected_text_modes": [],
        }
        with pytest.raises(ValueError, match="query_modes"):
            check_lightrag_target({}, report.details, direct=True)
    with pytest.raises(WorkerRemoteError, match="query_modes must include naive"):
        direct_worker.prepare()


def test_direct_worker_rechecks_policy_at_prepare(direct_worker: DirectWorker) -> None:
    capabilities = {
        "query_modes": ["mix"],
        "context_policies": ["protected_text_kg"],
        "protected_text_modes": ["mix"],
    }
    direct_worker.health["evaluation_capabilities"] = capabilities
    assert (
        direct_worker.client.health().details["evaluation_capabilities"] == capabilities
    )
    capabilities["protected_text_modes"] = ["local"]
    with pytest.raises(
        WorkerRemoteError, match="protected_text_modes must include mix"
    ):
        direct_worker.prepare(query_mode="mix", context_policy="protected_text_kg")
    assert direct_worker.calls == [("GET", "/health")] * 2
