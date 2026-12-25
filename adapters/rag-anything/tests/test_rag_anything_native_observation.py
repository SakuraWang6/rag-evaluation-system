from __future__ import annotations

import hashlib
import json
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.authoring.canonical import DocxCanonicalizer
from rag_eval.contracts.benchmark import (
    BenchmarkAnswerKindV2,
    BenchmarkAnswerV2,
    BenchmarkEvidenceRoleV2,
    BenchmarkEvidenceV2,
    BenchmarkGoldV2,
    BenchmarkMsesClauseV2,
    BenchmarkMsesPathV2,
    BenchmarkSourceIdentityV2,
    native_canonical_catalog_bytes,
)
from rag_eval.contracts.canonical import (
    CanonicalDocument,
    CanonicalObject,
    CanonicalObjectType,
    SourceSpan,
)
from rag_eval.contracts.native import (
    NativeQueryV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import (
    AdapterRunResultV2,
    MappingDiagnosticStatus,
    ObservationCompleteness,
    ObservationStatus,
    ReverseMappingStatus,
)
from rag_eval.evaluation.unified.models import (
    EvaluationMetricStatus,
    EvaluationProfile,
    FailureKind,
    UnifiedEvaluationResult,
)
from rag_eval.evaluation.unified.scorer import evaluate_unified_trace
from rag_eval.review_policy import can_review_answer, support_unavailable_reason
from rag_eval.runs.plans import digest_json
from rag_eval_rag_anything_adapter.adapter import (
    OfficialRAGAnythingRuntime,
    RAGAnythingAdapter,
)
from rag_eval_rag_anything_adapter.native_observation import (
    RuntimeIngestionCapture,
    RuntimeQueryCapture,
    build_native_observation_snapshot,
    build_native_run_result_v2,
)


def _sha(value: str | bytes) -> str:
    payload = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(payload).hexdigest()


def _canonical_record(
    *,
    document_id: str,
    source_sha256: str,
    object_id: str,
    witness: str,
    ordinal: int,
    object_type: str = "paragraph",
) -> dict[str, object]:
    return {
        "object_id": object_id,
        "document_id": document_id,
        "object_type": object_type,
        "representation_status": "complete",
        "document_order": ordinal,
        "canonical_value": witness,
        "provenance": {
            "source_sha256": source_sha256,
            "parser_identity": "python-docx/fixture",
            "canonicalizer_identity": "rag-eval-authoring-canonicalizer/5",
            "configuration_digest": "a" * 64,
            "extraction_method": "fixture",
            "source_spans": [
                {
                    "coordinate_system": "ooxml-structural-v1",
                    "part": "word/document.xml",
                    "coordinates": {"body_ordinal": ordinal},
                }
            ],
            "derived_from_object_ids": [],
        },
    }


def _write_native_inputs(
    tmp_path: Path, *, duplicate: bool = False, second_witness: str = "gamma"
) -> tuple[
    ResolvedAdapterConfigV2, OriginalDocumentV2, RuntimeIngestionCapture
]:
    source = tmp_path / "source"
    source.mkdir()
    docx = source / "source.docx"
    docx.write_bytes(b"native-docx-fixture")
    source_sha256 = _sha(docx.read_bytes())
    full_text = (
        "prefix alpha beta gamma suffix alpha beta gamma"
        if duplicate
        else "prefix alpha beta gamma suffix"
    )
    records = [
        _canonical_record(
            document_id="doc-1",
            source_sha256=source_sha256,
            object_id="paragraph-1",
            witness="alpha beta gamma",
            ordinal=1,
        ),
        _canonical_record(
            document_id="doc-1",
            source_sha256=source_sha256,
            object_id="paragraph-2",
            witness=second_witness,
            ordinal=2,
        ),
        _canonical_record(
            document_id="doc-1",
            source_sha256=source_sha256,
            object_id="logical-cell-1",
            object_type="logical_cell",
            witness="beta",
            ordinal=3,
        ),
    ]
    sidecar = source / "canonical.jsonl"
    sidecar.write_text(
        "".join(
            json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
            for item in records
        ),
        encoding="utf-8",
    )
    return _native_inputs(docx, sidecar, document_id="doc-1", full_text=full_text)


def _native_inputs(docx: Path, sidecar: Path, *, document_id: str, full_text: str):
    context = ResolvedAdapterConfigV2(
        run_id="run-native",
        work_dir=str(docx.parent.parent / "work"),
        source_dir=str(docx.parent),
        platform_version="0.1.0",
        seed=0,
        repetition=1,
        adapter_config={},
        adapter_config_digest=digest_json({}),
    )
    document = OriginalDocumentV2(
        document_id=document_id,
        source_path=docx.name,
        source_sha256=_sha(docx.read_bytes()),
        original_name="source.docx",
        canonical_catalog_path=sidecar.name,
        canonical_catalog_sha256=_sha(sidecar.read_bytes()),
    )
    capture = RuntimeIngestionCapture(
        chunks={
            "chunk-a": {
                "content": "alpha beta ",
                "full_doc_id": document_id,
                "chunk_order_index": 0,
                "tokens": 3,
                "file_path": "source.docx",
            },
            "chunk-b": {
                "content": "beta gamma",
                "full_doc_id": document_id,
                "chunk_order_index": 1,
                "tokens": 2,
                "file_path": "source.docx",
            },
        },
        full_documents={document_id: full_text},
        storage_identity="JsonKVStorage",
    )
    return context, document, capture


def _snapshot(context, document, ingestion):
    return build_native_observation_snapshot(
        document=document,
        source_dir=Path(context.source_dir),
        capture=ingestion,
        runtime_config={"query_mode": "naive", "parser": "mineru"},
        system_version="1.3.1",
        core_version="1.4.16",
        adapter_version="0.1.0",
    )


async def _prepare_direct(
    adapter: RAGAnythingAdapter,
    context: ResolvedAdapterConfigV2,
    document: OriginalDocumentV2,
    config: dict[str, object],
) -> PreparedSystemV2:
    return await adapter.prepare(
        document,
        ResolvedAdapterConfigV2(
            run_id=context.run_id,
            work_dir=context.work_dir,
            source_dir=context.source_dir,
            platform_version=context.platform_version,
            seed=context.seed,
            repetition=context.repetition,
            adapter_config=config,
            adapter_config_digest=digest_json(config),
        ),
    )


def _query(case_id: str = "case-1") -> NativeQueryV2:
    return NativeQueryV2(
        case_id=case_id,
        question="What is the latency?",
        generate_answer=True,
        retrieval_candidate_k=20,
        final_context_k=5,
        max_context_tokens=12000,
        generation_options={},
    )


class ObservedRuntime:
    system_version = "1.3.1"
    core_version = "1.4.16"

    def __init__(
        self, ingestion: RuntimeIngestionCapture, *, truncated: bool | None = False
    ) -> None:
        self.ingestion = ingestion
        self.truncated = truncated
        self.model_digests = {"llm": "sha256:model"}
        self.prompt_digests = {"raganything_prompt_sources": "sha256:prompt"}
        self.query_calls = 0

    async def process_document(self, _path: Path, **_kwargs) -> None:
        return None

    async def insert_text(self, _content: str, **_kwargs) -> None:
        return None

    async def observe_ingestion_catalog(self) -> RuntimeIngestionCapture:
        return self.ingestion

    async def query_with_observation(self, *_args, **_kwargs) -> RuntimeQueryCapture:
        self.query_calls += 1
        candidates = [
            {"id": "chunk-b", "content": "beta gamma", "distance": 0.91},
            {"id": "chunk-a", "content": "alpha beta ", "distance": 0.73},
        ]
        return RuntimeQueryCapture.observed(
            answer="42 ms",
            candidate_items=candidates,
            query_result={
                "status": "success",
                "data": {
                    "chunks": [
                        {
                            "chunk_id": "chunk-b",
                            "content": "beta gamma",
                            "file_path": "source.docx",
                            "reference_id": "1",
                        },
                        {
                            "chunk_id": "chunk-a",
                            "content": "alpha beta ",
                            "file_path": "source.docx",
                            "reference_id": "1",
                        },
                    ]
                },
                "metadata": {"query_mode": "naive"},
                "llm_response": {
                    "content": "42 ms",
                    **({"truncated": self.truncated} if self.truncated is not None else {}),
                    "is_streaming": False,
                    "response_iterator": None,
                },
            },
            candidate_cutoff=5,
            query_parameters={
                "mode": "naive",
                "enable_rerank": False,
                "chunk_top_k": 5,
            },
        )

    async def query(self, *_args, **_kwargs) -> str:
        raise AssertionError("the adapter must not execute a second answer-only query")

    async def close(self) -> None:
        return None


async def _capture_one_native_query(*, rerank=False, truncated=False):
    class VectorStore:
        def __init__(self) -> None:
            self.calls = 0

        async def query(self, _query: str, top_k: int, query_embedding=None):
            del query_embedding
            self.calls += 1
            assert top_k == 5
            return [{"id": "chunk-1", "content": "exact", "distance": 0.9}]

    class Core:
        def __init__(self) -> None:
            self.chunks_vdb = VectorStore()
            self.calls = 0

        async def aquery_llm(self, query, param, system_prompt=None):
            del system_prompt
            self.calls += 1
            candidates = await self.chunks_vdb.query(query, top_k=param.chunk_top_k)
            return {
                "status": "success",
                "data": {
                    "chunks": [
                        {
                            "chunk_id": candidates[0]["id"],
                            "content": candidates[0]["content"],
                        }
                    ]
                },
                "metadata": {"query_mode": param.mode},
                "llm_response": {
                    "content": "native answer",
                    "truncated": truncated,
                    "is_streaming": False,
                    "response_iterator": None,
                },
            }

        async def aquery(self, query, param, system_prompt=None):
            result = await self.aquery_llm(query, param, system_prompt)
            return result["llm_response"]["content"]

    class NativeRAG:
        def __init__(self) -> None:
            self.lightrag = Core()

        async def aquery(self, question, mode="mix", **kwargs):
            param = SimpleNamespace(
                mode=mode,
                enable_rerank=rerank,
                chunk_top_k=kwargs["chunk_top_k"],
            )
            return await self.lightrag.aquery(question, param)

    rag = NativeRAG()
    runtime = OfficialRAGAnythingRuntime(
        rag,
        system_version="1.3.1",
        core_version="1.4.16",
        model_digests={},
        prompt_digests={},
        output_dir=Path("unused"),
        parse_timeout_seconds=1,
    )

    capture = await runtime.query_with_observation(
        "question",
        mode="naive",
        generate_answer=True,
        options={"chunk_top_k": 5, "vlm_enhanced": False},
    )

    assert rag.lightrag.calls == 1
    assert rag.lightrag.chunks_vdb.calls == 1
    return capture


@pytest.mark.asyncio
async def test_native_query_hook_captures_one_execution_without_changing_answer() -> None:
    capture = await _capture_one_native_query()
    assert capture.answer == "native answer"
    assert capture.observation_status == ObservationStatus.OBSERVED
    assert [item["id"] for item in capture.candidate_items] == ["chunk-1"]
    assert capture.query_result["llm_response"]["content"] == capture.answer


@pytest.mark.asyncio
async def test_unobservable_reranking_retains_same_execution_truncation(tmp_path) -> None:
    capture = await _capture_one_native_query(rerank=True, truncated=True)
    result = build_native_run_result_v2(
        snapshot=_snapshot(*_write_native_inputs(tmp_path)),
        case_id="case-1",
        capture=capture,
        generate_answer=True,
        adapter_version="0.1.0",
    )
    assert result.trace.ranked_retrieval.observation_status == ObservationStatus.UNOBSERVED
    assert result.trace.answer.content == "native answer"
    assert result.trace.answer.completeness == ObservationCompleteness.TRUNCATED


@pytest.mark.asyncio
async def test_native_query_observation_failure_does_not_change_answer() -> None:
    class Uncopyable:
        def __deepcopy__(self, _memo):
            raise TypeError("fixture cannot be copied")

    class VectorStore:
        def __init__(self) -> None:
            self.calls = 0

        async def query(self, _query: str, top_k: int, query_embedding=None):
            del query_embedding
            self.calls += 1
            return [{"id": "chunk-1", "content": "exact", "distance": 0.9}]

    class Core:
        def __init__(self) -> None:
            self.chunks_vdb = VectorStore()
            self.calls = 0

        async def aquery_llm(self, query, param, system_prompt=None):
            del system_prompt
            self.calls += 1
            candidates = await self.chunks_vdb.query(query, top_k=param.chunk_top_k)
            return {
                "status": "success",
                "data": {"chunks": candidates},
                "llm_response": {"content": "native answer"},
                "observer_hostile_value": Uncopyable(),
            }

        async def aquery(self, query, param, system_prompt=None):
            result = await self.aquery_llm(query, param, system_prompt)
            return result["llm_response"]["content"]

    class NativeRAG:
        def __init__(self) -> None:
            self.lightrag = Core()

        async def aquery(self, question, mode="mix", **kwargs):
            param = SimpleNamespace(
                mode=mode,
                enable_rerank=False,
                chunk_top_k=kwargs["chunk_top_k"],
            )
            return await self.lightrag.aquery(question, param)

    rag = NativeRAG()
    runtime = OfficialRAGAnythingRuntime(
        rag,
        system_version="1.3.1",
        core_version="1.4.16",
        model_digests={},
        prompt_digests={},
        output_dir=Path("unused"),
        parse_timeout_seconds=1,
    )

    capture = await runtime.query_with_observation(
        "question",
        mode="naive",
        generate_answer=True,
        options={"chunk_top_k": 5, "vlm_enhanced": False},
    )

    assert capture.answer == "native answer"
    assert capture.observation_status == ObservationStatus.CORRUPTED
    assert capture.answer_observation.completeness == ObservationCompleteness.UNKNOWN
    assert capture.reason == "native query observation capture failed: aquery_llm_capture:TypeError"
    assert rag.lightrag.calls == 1
    assert rag.lightrag.chunks_vdb.calls == 1


async def _observe_paragraphs(
    monkeypatch: pytest.MonkeyPatch,
    context: ResolvedAdapterConfigV2,
    document: OriginalDocumentV2,
    ingestion: RuntimeIngestionCapture,
    *,
    truncated: bool | None = False,
) -> AdapterRunResultV2:
    runtime = ObservedRuntime(ingestion, truncated=truncated)

    async def create(*_args, **_kwargs):
        return runtime

    monkeypatch.setattr(OfficialRAGAnythingRuntime, "create", create)
    adapter = RAGAnythingAdapter()
    prepared = await _prepare_direct(
        adapter, context, document, {"query_mode": "naive"}
    )
    result = await adapter.query(prepared, _query())

    assert prepared.ingestion_receipt.details["native_observation"][
        "observation_status"
    ] == "observed"
    assert result.trace.answer.content == "42 ms"
    observed = AdapterRunResultV2.model_validate(result)
    assert_unified_observation_tck(
        observed,
        adapter_id="rag-anything",
        system_id="rag-anything",
        case_id="case-1",
    )
    assert observed.trace.raw_retrieval.observation_status == ObservationStatus.OBSERVED
    assert observed.trace.ranked_retrieval.proves_prefix(5)
    assert observed.trace.final_context.observation_status == ObservationStatus.OBSERVED
    assert runtime.query_calls == 1
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "truncated, expected",
    [pytest.param(None, "unknown", id="no-marker"), pytest.param(False, "complete", id="complete")],
)
async def test_native_answer_grading_requires_completion_evidence(
    monkeypatch, tmp_path, evaluate_native_result, truncated, expected
):
    context, document, ingestion = _write_native_inputs(tmp_path)
    result = await _observe_paragraphs(
        monkeypatch, context, document, ingestion, truncated=truncated
    )
    case = evaluate_native_result(
        result, _paragraph_gold(document), adapter_id="rag-anything", depth=5
    )
    complete = expected == ObservationCompleteness.COMPLETE
    assert result.trace.answer.completeness == expected
    assert case.answer_judgment.value == ("correct" if complete else None)
    assert can_review_answer(case) == complete
    assert support_unavailable_reason(case) == (None if complete else "answer_unavailable")
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1


