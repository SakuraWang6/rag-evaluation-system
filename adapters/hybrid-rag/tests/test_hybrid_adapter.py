"""Real prepared worker, deterministic fixtures and captured model calls."""

from __future__ import annotations

import hashlib
import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.contracts.benchmark import BenchmarkEvidenceV2
from rag_eval.contracts.native import NativeQueryV2, ResolvedAdapterConfigV2
from rag_eval.contracts.observation import (
    ObservationCompleteness,
    ObservationStatus,
    StageTransitionMode,
)
from rag_eval.evaluation.unified import FailureKind
from rag_eval.runs.plans import digest_json
from rag_eval_hybrid_rag_adapter.adapter import create_worker_definition
from rag_eval_hybrid_rag_adapter.config import HybridConfig
from rag_eval_hybrid_rag_adapter.retrieval import token_count


def _config(root: Path, **overrides) -> ResolvedAdapterConfigV2:
    config = {
        "query_mode": "hybrid",
        "model": {
            "llm_binding": "deterministic",
            "llm_model": "extractive-v1",
            "embedding_binding": "deterministic_hash",
            "embedding_model": "hash-v1",
        },
        **overrides,
    }
    return ResolvedAdapterConfigV2(
        run_id="test",
        source_dir=str(root),
        work_dir=str(root / "work"),
        platform_version="test",
        seed=0,
        repetition=1,
        adapter_config=config,
        adapter_config_digest=digest_json(config),
    )


def _query(**overrides) -> NativeQueryV2:
    defaults = SystemProfileRegistry().latest("hybrid-rag").defaults["query_config"]
    return NativeQueryV2(
        case_id="private-case-id", question="Revenue Asia", **(defaults | overrides)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retrieval_depth", (1, 3, 5))
async def test_hybrid_retrieval_depth_is_proved_by_the_full_fusion_input(
    staged_docx, retrieval_depth
) -> None:
    doc, root = staged_docx
    adapter = create_worker_definition().adapter
    prepared = await adapter.prepare(doc, _config(root))
    query = _query(retrieval_candidate_k=retrieval_depth, final_context_k=1)
    result = assert_unified_observation_tck(
        await adapter.query(prepared, query),
        adapter_id="hybrid-rag",
        system_id="hybrid-rag",
        case_id=query.case_id,
    )
    await adapter.close()
    assert len(result.trace.ingestion_catalog.items) == 5
    for stage in (result.trace.raw_retrieval, result.trace.ranked_retrieval):
        assert stage.proves_prefix(retrieval_depth)
        assert stage.proves_prefix(6) == (retrieval_depth == 5)
    assert result.trace.final_context.completeness == ObservationCompleteness.COMPLETE


@pytest.mark.asyncio
async def test_hybrid_observation_tck(staged_docx, monkeypatch) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected HTTP")
    )
    doc, root = staged_docx
    query = _query(retrieval_candidate_k=4, final_context_k=2, max_context_tokens=10)
    runs = []
    for _ in range(2):
        definition = create_worker_definition()
        adapter = definition.adapter
        assert (await adapter.health()).ready
        prepared = await adapter.prepare(doc, _config(root))
        receipt = prepared.ingestion_receipt
        assert receipt.details["runtime_chunk_count"] == 5
        assert receipt.ingested_documents == 1 and receipt.index_artifact_digest
        result = assert_unified_observation_tck(
            await adapter.query(prepared, query),
            adapter_id="hybrid-rag",
            system_id="hybrid-rag",
            case_id=query.case_id,
        )
        assert result.adapter_version == definition.identity.adapter_version
        assert result.telemetry["native_query_executions"] == 1
        trace = result.trace
        assert all(
            t.mode == StageTransitionMode.IDENTITY_SUBSET
            for t in trace.observation_profile.capabilities.transitions
        )
        assert not trace.transformations
        assert len(trace.raw_retrieval.items) == 4
        assert trace.ranked_retrieval.items == trace.raw_retrieval.items
        assert len(trace.final_context.items) == 2
        context = "\n\n".join(item.content for item in trace.final_context.items)
        assert 0 < result.telemetry["context_tokens"] == token_count(context) <= 10
        assert trace.prompt_trace.content.endswith(
            f"Context:\n{context}\n\nQuestion: {query.question}"
        )
        assert trace.answer.content == trace.final_context.items[0].content
        assert "Asia" in trace.answer.content
        assert all(hit.provenance_edge_ids for hit in trace.ranked_retrieval.items)
        assert all(
            hit.metadata["rrf_score"] == hit.runtime_score
            for hit in trace.raw_retrieval.items
        )
        runs.append((prepared, trace))
        await adapter.close()
        assert not (await adapter.health()).ready
        with pytest.raises(ValueError, match="prepared"):
            await adapter.query(prepared, query)
    assert runs[0] == runs[1]


