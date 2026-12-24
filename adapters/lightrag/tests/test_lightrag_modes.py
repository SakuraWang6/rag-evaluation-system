"""Managed LightRAG admission, one-query observation and isolated snapshot mounts."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest
import rag_eval_lightrag_adapter.adapter as adapter_module
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.contracts.benchmark import (
    BenchmarkAnswerKindV2,
    BenchmarkAnswerV2,
    BenchmarkEvidenceRoleV2,
    BenchmarkEvidenceV2,
    BenchmarkGoldV2,
    BenchmarkMsesClauseV2,
    BenchmarkMsesPathV2,
    BenchmarkSourceIdentityV2,
)
from rag_eval.contracts.canonical import CanonicalObjectType, SourceSpan
from rag_eval.contracts.native import (
    IndexSnapshotRequestV2,
    NativeQueryV2,
    OriginalDocumentV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import (
    ObservationCompleteness,
    ObservationStatus,
    ReverseMappingStatus,
)
from rag_eval.evaluation.unified import (
    EvaluationMetricStatus,
    EvaluationProfile,
    FailureKind,
    evaluate_unified_trace,
)
from rag_eval.evaluation.unified.proofs import stage_proof
from rag_eval.review_policy import can_review_answer, support_unavailable_reason
from rag_eval.reviews import (
    AnswerSupportReviewStore,
    CaseReviewStore,
    run_review_summary_api_view,
)
from rag_eval.runs.plans import digest_json
from rag_eval_lightrag_adapter.adapter import (
    LightRAGAdapter,
    build_server_environment,
    resolve_config,
)

MODES = ["local", "global", "hybrid", "mix"]
CAPABILITIES = {
    "query_modes": ["naive", *MODES],
    "context_policies": ["native", "protected_text_kg"],
    "protected_text_modes": MODES,
    "stage_trace_modes": ["naive", *MODES],
    "trace_schema_version": "1.2",
}
REQUEST = NativeQueryV2(
    case_id="case-1",
    question="What is the value?",
    generate_answer=True,
    retrieval_candidate_k=20,
    final_context_k=5,
    max_context_tokens=4096,
    generation_options={},
)
SOURCE = b"fixture original"
SOURCE_SHA = hashlib.sha256(SOURCE).hexdigest()
CONTENT = "Revenue rose by 25%."
LOCATOR = {"part": "word/document.xml", "body_ordinal": 0}
BLOCK = "doc-1:block:00001"


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _document(root):
    root.mkdir(exist_ok=True)
    (root / "source.docx").write_bytes(SOURCE)
    catalog = json.dumps(
        {
            "document_id": "doc-1",
            "object_id": BLOCK,
            "object_type": "block",
            "canonicalizer": "rag-eval-authoring-canonicalizer/6",
            "source_sha256": SOURCE_SHA,
            "canonical_value": CONTENT,
            "status": "supported",
            "structural_locator": LOCATOR,
        }
    )
    (root / "catalog.jsonl").write_text(catalog)
    return OriginalDocumentV2(
        document_id="doc-1",
        source_path="source.docx",
        source_sha256=SOURCE_SHA,
        original_name="source.docx",
        canonical_catalog_path="catalog.jsonl",
        canonical_catalog_sha256=_sha(catalog),
    )


def _config(root, options, *, snapshot=None):
    return ResolvedAdapterConfigV2(
        run_id=root.name,
        source_dir=str(root.parent / "source"),
        work_dir=str(root),
        platform_version="test",
        seed=7,
        repetition=1,
        adapter_config=options,
        adapter_config_digest=digest_json(options),
        index_snapshot=snapshot,
    )


def _paragraph_chunk(name, content, start, *, lineage, coverage):
    chunk = {
        "content": content,
        "full_doc_id": "native-doc-1",
        "file_path": name,
    }
    if lineage:
        chunk["source_span"] = {"start": start, "end": start + len(content)}
        chunk["lineage"] = {
            "schema_version": "lightrag-native-docx-lineage/1",
            "source_sha256": SOURCE_SHA,
            "parsed_content_sha256": _sha(content),
            "parsed_content_length": len(content),
            "atoms": [
                {
                    "kind": "paragraph",
                    "source_sha256": SOURCE_SHA,
                    "source_value": CONTENT,
                    "source_value_sha256": _sha(CONTENT),
                    "coverage_status": coverage,
                    "source_locator": LOCATOR,
                    "parsed_span": {"start": 0, "end": len(content)},
                }
            ],
        }
    return chunk


@pytest.fixture
def target(monkeypatch):
    monkeypatch.setattr(
        adapter_module,
        "ollama_model_artifacts",
        AsyncMock(
            return_value={
                "llm": {"resolved_digest": "sha256:" + "a" * 64, "verified": True},
                "embedding": {
                    "resolved_digest": "sha256:" + "c" * 64,
                    "verified": True,
                },
            }
        ),
    )
    monkeypatch.setattr(
        adapter_module, "package_source_digest", lambda *a, **kw: "sha256:" + "b" * 64
    )

    def create(*, capabilities=CAPABILITIES, lineage=True, fragments=()):
        adapter = LightRAGAdapter()
        adapter._server = Mock()
        adapter._server.poll.return_value = None
        health = {
            "status": "healthy",
            "evaluation_capabilities": capabilities,
            "configuration": {"tiktoken_model_name": "gpt-4o-mini"},
        }
        adapter._start_server = AsyncMock(return_value=health)
        adapter._connect_direct_service = AsyncMock(return_value=health)

        async def upload(name, data, _media_type):
            assert data == SOURCE
            chunks = {}
            offset = 0
            for rank, text in enumerate(fragments or [CONTENT], start=1):
                chunks[f"chunk-{rank}"] = _paragraph_chunk(
                    name,
                    text,
                    offset,
                    lineage=lineage,
                    coverage="partial" if fragments else "complete",
                )
                offset += len(text)
            workspace = adapter._work_dir / "storage" / "eval_index"
            workspace.mkdir()
            (workspace / "kv_store_text_chunks.json").write_text(
                json.dumps(chunks)
            )
            (workspace / "graph.graphml").write_text("unique build")
            return {"track_id": "track-1"}

        adapter._post_document = AsyncMock(side_effect=upload)
        adapter._wait_for_ingestion = AsyncMock()
        adapter._post_json = AsyncMock()
        return adapter

    return create


def _response(adapter, contents=(CONTENT,)):
    config = adapter._config
    items = []
    for rank, content in enumerate(contents, start=1):
        chunk_id = f"chunk-{rank}"
        mapping = adapter._runtime_provenance_by_chunk[chunk_id]
        items.append({
            "native_id": chunk_id,
            "rank": rank,
            "content": content,
            "score": 0.6,
            "source_span": mapping.get("source_span"),
            "source_sha256": SOURCE_SHA,
            "lineage_sha256": mapping.get("lineage_sha256"),
        })
    statement = {
        "content": '{"entity": "income", "description": "revenue"}',
        "source_chunk_ids": ["chunk-1"],
    }
    relation = {
        "content": '{"entity1": "income", "entity2": "increase"}',
        "source_chunk_ids": ["chunk-1"],
    }
    lines = [json.dumps({"reference_id": "1", "content": text}) for text in contents]
    if config.uses_kg:
        lines = [statement["content"], relation["content"], *lines]
    rendered = "\n".join(lines)
    return {
        "response": "25%",
        "evaluation_trace": {
            "schema_version": "1.2",
            "query_mode": config.query_mode,
            "context_policy": config.context_policy,
            "protected_text_tokens": config.protected_text_tokens,
            "max_total_tokens": 4096,
            "max_entity_tokens": config.max_entity_tokens or 6000,
            "max_relation_tokens": config.max_relation_tokens or 8000,
            "status": "observed",
            "user_query": REQUEST.question,
            "answer_cache_hit": False,
            "retrieval_stages": {
                "raw_retrieval": deepcopy(items),
                "ranked_retrieval": deepcopy(items),
                "selected_chunks": deepcopy(items),
                "final_context": deepcopy(items),
                "dropped_chunks": [],
            },
            "kg_context": {
                "retained_entities": [statement] if config.uses_kg else [],
                "retained_relations": [relation] if config.uses_kg else [],
                "dropped_entities": [],
                "dropped_relations": [],
            },
            "final_context": rendered,
            "system_prompt": f"prompt with {rendered}",
            "final_prompt": f"prompt with {rendered}\n\n---User Query---\n\n{REQUEST.question}",
        },
    }


@pytest.mark.parametrize(
    ("mode", "policy"),
    [
        ("naive", "native"),
        *((m, p) for m in MODES for p in ("native", "protected_text_kg")),
    ],
)
@pytest.mark.asyncio
async def test_one_native_query_passes_tck(tmp_path, target, mode, policy):
    adapter = target()
    options = {
        "query_mode": mode,
        "context_policy": policy,
        "max_context_tokens": 4096,
        "max_entity_tokens": 1200,
        "max_relation_tokens": 1000,
    }
    if policy == "protected_text_kg":
        options["protected_text_tokens"] = 2000
    prepared = await adapter.prepare(
        _document(tmp_path / "source"), _config(tmp_path / "work", options)
    )
    assert prepared.effective_config["evaluation_capabilities"] == CAPABILITIES
    assert prepared.effective_config["target_source_digest"] == "sha256:" + "b" * 64
    assert policy in prepared.runtime_profile.profile_id
    assert prepared.effective_config["ingestion_policy"]["kg_extraction"] == (
        mode != "naive"
    )
    response = _response(adapter)
    frozen = deepcopy(response)
    adapter._post_json.return_value = response
    result = assert_unified_observation_tck(
        await adapter.query(prepared, REQUEST),
        adapter_id="lightrag",
        system_id="lightrag",
        case_id=REQUEST.case_id,
    )
    assert frozen == response
    adapter._post_json.assert_awaited_once()
    path, payload = adapter._post_json.await_args.args
    assert path == "/query"
    assert payload["query"] == REQUEST.question
    assert payload["mode"] == mode and payload["context_policy"] == policy
    assert payload["max_total_tokens"] == 4096
    assert payload["max_entity_tokens"] == 1200
    assert payload["max_relation_tokens"] == 1000
    assert payload.get("protected_text_tokens") == options.get("protected_text_tokens")
    trace = result.trace
    assert trace.runtime_profile == prepared.runtime_profile
    assert trace.answer.content == "25%"
    assert trace.prompt_trace.content == response["evaluation_trace"]["final_prompt"]
    assert trace.raw_retrieval.items == trace.ranked_retrieval.items
    assert result.telemetry["retrieval_candidate_k"] == REQUEST.retrieval_candidate_k
    for stage in (trace.raw_retrieval, trace.ranked_retrieval):
        assert stage.configured_cutoff == (
            REQUEST.retrieval_candidate_k if mode == "naive" else None
        )
    assert trace.ranked_retrieval.items[0].native_chunk_id == "chunk-1"
    assert (
        trace.canonical_mapping_records[0].reverse_mapping_status
        == ReverseMappingStatus.COMPLETE
    )
    assert trace.final_context.items[-1].content == CONTENT
    assert trace.final_context.items[-1].provenance_edge_ids == (
        trace.provenance_edges[0].edge_id,
    )
    if mode == "naive":
        assert trace.transformations == ()
        return
    assert [record.transformation_kind for record in trace.transformations] == [
        "kg_entity",
        "kg_relation",
        "identity_subset",
    ]
    for record in trace.transformations:
        assert record.source_item_references[0].native_chunk_id == "chunk-1"
        assert record.source_item_references[0].content_sha256 == _sha(CONTENT)
    assert all(not item.provenance_edge_ids for item in trace.final_context.items[:2])
    assert (
        trace.final_context.diagnostics["kg_context"]
        == response["evaluation_trace"]["kg_context"]
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"query_mode": "unsupported"},
        {"query_mode": "naive", "context_policy": "protected_text_kg"},
        {"context_policy": "unsafe"},
        {"protected_text_tokens": 5},
        {"context_policy": "protected_text_kg", "protected_text_tokens": 12001},
        {"context_policy": "protected_text_kg", "protected_text_tokens": 0},
        {"context_policy": "protected_text_kg", "protected_text_tokens": True},
        {"max_entity_tokens": -1},
        {"max_relation_tokens": 0},
        {"max_context_tokens": 0},
        {"max_context_tokens": 1_000_001},
        {"retrieval_candidate_k": 1, "final_context_k": 2},
    ],
)
@pytest.mark.asyncio
async def test_invalid_budgets_and_modes_never_start_target(tmp_path, target, changes):
    adapter = target()
    with pytest.raises(ValueError):
        await adapter.prepare(
            _document(tmp_path / "source"),
            _config(tmp_path / "work", {"query_mode": "mix", **changes}),
        )
    adapter._start_server.assert_not_awaited()
    adapter._post_document.assert_not_awaited()
    adapter._post_json.assert_not_awaited()


@pytest.mark.parametrize(
    "capabilities",
    [
        None,
        {**CAPABILITIES, "query_modes": ["naive", "hybrid"]},
        {**CAPABILITIES, "context_policies": ["native"]},
        {**CAPABILITIES, "protected_text_modes": ["hybrid"]},
        {**CAPABILITIES, "trace_schema_version": "1.1"},
        {**CAPABILITIES, "stage_trace_modes": "mix"},
    ],
)
@pytest.mark.asyncio
async def test_missing_target_capability_blocks_native_ingestion(
    tmp_path, target, capabilities
):
    adapter = target(capabilities=capabilities)
    with pytest.raises(RuntimeError, match="prerequisite.*mix.*protected_text_kg"):
        await adapter.prepare(
            _document(tmp_path / "source"),
            _config(
                tmp_path / "work",
                {"query_mode": "mix", "context_policy": "protected_text_kg"},
            ),
        )
    adapter._post_document.assert_not_awaited()
    adapter._post_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_query_budget_cannot_bypass_protection(tmp_path, target):
    adapter = target()
    options = {
        "query_mode": "mix",
        "context_policy": "protected_text_kg",
        "protected_text_tokens": 4097,
    }
    prepared = await adapter.prepare(
        _document(tmp_path / "source"), _config(tmp_path / "work", options)
    )
    with pytest.raises(ValueError, match="protected_text_tokens"):
        await adapter.query(prepared, REQUEST)
    adapter._post_json.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.asyncio
async def test_graph_modes_enable_real_extraction_and_isolate_query_options(
    mode, tmp_path
):
    config = resolve_config(
        {
            "query_mode": mode,
            "model": {"llm_binding": "ollama"},
            "generation": {"temperature": 0.7, "seed": 13},
        }
    )
    env = build_server_environment(config, tmp_path)
    assert env["LIGHTRAG_PARSER"] == "*:native"
    assert env["QUERY_OLLAMA_LLM_SEED"] == "13"
    assert "OLLAMA_LLM_SEED" not in env
    assert env["QUERY_OLLAMA_LLM_TEMPERATURE"] == "0.7"
    assert "OLLAMA_LLM_TEMPERATURE" not in env
    adapter = LightRAGAdapter()
    adapter._config = config
    adapter._server = Mock()
    adapter._server.poll.return_value = None
    adapter._client = Mock()
    response = Mock()
    response.json.return_value = {"track_id": "t"}
    adapter._client.post = AsyncMock(return_value=response)
    await adapter._post_document("source.docx", SOURCE, "application/octet-stream")
    assert adapter._client.post.await_args.kwargs["data"]["process_options"] == "F"


@pytest.mark.asyncio
async def test_direct_service_requires_its_own_policy_support_and_rejects_snapshots(
    tmp_path, target
):
    options = {
        "query_mode": "mix",
        "context_policy": "protected_text_kg",
        "connection_mode": "direct_service",
        "service_url": "https://example.invalid",
    }
    document = _document(tmp_path / "source")
    adapter = target(capabilities=None)
    with pytest.raises(RuntimeError, match="prerequisite.*protected_text_kg"):
        await adapter.prepare(document, _config(tmp_path / "work", options))
    adapter._post_json.assert_not_awaited()
    supported = target()
    with pytest.raises(ValueError, match="unverified direct service"):
        await supported.prepare(
            document, _config(tmp_path / "external", options, snapshot=_fresh())
        )
    supported._connect_direct_service.assert_not_awaited()


@pytest.mark.parametrize(
    ("mode", "key"),
    [
        (mode, key)
        for mode in ("naive", "mix")
        for key in (
            "query_mode",
            "context_policy",
            "max_total_tokens",
            "protected_text_tokens",
        )
    ]
    + [
        ("mix", "schema_version"),
        ("mix", "user_query"),
        ("mix", "system_prompt"),
        ("mix", "final_prompt"),
        ("mix", "max_entity_tokens"),
        ("mix", "max_relation_tokens"),
        ("mix", "answer_cache_hit"),
        ("mix", "retrieval_candidate_k"),
        ("mix", "chunk_top_k"),
        ("mix", "enable_rerank"),
    ],
)
@pytest.mark.asyncio
async def test_target_trace_drift_does_not_produce_evidence_or_a_second_query(
    tmp_path, target, mode, key
):
    adapter = target()
    prepared = await adapter.prepare(
        _document(tmp_path / "source"),
        _config(tmp_path / "work", {"query_mode": mode}),
    )
    response = _response(adapter)
    response["evaluation_trace"][key] = (
        True if key == "answer_cache_hit" else "different"
    )
    adapter._post_json.return_value = response
    result = await adapter.query(prepared, REQUEST)
    adapter._post_json.assert_awaited_once()
    assert result.trace.final_context.observation_status == ObservationStatus.CORRUPTED
    assert result.trace.answer.content == "25%"
    assert result.telemetry["query_execution"] == "conflict"


@pytest.mark.parametrize(
    "field",
    [
        "context_policy",
        "protected_text_tokens",
        "user_query",
        "answer_cache_hit",
        "system_prompt",
        "final_prompt",
        "max_entity_tokens",
        "max_relation_tokens",
    ],
)
@pytest.mark.asyncio
async def test_absent_policy_proof_is_not_ordinary_retrieval_loss(
    tmp_path, target, field
):
    adapter = target()
    prepared = await adapter.prepare(
        _document(tmp_path / "source"),
        _config(
            tmp_path / "work",
            {"query_mode": "mix", "context_policy": "protected_text_kg"},
        ),
    )
    response = _response(adapter)
    del response["evaluation_trace"][field]
    adapter._post_json.return_value = response
    result = await adapter.query(prepared, REQUEST)
    assert result.trace.final_context.observation_status == ObservationStatus.CORRUPTED
    assert result.trace.answer.content == "25%"
    assert result.telemetry["query_execution"] == "unverified"


@pytest.mark.parametrize("kind", ["empty", "no-keywords", "retrieval-only", "spurious"])
@pytest.mark.asyncio
async def test_prompt_and_cache_bypass_require_a_native_reason(tmp_path, target, kind):
    adapter = target()
    prepared = await adapter.prepare(
        _document(tmp_path / "source"),
        _config(tmp_path / "work", {"query_mode": "mix"}),
    )
    request = REQUEST.model_copy(update={"generate_answer": kind != "retrieval-only"})
    response = _response(adapter)
    trace = response["evaluation_trace"]
    del trace["answer_cache_hit"]
    trace.update(system_prompt=None, final_prompt=None)
    if request.generate_answer:
        if kind != "spurious":
            response["response"] = (
                "Sorry, I'm not able to provide an answer to that question.[no-context]"
            )
        if kind == "no-keywords":
            trace.update(
                status="unobserved", reason="No keywords available for retrieval"
            )
            del trace["retrieval_stages"], trace["final_context"], trace["kg_context"]
        else:
            trace.update(final_context="", kg_context={})
            trace["retrieval_stages"] = dict.fromkeys(trace["retrieval_stages"], [])
    adapter._post_json.return_value = response
    result = await adapter.query(prepared, request)
    adapter._post_json.assert_awaited_once()
    payload = adapter._post_json.await_args.args[1]
    for key, value in (("max_entity_tokens", 6000), ("max_relation_tokens", 8000)):
        assert payload[key] == prepared.effective_config[key] == value
    expected = "unverified" if kind == "spurious" else "verified"
    assert result.telemetry["query_execution"] == expected


@pytest.mark.parametrize(
    "stage", ["raw_retrieval", "ranked_retrieval", "final_context"]
)
@pytest.mark.asyncio
async def test_missing_stage_is_unobserved_and_keeps_catalog(tmp_path, target, stage):
    adapter = target()
    prepared = await adapter.prepare(
        _document(tmp_path / "source"),
        _config(tmp_path / "work", {"query_mode": "local"}),
    )
    response = _response(adapter)
    del response["evaluation_trace"]["retrieval_stages"][stage]
    adapter._post_json.return_value = response
    result = assert_unified_observation_tck(
        await adapter.query(prepared, REQUEST),
        adapter_id="lightrag",
        system_id="lightrag",
        case_id=REQUEST.case_id,
    )
    assert result.telemetry["query_execution"] == "verified"
    assert (
        getattr(result.trace, stage).observation_status == ObservationStatus.UNOBSERVED
    )
    assert (
        result.trace.ingestion_catalog.observation_status == ObservationStatus.OBSERVED
    )


def _gold(document):
    return BenchmarkGoldV2(
        gold_id="gold",
        gold_revision_id="g-1",
        case_id=REQUEST.case_id,
        case_revision_id="c-1",
        source_identity=BenchmarkSourceIdentityV2(
            document_id=document.document_id,
            source_sha256=SOURCE_SHA,
            canonical_schema_version="1.3",
            canonical_digest="c" * 64,
            canonical_catalog_sha256=document.canonical_catalog_sha256,
            parser_identity="fixture-parser/1",
            canonicalizer_identity="fixture-canonicalizer/1",
            configuration_digest="d" * 64,
        ),
        answer=BenchmarkAnswerV2(kind=BenchmarkAnswerKindV2.TEXT, canonical="25%"),
        evidence=(
            BenchmarkEvidenceV2(
                evidence_id="proof",
                document_id=document.document_id,
                canonical_object_id=BLOCK,
                role=BenchmarkEvidenceRoleV2.REQUIRED,
                canonical_object_type=CanonicalObjectType.PARAGRAPH,
                source_spans=(
                    SourceSpan(
                        part="word/document.xml", coordinates={"body_ordinal": 0}
                    ),
                ),
                canonical_value=CONTENT,
                canonical_witness_sha256=_sha(CONTENT),
            ),
        ),
        mses_paths=(
            BenchmarkMsesPathV2(
                path_id="path",
                clauses=(
                    BenchmarkMsesClauseV2(clause_id="first", alternatives=("proof",)),
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    "case",
    [
        "no-recall",
        "no-lineage",
        "graph-only",
        "truncated",
        "unknown-id",
        "missing",
        "forged",
    ],
)
@pytest.mark.asyncio
async def test_unknown_graph_or_source_coverage_never_scores_as_a_miss(
    tmp_path, target, case
):
    adapter = target(lineage=case != "no-lineage")
    document = _document(tmp_path / "source")
    prepared = await adapter.prepare(
        document, _config(tmp_path / "work", {"query_mode": "global"})
    )
    response = _response(adapter)
    trace = response["evaluation_trace"]
    stages = trace["retrieval_stages"]
    stages["dropped_chunks"] = stages.pop("final_context")
    stages["final_context"] = []
    kg = trace["kg_context"]
    if case in {"no-recall", "no-lineage"}:
        kg["dropped_entities"] = kg.pop("retained_entities")
        kg["retained_entities"] = []
        kg["dropped_relations"] = kg.pop("retained_relations")
        kg["retained_relations"] = []
    if case == "truncated":
        kg["retained_relations"][0]["source_ids_truncated"] = True
    if case == "unknown-id":
        kg["retained_relations"][0]["source_chunk_ids"] = ["unranked"]
    if case == "missing":
        kg["retained_relations"][0]["source_chunk_ids"] = []
    trace["final_context"] = "\n".join(
        row["content"] for row in kg["retained_entities"] + kg["retained_relations"]
    )
    trace["system_prompt"] = "prompt with " + trace["final_context"]
    trace["final_prompt"] = "\n\n".join(
        [trace["system_prompt"], "---User Query---", REQUEST.question]
    )
    if case == "forged":
        kg["retained_entities"][0]["content"] = "tampered"
    adapter._post_json.return_value = response
    result = assert_unified_observation_tck(
        await adapter.query(prepared, REQUEST),
        adapter_id="lightrag",
        system_id="lightrag",
        case_id=REQUEST.case_id,
    )
    observed = result.trace.final_context
    proof = stage_proof(_gold(document), result.trace, observed, cutoff=None).public
    if case == "no-recall":
        assert proof.status == EvaluationMetricStatus.OBSERVED
        assert proof.coverage_lower == proof.coverage_upper == 0
        return
    assert proof.status == EvaluationMetricStatus.UNAVAILABLE
    assert proof.coverage_lower == 0 and proof.coverage_upper == 1
    if case == "forged":
        assert observed.observation_status == ObservationStatus.CORRUPTED
    elif case == "graph-only":
        assert observed.completeness == ObservationCompleteness.COMPLETE
        assert len(result.trace.transformations) == 2
    elif case != "no-lineage":
        assert observed.completeness == ObservationCompleteness.PARTIAL
        assert observed.diagnostics["unobserved_kg_source_ranks"] == [2]
        assert observed.diagnostics["kg_context"] == kg


@pytest.mark.parametrize("truncated", (False, True))
@pytest.mark.asyncio
async def test_native_truncation_reaches_grading_and_both_review_axes(
    tmp_path, target, truncated, evaluate_native_result
):
    adapter = target()
    document = _document(tmp_path / "source")
    prepared = await adapter.prepare(
        document, _config(tmp_path / "work", {"query_mode": "naive"})
    )
    adapter._post_json.return_value = {
        **_response(adapter), "response_truncated": truncated
    }
    result = await adapter.query(prepared, REQUEST)
    adapter._post_json.assert_awaited_once()
    case = evaluate_native_result(result, _gold(document), adapter_id="lightrag", depth=20)
    summary = run_review_summary_api_view(
        run_id="native-trace",
        cases=[case],
        case_reviews=CaseReviewStore(tmp_path / "correctness"),
        answer_support_reviews=AnswerSupportReviewStore(tmp_path / "support"),
    )
    assert result.trace.answer.content == "25%"
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1
    assert summary["correctness"]["cases"][0]["reviewable"] == (not truncated)
    assert summary["answer_support"]["cases"][0]["reviewable"] == (not truncated)
    if truncated:
        assert result.trace.answer.completeness == ObservationCompleteness.TRUNCATED
        assert result.trace.answer.reason
        assert result.trace.answer.diagnostics["stop_reason"] == "length"
        assert case.answer_judgment.status == "unavailable"
        assert case.answer_judgment.value is None
        assert case.evaluation.failure.kind == FailureKind.UNOBSERVABLE
        assert summary["correctness"]["counts"]["unavailable"] == 1
    else:
        assert result.trace.answer.completeness == ObservationCompleteness.COMPLETE
        assert case.answer_judgment.value == "correct"
        assert case.evaluation.failure is None
        assert summary["correctness"]["counts"]["correct"] == 1


@pytest.mark.parametrize("mode", ("direct", "malformed-trace", "missing-stages"))
@pytest.mark.parametrize("truncated", (False, True))
@pytest.mark.asyncio
async def test_answer_only_paths_preserve_stop_metadata_and_never_invent_support(
    tmp_path, target, evaluate_native_result, mode, truncated
):
    adapter = target()
    document = _document(tmp_path / "source")
    options = {"query_mode": "naive"}
    if mode == "direct":
        adapter._client = AsyncMock()
        options.update(connection_mode="direct_service", service_url="https://example.invalid")
    prepared = await adapter.prepare(document, _config(tmp_path / "work", options))
    response = {"response": "25%", "response_truncated": truncated}
    if mode == "malformed-trace":
        response["evaluation_trace"] = "not a trace"
    adapter._post_json.return_value = response
    result = await adapter.query(prepared, REQUEST)
    adapter._post_json.assert_awaited_once()
    case = evaluate_native_result(result, _gold(document), adapter_id="lightrag", depth=20)
    assert result.trace.answer.content == "25%"
    assert case.answer_judgment.value == (None if truncated else "correct")
    assert can_review_answer(case) == (not truncated)
    assert support_unavailable_reason(case) == (
        "answer_unavailable" if truncated else "context_unobserved"
    )


@pytest.mark.asyncio
async def test_invalid_truncation_marker_cannot_certify_answer_completeness(
    tmp_path, target, evaluate_native_result
):
    adapter = target()
    document = _document(tmp_path / "source")
    prepared = await adapter.prepare(
        document, _config(tmp_path / "work", {"query_mode": "naive"})
    )
    adapter._post_json.return_value = {**_response(adapter), "response_truncated": "true"}
    result = await adapter.query(prepared, REQUEST)
    case = evaluate_native_result(result, _gold(document), adapter_id="lightrag", depth=20)
    assert result.trace.answer.content == "25%"
    assert result.trace.answer.completeness == ObservationCompleteness.UNKNOWN
    assert not can_review_answer(case)
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1


async def _retrieve_paragraph_prefix(tmp_path, target, *, depth, returned):
    fragments = ("Reve", "nue", " rose", " by", " 25", "%.")
    adapter = target(fragments=fragments)
    document = _document(tmp_path / "source")
    prepared = await adapter.prepare(
        document, _config(tmp_path / "work", {"query_mode": "naive"})
    )
    query = REQUEST.model_copy(
        update={"retrieval_candidate_k": depth, "final_context_k": depth}
    )
    response = _response(adapter, fragments[:returned])
    if not returned:
        response["evaluation_trace"]["kg_context"] = {}
    adapter._post_json.return_value = response
    result = await adapter.query(prepared, query)
    adapter._post_json.assert_awaited_once()
    return document, result


@pytest.mark.asyncio
async def test_native_retrieval_prefix(
    tmp_path, target, retrieval_window, check_retrieval_prefix
):
    depth, returned = retrieval_window
    document, result = await _retrieve_paragraph_prefix(
        tmp_path, target, depth=depth, returned=returned
    )
    check_retrieval_prefix(result, _gold(document), adapter_id="lightrag")


@pytest.mark.asyncio
async def test_over_limit_ranked_response_cannot_prove_exhaustion(tmp_path, target):
    _, result = await _retrieve_paragraph_prefix(tmp_path, target, depth=1, returned=2)
    assert result.trace.ranked_retrieval.observation_status == ObservationStatus.CORRUPTED
    assert not result.trace.ranked_retrieval.proves_prefix(5)


async def _score_split_paragraph(tmp_path, target, fragments):
    adapter = target(fragments=fragments)
    document = _document(tmp_path / "source")
    prepared = await adapter.prepare(
        document, _config(tmp_path / "work", {"query_mode": "naive"})
    )
    adapter._post_json.return_value = _response(adapter, fragments)
    result = assert_unified_observation_tck(
        await adapter.query(prepared, REQUEST),
        adapter_id="lightrag",
        system_id="lightrag",
        case_id=REQUEST.case_id,
    )
    adapter._post_json.assert_awaited_once()
    assert len(result.trace.ranked_retrieval.items) == len(fragments)
    scored = evaluate_unified_trace(
        _gold(document),
        result.trace,
        profile=EvaluationProfile(
            candidate_cutoff=20,
            ranked_cutoffs=(1, 3, 5),
            ranked_mrr_cutoff=5,
            context_budget=4096,
        ),
    )
    return result.trace, scored


@pytest.mark.parametrize(
    ("fragments", "status", "lower_bound"),
    [
        (("e", "rewritten"), ReverseMappingStatus.UNSUPPORTED, 0),
        (("Revenue ", "e"), ReverseMappingStatus.PARTIAL, 0.4),
    ],
)
@pytest.mark.asyncio
async def test_unlocatable_partial_paragraph_does_not_prove_parser_loss(
    tmp_path, target, fragments, status, lower_bound
):
    trace, scored = await _score_split_paragraph(tmp_path, target, fragments)
    for name in (
        "ranked_evidence_coverage@5",
        "ranked_complete_evidence_recall@5",
        "ranked_complete_evidence_mrr@5",
    ):
        assert scored.metric(name).status == EvaluationMetricStatus.UNAVAILABLE
        assert scored.metric(name).value is None
    assert scored.failure.kind == FailureKind.UNOBSERVABLE
    coverage = scored.metric("ranked_evidence_coverage@5")
    assert (coverage.lower_bound, coverage.upper_bound) == (lower_bound, 1)
    assert trace.canonical_mapping_records[0].reverse_mapping_status == status


@pytest.mark.asyncio
async def test_verified_paragraph_fragments_complete_gold_only_at_second_rank(
    tmp_path, target
):
    trace, scored = await _score_split_paragraph(
        tmp_path, target, ("Revenue ", "rose by 25%.")
    )
    assert scored.metric("ranked_evidence_coverage@1").value == 0.4
    assert scored.metric("ranked_complete_evidence_recall@1").value == 0
    assert scored.metric("ranked_evidence_coverage@5").value == 1
    assert scored.metric("ranked_complete_evidence_recall@5").value == 1
    assert scored.metric("ranked_complete_evidence_mrr@5").value == 0.5
    assert scored.failure is None
    assert trace.canonical_mapping_records[0].native_chunk_ids == ("chunk-1", "chunk-2")
    assert [edge.coverage_status.value for edge in trace.provenance_edges] == [
        "partial", "partial"
    ]


def _fresh():
    return IndexSnapshotRequestV2(
        preparation_mode="fresh_build",
        registration_digest="sha256:" + "1" * 64,
        source_run_id="source-run",
        source_round=1,
    )


@pytest.mark.parametrize(
    "drift", ["none", "bytes", "target", "model", "build", "source"]
)
@pytest.mark.asyncio
async def test_adapter_reopens_staged_index_without_native_upload(
    tmp_path, target, monkeypatch, drift
):
    import shutil

    options = {
        "query_mode": "mix",
        "model": {"llm_model": "extract:v1", "embedding_model": "embed:v1"},
    }
    document = _document(tmp_path / "source")
    fresh = await target().prepare(
        document, _config(tmp_path / "first", options, snapshot=_fresh())
    )
    receipt = fresh.ingestion_receipt
    assert receipt.details["preparation_mode"] == "fresh_build"
    assert (
        receipt.details["target_source_digest"]
        == fresh.effective_config["target_source_digest"]
    )
    assert receipt.details["tokenizer"]["model"] == "gpt-4o-mini"
    assert receipt.details["evaluation_capabilities"] == CAPABILITIES
    work = tmp_path / "second"
    shutil.copytree(tmp_path / "first" / "storage", work / "storage")
    mount = _fresh().model_copy(
        update={
            "preparation_mode": "snapshot_mount",
            "source_receipt_digest": receipt.receipt_digest,
            "index_build_config_digest": receipt.details["index_build_config_digest"],
            "index_artifact_digest": receipt.index_artifact_digest,
        }
    )
    options.update(
        query_mode="hybrid",
        context_policy="protected_text_kg",
        protected_text_tokens=500,
        generation={"user_prompt": "answer briefly", "temperature": 0.4},
    )
    if drift == "bytes":
        (work / "storage" / "eval_index" / "graph.graphml").write_text("modified")
    elif drift == "target":
        monkeypatch.setattr(
            adapter_module,
            "package_source_digest",
            lambda *a, **kw: "sha256:" + "f" * 64,
        )
    elif drift == "model":
        monkeypatch.setattr(
            adapter_module,
            "ollama_model_artifacts",
            AsyncMock(
                return_value={
                    "llm": {"verified": True, "resolved_digest": "sha256:" + "d" * 64},
                    "embedding": {
                        "verified": True,
                        "resolved_digest": "sha256:" + "c" * 64,
                    },
                }
            ),
        )
    elif drift == "build":
        options["entity_extraction_instruction_profile"] = "structured_fidelity"
    elif drift == "source":
        (tmp_path / "source" / "source.docx").write_bytes(b"modified")
    adapter = target()
    config = _config(work, options, snapshot=mount)
    if drift == "none":
        mounted = await adapter.prepare(document, config)
        assert (
            mounted.runtime_profile.configuration_digest
            != fresh.runtime_profile.configuration_digest
        )
        assert mounted.ingestion_receipt.ingested_documents == 0
        assert (
            mounted.ingestion_receipt.index_artifact_digest
            == receipt.index_artifact_digest
        )
        assert (
            mounted.ingestion_receipt.details["source_receipt_digest"]
            == receipt.receipt_digest
        )
        assert (
            mounted.ingestion_receipt.details["snapshot_key"]
            == receipt.details["snapshot_key"]
        )
        adapter._post_json.return_value = _response(adapter)
        result = await adapter.query(mounted, REQUEST)
        assert result.trace.ingestion_catalog.items[0].content == CONTENT
        assert result.trace.final_context.items[-1].provenance_edge_ids
        adapter._post_json.assert_awaited_once()
    else:
        with pytest.raises(
            ValueError, match="index_artifact_digest|configuration|checksum"
        ):
            await adapter.prepare(document, config)
        if drift == "bytes":
            adapter._start_server.assert_not_awaited()
        adapter._post_json.assert_not_awaited()
    adapter._post_document.assert_not_awaited()
    adapter._wait_for_ingestion.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_requires_verified_extraction_model(
    tmp_path, target, monkeypatch
):
    adapter = target()
    monkeypatch.setattr(
        adapter_module,
        "ollama_model_artifacts",
        AsyncMock(
            return_value={
                "embedding": {"resolved_digest": "sha256:" + "c" * 64, "verified": True}
            }
        ),
    )
    with pytest.raises(RuntimeError, match="verified KG extraction model"):
        await adapter.prepare(
            _document(tmp_path / "source"),
            _config(tmp_path / "work", {"query_mode": "mix"}, snapshot=_fresh()),
        )
    adapter._post_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_release_version_cannot_mask_target_source_drift(
    tmp_path, target
):
    adapter = target()
    options = {
        "query_mode": "mix",
        "expected_target_source_digest": "sha256:" + "9" * 64,
    }
    with pytest.raises(RuntimeError, match="target source digest differs"):
        await adapter.prepare(
            _document(tmp_path / "source"), _config(tmp_path / "work", options)
        )
    adapter._start_server.assert_not_awaited()
    adapter._post_document.assert_not_awaited()
    adapter._post_json.assert_not_awaited()
    with pytest.raises(ValueError, match="direct service cannot verify"):
        resolve_config(
            {
                **options,
                "connection_mode": "direct_service",
                "service_url": "https://example.invalid",
            }
        )