@pytest.mark.asyncio
async def test_native_llm_response_preserves_truncation_and_retrieval(
    monkeypatch, tmp_path, evaluate_native_result
):
    context, document, ingestion = _write_native_inputs(tmp_path)
    result = await _observe_paragraphs(
        monkeypatch, context, document, ingestion, truncated=True
    )
    case = evaluate_native_result(
        result, _paragraph_gold(document), adapter_id="rag-anything", depth=5
    )
    assert result.trace.answer.content == "42 ms"
    assert result.trace.answer.completeness == ObservationCompleteness.TRUNCATED
    assert result.trace.answer.diagnostics["stop_reason"] == "length"
    assert case.answer_judgment.status == "unavailable"
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1


@pytest.mark.asyncio
async def test_adapter_emits_typed_native_trace_and_unions_split_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)
    observed = await _observe_paragraphs(monkeypatch, context, document, ingestion)
    mapping = {
        item.canonical_object_id: item for item in observed.trace.canonical_mapping_records
    }
    assert mapping["paragraph-1"].reverse_mapping_status == ReverseMappingStatus.COMPLETE
    assert mapping["paragraph-1"].native_chunk_ids == ("chunk-a", "chunk-b")
    assert (
        mapping["logical-cell-1"].reverse_mapping_status
        == ReverseMappingStatus.UNSUPPORTED
    )
    assert len(
        [
            edge
            for edge in observed.trace.provenance_edges
            if edge.canonical_object_id == "paragraph-1"
        ]
    ) == 2
    assert len(
        [
            edge
            for edge in observed.trace.provenance_edges
            if edge.native_chunk_id == "chunk-b"
        ]
    ) == 2
    assert all(
        edge.native_lineage_sha256 is not None
        for edge in observed.trace.provenance_edges
    )
    scored = _score_paragraph(document, observed)
    assert scored.metric("ranked_complete_evidence_mrr@5").value == 0.5