@pytest.mark.asyncio
async def test_budget_and_generation_use_only_request_values(staged_docx) -> None:
    doc, root = staged_docx
    adapter = create_worker_definition().adapter
    prepared = await adapter.prepare(doc, _config(root, enable_rerank=True))
    result = await adapter.query(
        prepared,
        _query(
            generate_answer=False,
            retrieval_candidate_k=1,
            final_context_k=1,
            max_context_tokens=1,
        ),
    )
    trace = result.trace
    assert len(trace.ranked_retrieval.items) == 1
    assert trace.ranked_retrieval.items[0].metadata["reranker"] == "lexical_overlap"
    assert trace.ranked_retrieval.items[0].runtime_score == 2
    assert not trace.final_context.items and result.telemetry["context_tokens"] == 0
    assert trace.prompt_trace.observation_status == ObservationStatus.UNOBSERVED
    assert trace.answer.observation_status == ObservationStatus.UNOBSERVED
    with pytest.raises(RuntimeError, match="already prepared"):
        await adapter.prepare(doc, _config(root))
    other = prepared.model_copy(
        update={"prepared_system_id": "prepared:sha256:" + "0" * 64}
    )
    with pytest.raises(ValueError, match="prepared"):
        await adapter.query(other, _query())


@pytest.mark.asyncio
async def test_observes_one_real_query_pipeline(
    staged_docx, monkeypatch, generation_stop, check_generation_stop
) -> None:
    """Exercise the entire HTTP stack with out-of-order batched responses."""
    binding, metadata, expected = generation_stop
    doc, root = staged_docx
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = json.loads(request.content)
        if request.url.path.endswith(("/embed", "/embeddings")):
            assert request.headers["authorization"] == "Bearer embedding-secret"
            assert body["model"] == "encoder"
            vectors = [[3, 4] if "Asia" in text else [-3, -4] for text in body["input"]]
            if binding == "ollama":
                assert body["truncate"] is False
                return httpx.Response(200, json={"embeddings": vectors})
            rows = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
            return httpx.Response(200, json={"data": rows[::-1]})
        if request.url.path.endswith("/rerank"):
            assert request.headers["authorization"] == "Bearer rerank-secret"
            assert body["top_n"] == len(body["documents"]) == 5
            assert body["model"] == "cross-encoder"
            scores = {"Report": 0.99, "Revenue\nAsia | 99\n↑ | 100": 0.95}
            rows = [
                {"index": i, "relevance_score": scores.get(text, 0.01)}
                for i, text in enumerate(body["documents"])
            ]
            return httpx.Response(200, json={"results": rows[::-1]})
        assert request.headers["authorization"] == "Bearer generation-secret"
        assert body["model"] == "generator"
        if binding == "openai":
            assert body["max_tokens"] == 27 and body["temperature"] == 0.3
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "99"}, **metadata}]}
            )
        assert (
            body["options"]["num_predict"] == 27
            and body["options"]["temperature"] == 0.3
        )
        return httpx.Response(200, json={"response": "99", **metadata})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    base = (
        "https://gateway.invalid/v1" if binding == "openai" else "http://ollama.invalid"
    )
    for prefix, host, role in (
        ("EMBEDDING", base, "embedding"),
        ("RERANK", "https://rerank.invalid/v1/", "rerank"),
        ("QUERY_LLM", base, "generation"),
    ):
        monkeypatch.setenv(f"{prefix}_BINDING_HOST", host)
        monkeypatch.setenv(f"{prefix}_BINDING_API_KEY", f"{role}-secret")
    config = _config(
        root,
        enable_rerank=True,
        rerank_binding="jina",
        rerank_model="cross-encoder",
        model={
            "llm_binding": "ollama",
            "llm_model": "unused",
            "query_llm_binding": binding,
            "query_llm_model": "generator",
            "embedding_binding": binding,
            "embedding_model": "encoder",
        },
        generation={"user_prompt": "Answer briefly.", "temperature": 0.3},
    )
    adapter = create_worker_definition().adapter
    prepared = await adapter.prepare(doc, config)
    query = _query(generation_options={"max_tokens": 27}, final_context_k=2)
    result = assert_unified_observation_tck(
        await adapter.query(prepared, query),
        adapter_id="hybrid-rag",
        system_id="hybrid-rag",
        case_id=query.case_id,
    )
    trace = result.trace
    embedding_url = base + ("/embeddings" if binding == "openai" else "/api/embed")
    assert [str(r.url) for r in requests] == [
        embedding_url,
        embedding_url,
        "https://rerank.invalid/v1/rerank",
        base + ("/chat/completions" if binding == "openai" else "/api/generate"),
    ]
    bodies = [json.loads(r.content) for r in requests]
    assert bodies[0]["input"] == [c.content for c in trace.ingestion_catalog.items]
    assert bodies[1]["input"] == [query.question]
    assert bodies[2]["query"] == query.question
    assert bodies[2]["documents"] == [hit.content for hit in trace.raw_retrieval.items]
    assert trace.raw_retrieval.items[0].metadata["cosine_score"] == pytest.approx(1.0)
    assert trace.raw_retrieval.items[1].metadata["cosine_score"] == pytest.approx(-1.0)
    assert "Asia" in trace.raw_retrieval.items[0].content
    assert trace.ranked_retrieval.items[0].content == "Report"
    assert trace.final_context.items == trace.ranked_retrieval.items[:2]
    prompt = (
        bodies[-1]["messages"][0]["content"]
        if binding == "openai"
        else bodies[-1]["prompt"]
    )
    assert (
        prompt
        == trace.prompt_trace.content
        == "Answer briefly.\n\nContext:\nReport\n\nRevenue\nAsia | 99\n↑ | 100\n\nQuestion: Revenue Asia"
    )
    assert trace.answer.content == "99"
    catalog = (root / doc.canonical_catalog_path).read_bytes().splitlines()
    cell = next(
        item
        for item in map(json.loads, catalog)
        if item["object_type"] == "logical_cell" and item["canonical_value"] == "99"
    )
    case, support = check_generation_stop(
        result,
        doc,
        query,
        adapter_id="hybrid-rag",
        reference="99",
        evidence=BenchmarkEvidenceV2(
            evidence_id="asia",
            document_id=doc.document_id,
            canonical_object_id=cell["object_id"],
            role="required",
            canonical_object_type="logical_cell",
            source_spans=cell["provenance"]["source_spans"],
            canonical_value="99",
            canonical_witness_sha256=hashlib.sha256(b"99").hexdigest(),
        ),
    )
    assert support["reviewable"] == (expected == ObservationCompleteness.COMPLETE)
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1
    if expected == ObservationCompleteness.COMPLETE:
        assert case.evaluation.failure is None
    else:
        assert case.evaluation.failure.kind == FailureKind.UNOBSERVABLE
    for serialized in (prepared.model_dump_json(), result.model_dump_json()):
        assert "-secret" not in serialized and ".invalid" not in serialized
    assert all(query.case_id not in str(body) for body in bodies)


@pytest.mark.parametrize(
    "settings",
    [
        {"query_mode": "naive"},
        {"chunk_size": 5, "chunk_overlap": 5},
        {"chunk_overlap": -1},
        {"enable_rerank": True, "rerank_binding": "openai"},
        {"rrf_k": -1},
        {"model": {"embedding_binding": "unknown"}},
        {"model": {"llm_api_key": "secret"}},
        {"generation": {"messages": []}},
        {"connection_mode": "direct_service"},
    ],
)
def test_invalid_config_fails_before_indexing(settings) -> None:
    with pytest.raises(ValidationError):
        HybridConfig.model_validate(settings)


def test_factory_rejects_direct_service(monkeypatch) -> None:
    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    with pytest.raises(ValueError, match="managed"):
        create_worker_definition()
