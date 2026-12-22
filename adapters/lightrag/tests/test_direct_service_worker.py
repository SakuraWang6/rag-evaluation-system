"""Exercise the bridge through the real Worker 2.0 HTTP client and app."""

from __future__ import annotations

import hashlib
import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from rag_eval.contracts.native import (
    NativeQueryV2,
    OriginalDocumentV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import ObservationStatus
from rag_eval.runs.plans import digest_json
from rag_eval.worker.app import create_worker_app
from rag_eval.worker.client import WorkerClient, WorkerRemoteError
from rag_eval_lightrag_adapter import adapter


def test_direct_launch_requires_a_service_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    monkeypatch.delenv("RAG_EVAL_SERVICE_URL", raising=False)
    with pytest.raises(ValueError, match="service URL"):
        adapter.create_worker_definition()


def test_direct_worker_probes_before_prepare_and_keeps_external_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, str]] = []
    status = "degraded"

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "service.invalid"
        assert request.headers["X-API-Key"] == "example-key"
        calls.append((request.method, request.url.path))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": status, "version": "untrusted"})
        assert request.url.path == "/query"
        payload = json.loads(request.content)
        assert payload["retrieval_candidate_k"] == 9
        assert payload["chunk_top_k"] == 3
        assert payload["max_total_tokens"] == 5000
        return httpx.Response(200, json={"response": "42 ms"})

    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    monkeypatch.setenv("RAG_EVAL_SERVICE_URL", "https://service.invalid/")
    monkeypatch.setenv("LIGHTRAG_API_KEY", "example-key")
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(serve))
    )
    monkeypatch.setattr(
        adapter, "lightrag_server_available", lambda: pytest.fail("unexpected local engine probe")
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

    def resolved(url: str) -> ResolvedAdapterConfigV2:
        config = {"connection_mode": "direct_service", "service_url": url}
        return ResolvedAdapterConfigV2(
            run_id="test",
            work_dir=str(tmp_path / "work"),
            source_dir=str(source),
            platform_version="test",
            seed=0,
            repetition=1,
            adapter_config=config,
            adapter_config_digest=digest_json(config),
        )

    with TestClient(app, headers={"Authorization": "Bearer token"}) as local:
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: local)
        client = WorkerClient("http://worker.invalid", token="token", run_id="test")
        assert not client.health().ready
        status = "healthy"
        health = client.health()
        assert health.ready
        assert health.identity.system_version == "external-lightrag-unverified"
        with pytest.raises(WorkerRemoteError, match="launch configuration"):
            client.prepare(original, resolved("https://changed.invalid"))
        prepared = client.prepare(original, resolved("https://service.invalid"))
        assert prepared.ingestion_receipt.ingested_documents == 0
        assert prepared.runtime_profile.system_version == health.identity.system_version
        assert "service.invalid" not in str(prepared.effective_config)
        assert "example-key" not in str(prepared.effective_config)
        result = client.query(
            prepared,
            NativeQueryV2(
                case_id="case",
                question="What latency?",
                generate_answer=True,
                retrieval_candidate_k=9,
                final_context_k=3,
                max_context_tokens=5000,
                generation_options={},
            ),
        )
        assert result.system_version == health.identity.system_version
        assert result.trace.answer.content == "42 ms"
        assert result.trace.raw_retrieval.observation_status == ObservationStatus.UNSUPPORTED
        client.close_adapter()

    assert calls == [("GET", "/health")] * 3 + [("POST", "/query")]