def _paragraph_gold(
    document: OriginalDocumentV2,
    *,
    item: CanonicalObject | None = None,
    source_identity: BenchmarkSourceIdentityV2 | None = None,
) -> BenchmarkGoldV2:
    value = item.canonical_value if item else "alpha beta gamma"
    spans = (
        item.provenance.source_spans
        if item
        else (SourceSpan(part="word/document.xml", coordinates={"body_ordinal": 1}),)
    )
    return BenchmarkGoldV2(
        gold_id="gold-1",
        gold_revision_id="gold-revision-1",
        case_id="case-1",
        case_revision_id="case-revision-1",
        source_identity=source_identity
        or BenchmarkSourceIdentityV2(
            document_id=document.document_id,
            source_sha256=document.source_sha256,
            canonical_schema_version="1.3",
            canonical_digest="c" * 64,
            canonical_catalog_sha256=document.canonical_catalog_sha256,
            parser_identity="python-docx/fixture",
            canonicalizer_identity="rag-eval-authoring-canonicalizer/5",
            configuration_digest="a" * 64,
        ),
        answer=BenchmarkAnswerV2(
            kind=BenchmarkAnswerKindV2.TEXT,
            canonical="42 ms",
        ),
        evidence=(
            BenchmarkEvidenceV2(
                evidence_id="evidence-1",
                document_id=document.document_id,
                canonical_object_id=item.object_id if item else "paragraph-1",
                role=BenchmarkEvidenceRoleV2.REQUIRED,
                canonical_object_type=item.object_type
                if item
                else CanonicalObjectType.PARAGRAPH,
                source_spans=spans,
                canonical_value=value,
                canonical_witness_sha256=_sha(value),
            ),
        ),
        mses_paths=(
            BenchmarkMsesPathV2(
                path_id="path-1",
                clauses=(
                    BenchmarkMsesClauseV2(
                        clause_id="clause-1",
                        alternatives=("evidence-1",),
                    ),
                ),
            ),
        ),
    )


def _authored_inputs(tmp_path: Path, style: str):
    source = tmp_path / "source"
    source.mkdir()
    docx = source / "source.docx"
    with zipfile.ZipFile(docx, "w") as package:
        package.writestr(
            zipfile.ZipInfo("word/document.xml"),
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body><w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
            "<w:r><w:t>alpha beta gamma</w:t></w:r></w:p></w:body></w:document>",
        )
    built = DocxCanonicalizer().canonicalize(
        source_path=docx,
        output_root=tmp_path / "snapshot",
        source_sha256=_sha(docx.read_bytes()),
        configuration_digest="a" * 64,
    )
    canonical = CanonicalDocument.model_validate(
        {
            "manifest": json.loads(built.contract_manifest_path.read_bytes()),
            "objects": [
                json.loads(line)
                for line in built.contract_objects_path.read_bytes().splitlines()
            ],
            "relations": [
                json.loads(line)
                for line in built.contract_relations_path.read_bytes().splitlines()
            ],
        }
    )
    sidecar = source / "canonical.jsonl"
    sidecar.write_bytes(native_canonical_catalog_bytes(canonical))
    return canonical, _native_inputs(
        docx, sidecar, document_id=built.document_id, full_text="alpha beta gamma"
    )


@pytest.mark.parametrize(
    ("style", "parent_type", "gold_type"),
    [
        ("Normal", "paragraph", "paragraph"),
        ("Normal", "paragraph", "text_span"),
        ("Heading1", "heading", "text_span"),
    ],
)
@pytest.mark.asyncio
async def test_authored_block_and_its_full_text_span_share_one_source_occurrence(
    monkeypatch, tmp_path, evaluate_native_result, style, parent_type, gold_type
):
    canonical, inputs = _authored_inputs(tmp_path, style)
    context, document, ingestion = inputs
    result = await _observe_paragraphs(monkeypatch, context, document, ingestion)
    manifest = canonical.manifest
    source_identity = BenchmarkSourceIdentityV2(
        document_id=manifest.document_id,
        source_sha256=manifest.source_sha256,
        canonical_schema_version=manifest.schema_version,
        canonical_digest=manifest.canonical_digest,
        canonical_catalog_sha256=document.canonical_catalog_sha256,
        parser_identity=manifest.parser_identity,
        canonicalizer_identity=manifest.canonicalizer_identity,
        configuration_digest=manifest.configuration_digest,
    )
    by_type = {item.object_type: item for item in canonical.objects}
    assert by_type[gold_type].gold_evidence_eligible
    gold = _paragraph_gold(
        document, item=by_type[gold_type], source_identity=source_identity
    )
    case = evaluate_native_result(result, gold, adapter_id="rag-anything", depth=5)
    assert case.evaluation.metric("ranked_evidence_coverage@5").value == 1
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value == 1
    assert case.evaluation.metric("ranked_complete_evidence_mrr@5").value == 0.5
    assert len(result.trace.ranked_retrieval.items) == 2
    assert {
        item.canonical_object_id: item.native_chunk_ids
        for item in result.trace.canonical_mapping_records
        if item.reverse_mapping_status == ReverseMappingStatus.COMPLETE
    } == {
        by_type[parent_type].object_id: ("chunk-a", "chunk-b"),
        by_type["text_span"].object_id: ("chunk-a", "chunk-b"),
    }


@pytest.mark.parametrize(
    ("field", "change"),
    [
        ("attributes", {"block_id": "other-block"}),
        ("coordinates", {"block_id": "other-block"}),
        ("coordinates", {"body_ordinal": 1}),
        ("span", {"part": "word/footnotes.xml"}),
        ("span", {"text_start": 1}),
        ("span", {"text_end": 10}),
        ("span", {"text_start": None, "text_end": None}),
    ],
)
def test_unverified_parent_and_span_cannot_share_a_parser_occurrence(
    tmp_path, field, change
):
    _, (context, document, ingestion) = _authored_inputs(tmp_path, "Normal")
    catalog = Path(context.source_dir) / document.canonical_catalog_path
    records = [json.loads(line) for line in catalog.read_bytes().splitlines()]
    child = next(item for item in records if item["object_type"] == "text_span")
    span = child["provenance"]["source_spans"][0]
    locations = {
        "attributes": child["attributes"],
        "coordinates": span["coordinates"],
        "span": span,
    }
    locations[field].update(change)
    catalog.write_text(
        "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
    )
    document = document.model_copy(
        update={"canonical_catalog_sha256": _sha(catalog.read_bytes())}
    )
    snapshot = _snapshot(context, document, ingestion)
    assert not snapshot.provenance_edges
    assert all(
        item.reverse_mapping_status == ReverseMappingStatus.UNSUPPORTED
        for item in snapshot.canonical_mapping_records
    )


def _score_paragraph(
    document: OriginalDocumentV2, observed: AdapterRunResultV2
) -> UnifiedEvaluationResult:
    return evaluate_unified_trace(
        _paragraph_gold(document),
        observed.trace,
        profile=EvaluationProfile(
            candidate_cutoff=20,
            ranked_cutoffs=(1, 3, 5),
            ranked_mrr_cutoff=5,
            context_budget=12000,
        ),
    )


def _retrieval_result(tmp_path, fragments, *, depth, returned):
    context, document, ingestion = _write_native_inputs(tmp_path)
    chunks = {
        f"part-{index}": {
            **ingestion.chunks["chunk-a"], "content": text, "chunk_order_index": index
        }
        for index, text in enumerate(fragments)
    }
    snapshot = _snapshot(context, document, replace(ingestion, chunks=chunks))
    rows = [(key, item["content"]) for key, item in chunks.items()][:returned]
    capture = RuntimeQueryCapture.observed(
        answer="42 ms",
        candidate_items=[{"id": key, "content": text} for key, text in rows],
        query_result={
            "data": {"chunks": [{"chunk_id": key, "content": text} for key, text in rows]}
        },
        candidate_cutoff=depth,
        query_parameters={"mode": "naive", "enable_rerank": False},
    )
    result = build_native_run_result_v2(
        snapshot=snapshot,
        case_id="case-1",
        capture=capture,
        generate_answer=True,
        adapter_version="0.1.0",
    )
    return document, result


def test_native_retrieval_prefix(tmp_path, retrieval_window, check_retrieval_prefix):
    depth, returned = retrieval_window
    document, result = _retrieval_result(
        tmp_path,
        ("al", "ph", "a b", "eta", " ga", "mma"),
        depth=depth,
        returned=returned,
    )
    check_retrieval_prefix(result, _paragraph_gold(document), adapter_id="rag-anything")


def test_cutoff_equal_to_the_entire_catalog_can_prove_full_credit(tmp_path):
    document, result = _retrieval_result(
        tmp_path, ("alpha beta gamma",), depth=1, returned=1
    )
    assert result.trace.ranked_retrieval.completeness == ObservationCompleteness.COMPLETE
    scored = _score_paragraph(document, result)
    assert scored.metric("ranked_complete_evidence_recall@5").value == 1
    assert scored.metric("ranked_complete_evidence_mrr@5").value == 1


def _assert_unavailable(scored: UnifiedEvaluationResult) -> None:
    for metric_id in (
        "ranked_evidence_coverage@5",
        "ranked_complete_evidence_recall@5",
        "ranked_complete_evidence_mrr@5",
    ):
        metric = scored.metric(metric_id)
        assert metric.status == EvaluationMetricStatus.UNAVAILABLE
        assert metric.value is None
    assert not scored.core_metrics_available
    assert scored.failure is not None
    assert scored.failure.kind == FailureKind.UNOBSERVABLE


@pytest.mark.parametrize(
    "full_documents",
    [
        {},
        {"doc-1": ""},
        {"doc-1": "prefix alpha beta gamma suffix alpha beta / beta gamma"},
    ],
    ids=["missing-stream", "empty-stream", "ambiguous-chunks"],
)
@pytest.mark.asyncio
async def test_complete_chunk_list_without_reliable_alignment_cannot_prove_absence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, full_documents: dict[str, str]
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)
    observed = await _observe_paragraphs(
        monkeypatch, context, document, replace(ingestion, full_documents=full_documents)
    )
    _assert_unavailable(_score_paragraph(document, observed))
    assert all(
        mapping.reverse_mapping_status == ReverseMappingStatus.UNSUPPORTED
        for mapping in observed.trace.canonical_mapping_records
    )


@pytest.mark.asyncio
async def test_unlocated_chunk_keeps_verified_union_but_cannot_certify_other_ranks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)
    extra_chunk = dict(
        ingestion.chunks["chunk-a"], content="beta", chunk_order_index=2
    )
    capture = replace(
        ingestion,
        chunks={**ingestion.chunks, "chunk-c": extra_chunk},
        full_documents={"doc-1": "prefix alpha beta gamma suffix beta"},
    )
    observed = await _observe_paragraphs(monkeypatch, context, document, capture)
    scored = _score_paragraph(document, observed)
    assert scored.metric("ranked_evidence_coverage@5").value == 1
    assert scored.metric("ranked_complete_evidence_recall@5").value == 1
    assert (
        scored.metric("ranked_evidence_coverage@1").status
        == EvaluationMetricStatus.UNAVAILABLE
    )
    assert scored.failure is None


@pytest.mark.asyncio
async def test_unique_aligned_chunks_can_prove_a_real_parser_miss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)
    capture = replace(ingestion, full_documents={"doc-1": "alpha beta / beta gamma"})
    observed = await _observe_paragraphs(monkeypatch, context, document, capture)
    scored = _score_paragraph(document, observed)
    assert scored.metric("ranked_evidence_coverage@5").value == 0
    assert scored.metric("ranked_complete_evidence_recall@5").value == 0
    assert scored.metric("ranked_complete_evidence_mrr@5").value == 0
    assert scored.failure is not None
    assert scored.failure.kind == FailureKind.PARSER_INDEX_LOSS


@pytest.mark.asyncio
async def test_single_parser_occurrence_cannot_identify_two_source_paragraphs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(
        tmp_path, second_witness="alpha beta gamma"
    )
    observed = await _observe_paragraphs(monkeypatch, context, document, ingestion)
    _assert_unavailable(_score_paragraph(document, observed))
    assert not observed.trace.provenance_edges


@pytest.mark.asyncio
async def test_duplicate_parser_text_fails_closed_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path, duplicate=True)
    observed = await _observe_paragraphs(monkeypatch, context, document, ingestion)
    record = next(
        item
        for item in observed.trace.canonical_mapping_records
        if item.canonical_object_id == "paragraph-1"
    )
    _assert_unavailable(_score_paragraph(document, observed))
    assert record.reverse_mapping_status == ReverseMappingStatus.UNSUPPORTED
    assert any(
        item.canonical_object_id == "paragraph-1"
        and item.status == MappingDiagnosticStatus.CORRUPTED
        and item.reason_code == "ambiguous_exact_witness_in_parser_stream"
        for item in observed.trace.mapping_diagnostics
    )


@pytest.mark.asyncio
async def test_non_naive_profile_keeps_answer_but_marks_stages_unsupported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)

    class NonNaiveRuntime(ObservedRuntime):
        async def query(self, *_args, **_kwargs) -> str:
            self.query_calls += 1
            return "42 ms"

    runtime = NonNaiveRuntime(ingestion)

    async def create(*_args, **_kwargs):
        return runtime

    monkeypatch.setattr(OfficialRAGAnythingRuntime, "create", create)
    adapter = RAGAnythingAdapter()
    prepared = await _prepare_direct(
        adapter, context, document, {"query_mode": "mix"}
    )
    observed = await adapter.query(prepared, _query())
    assert observed.trace.answer.content == "42 ms"
    assert observed.trace.answer.observation_status == ObservationStatus.OBSERVED
    assert observed.trace.answer.completeness == ObservationCompleteness.UNKNOWN
    assert (
        observed.trace.raw_retrieval.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert (
        observed.trace.ranked_retrieval.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert (
        observed.trace.final_context.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert not prepared.observation_profile.capabilities.candidate_retrieval
    assert prepared.observation_profile.capabilities.ingestion_catalog
    assert runtime.query_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", ["missing", "corrupt"])
async def test_missing_ingestion_proof_does_not_erase_native_truncation(
    tmp_path, monkeypatch, evaluate_native_result, catalog
):
    context, document, ingestion = _write_native_inputs(tmp_path)

    class NoCatalog(ObservedRuntime):
        async def observe_ingestion_catalog(self):
            raise ValueError("invalid catalog")

        async def query(self, *_args, **_kwargs):
            self.query_calls += 1
            return "42 ms"

    runtime = NoCatalog(ingestion, truncated=True)
    if catalog == "missing":
        runtime.observe_ingestion_catalog = None

    async def create(*_args, **_kwargs):
        return runtime

    monkeypatch.setattr(OfficialRAGAnythingRuntime, "create", create)
    adapter = RAGAnythingAdapter()
    prepared = await _prepare_direct(adapter, context, document, {"query_mode": "naive"})
    result = await adapter.query(prepared, _query())
    case = evaluate_native_result(
        result, _paragraph_gold(document), adapter_id="rag-anything", depth=5
    )
    assert runtime.query_calls == 1
    assert result.trace.answer.content == "42 ms"
    assert result.trace.answer.completeness == ObservationCompleteness.TRUNCATED
    assert result.trace.answer.diagnostics["stop_reason"] == "length"
    assert result.telemetry["retrieval_observability"] == (
        "unsupported" if catalog == "missing" else "corrupted"
    )
    assert case.answer_judgment.status == "unavailable"
    assert case.evaluation.metric("ranked_complete_evidence_recall@5").value is None


@pytest.mark.asyncio
async def test_native_wire_v2_answer_only_fallback_remains_typed_and_usable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context, document, ingestion = _write_native_inputs(tmp_path)

    class CatalogOnlyRuntime:
        system_version = "1.3.1"
        core_version = "1.4.16"
        model_digests: ClassVar[dict[str, str]] = {"llm": "sha256:model"}
        prompt_digests: ClassVar[dict[str, str]] = {
            "raganything_prompt_sources": "sha256:prompt"
        }

        async def process_document(self, _path: Path, **_kwargs) -> None:
            return None

        async def insert_text(self, _content: str, **_kwargs) -> None:
            return None

        async def observe_ingestion_catalog(self) -> RuntimeIngestionCapture:
            return ingestion

        async def query(self, *_args, **_kwargs) -> str:
            return "42 ms"

        async def close(self) -> None:
            return None

    runtime = CatalogOnlyRuntime()

    async def create(*_args, **_kwargs):
        return runtime

    monkeypatch.setattr(OfficialRAGAnythingRuntime, "create", create)
    adapter = RAGAnythingAdapter()
    prepared = await _prepare_direct(
        adapter, context, document, {"query_mode": "naive"}
    )
    observed = await adapter.query(prepared, _query())

    assert observed.trace.answer.content == "42 ms"
    assert observed.trace.answer.observation_status == ObservationStatus.OBSERVED
    assert observed.trace.answer.completeness == ObservationCompleteness.UNKNOWN
    assert (
        observed.trace.raw_retrieval.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert "same-execution" in observed.trace.raw_retrieval.reason
    assert prepared.observation_profile.capabilities.ingestion_catalog
    assert not prepared.observation_profile.capabilities.candidate_retrieval

    class AnswerOnlyRuntime:
        system_version = "1.3.1"
        core_version = "1.4.16"
        model_digests: ClassVar[dict[str, str]] = {"llm": "sha256:model"}
        prompt_digests: ClassVar[dict[str, str]] = {
            "raganything_prompt_sources": "sha256:prompt"
        }
        query_calls = 0

        async def process_document(self, _path: Path, **_kwargs) -> None:
            return None

        async def insert_text(self, _content: str, **_kwargs) -> None:
            return None

        async def query(self, *_args, **_kwargs) -> str:
            self.query_calls += 1
            return "answer without observation hooks"

        async def close(self) -> None:
            return None

    answer_only_runtime = AnswerOnlyRuntime()

    async def create_answer_only(*_args, **_kwargs):
        return answer_only_runtime

    monkeypatch.setattr(OfficialRAGAnythingRuntime, "create", create_answer_only)
    answer_only_adapter = RAGAnythingAdapter()
    answer_only_context = context.model_copy(
        update={
            "run_id": "run-answer-only",
            "work_dir": str(tmp_path / "answer-only-work"),
        }
    )
    answer_only_prepared = await _prepare_direct(
        answer_only_adapter, answer_only_context, document, {"query_mode": "naive"}
    )
    answer_only = await answer_only_adapter.query(answer_only_prepared, _query())

    assert answer_only.trace.answer.content == "answer without observation hooks"
    assert answer_only.trace.answer.observation_status == ObservationStatus.OBSERVED
    assert answer_only.trace.answer.completeness == ObservationCompleteness.UNKNOWN
    assert (
        answer_only.trace.ingestion_catalog.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert (
        answer_only.trace.raw_retrieval.observation_status
        == ObservationStatus.UNSUPPORTED
    )
    assert not answer_only_prepared.observation_profile.capabilities.ingestion_catalog
    assert not answer_only_prepared.observation_profile.capabilities.ranked_retrieval
    assert answer_only.telemetry["native_query_executions"] == 1
    assert answer_only_runtime.query_calls == 1


def test_corrupted_context_cannot_receive_verified_stage_lineage(
    tmp_path: Path,
) -> None:
    snapshot = _snapshot(*_write_native_inputs(tmp_path))
    capture = RuntimeQueryCapture.observed(
        answer="42 ms",
        candidate_items=[
            {"id": "chunk-a", "content": "alpha beta ", "distance": 0.8}
        ],
        query_result={
            "data": {
                "chunks": [
                    {
                        "chunk_id": "chunk-a",
                        "content": "content changed after retrieval",
                    }
                ]
            },
            "llm_response": {"content": "42 ms"},
        },
        candidate_cutoff=5,
        query_parameters={"mode": "naive", "enable_rerank": False},
    )

    result = build_native_run_result_v2(
        snapshot=snapshot,
        case_id="case-corrupted-context",
        capture=capture,
        generate_answer=True,
        adapter_version="0.1.0",
    )

    assert result.trace.final_context.observation_status == ObservationStatus.CORRUPTED
    assert not any(
        item.receipt_kind == "same_execution_stage_lineage"
        for item in result.trace.validation_receipts
    )
