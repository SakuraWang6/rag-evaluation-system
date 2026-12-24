"""No-index, no-document and Wire 2.0 invariants for the closed-book reference."""

from __future__ import annotations

import hashlib
import json
import zipfile
from functools import partial
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.contracts.benchmark import BenchmarkEvidenceV2
from rag_eval.contracts.canonical import SourceSpan
from rag_eval.contracts.native import (
    NativeQueryV2,
    OriginalDocumentV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import (
    ObservationCompleteness,
    ObservationStatus,
    StageTransitionMode,
)
from rag_eval.runs.plans import digest_json
from rag_eval_closed_book_adapter import ClosedBookAdapter, create_worker_definition

PRIVATE_EVIDENCE = "SECRET_PARAGRAPH 20 + 22 = 42"


@pytest.fixture
def document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OriginalDocumentV2:
    source = tmp_path / "source"
    source.mkdir()
    original = source / "input.docx"
    with zipfile.ZipFile(original, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{PRIVATE_EVIDENCE}</w:t></w:r></w:p>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>SECRET_TABLE</w:t></w:r></w:p>"
            "</w:tc></w:tr></w:tbl></w:body></w:document>",
        )
    catalog = source / "canonical.jsonl"
    catalog.write_bytes(b'{"text":"SECRET_CATALOG"}\n')

    def forbid_parse(*args, **kwargs):
        pytest.fail("closed-book must never unpack a DOCX")

    monkeypatch.setattr(zipfile, "ZipFile", forbid_parse)
    return OriginalDocumentV2(
        document_id="SECRET_DOCUMENT_ID",
        source_path=original.name,
        original_name="SECRET_ORIGINAL_NAME.docx",
        source_sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
        canonical_catalog_path=catalog.name,
        canonical_catalog_sha256=hashlib.sha256(catalog.read_bytes()).hexdigest(),
    )


def _config(tmp_path: Path, **overrides: object) -> ResolvedAdapterConfigV2:
    config = {
        "query_mode": "closed_book",
        "model": {"llm_binding": "deterministic", "llm_model": "echo"},
        **overrides,
    }
    return ResolvedAdapterConfigV2(
        run_id="test",
        work_dir=str(tmp_path / "work"),
        source_dir=str(tmp_path / "source"),
        platform_version="test",
        seed=17,
        repetition=1,
        adapter_config=config,
        adapter_config_digest=digest_json(config),
    )


def _query(*, generate: bool = True, **options: object) -> NativeQueryV2:
    return NativeQueryV2(
        case_id="SECRET_CASE_ID",
        question="What is 20 + 22?",
        generate_answer=generate,
        retrieval_candidate_k=9,
        final_context_k=3,
        max_context_tokens=1024,
        generation_options=options,
    )


@pytest.mark.asyncio
async def test_closed_book_observation_tck(
    tmp_path: Path, document: OriginalDocumentV2, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected HTTP")
    )
    config = _config(tmp_path)
    traces = []
    for _ in range(2):
        definition = create_worker_definition()
        adapter = definition.adapter
        assert (await adapter.health()).ready
        prepared = await adapter.prepare(document, config)
        receipt = prepared.ingestion_receipt
        assert receipt.ingested_documents == 0
        assert receipt.index_artifact_digest is None
        assert receipt.details == {
            "ingestion_performed": False,
            "closed_book_no_retrieval": True,
        }
        assert prepared.source_identity.source_sha256 == document.source_sha256
        assert (
            prepared.source_identity.canonical_catalog_sha256
            == document.canonical_catalog_sha256
        )
        assert not Path(config.work_dir).exists()
        query = _query()
        result = assert_unified_observation_tck(
            await adapter.query(prepared, query),
            adapter_id="closed-book",
            system_id="closed-book",
            case_id=query.case_id,
        )
        assert result.adapter_version == definition.identity.adapter_version
        assert result.system_version == definition.identity.system_version
        assert result.telemetry["native_query_executions"] == 1
        trace = result.trace
        traces.append(trace)
        assert trace.source_identity == prepared.source_identity
        assert trace.answer.content == query.question
        assert trace.prompt_trace.content.endswith(query.question)
        assert "SECRET" not in trace.prompt_trace.content
        assert not trace.provenance_edges
        assert not trace.canonical_mapping_records
        assert not trace.transformations
        assert all(
            transition.mode == StageTransitionMode.UNOBSERVABLE
            for transition in trace.observation_profile.capabilities.transitions
        )
        for stage in (
            trace.ingestion_catalog,
            trace.raw_retrieval,
            trace.ranked_retrieval,
            trace.final_context,
        ):
            assert stage.observation_status == ObservationStatus.UNSUPPORTED
            assert stage.completeness == ObservationCompleteness.UNKNOWN
            assert not stage.items
            assert stage.reason
        await adapter.close()
        assert not (await adapter.health()).ready
    assert traces[0] == traces[1]


@pytest.mark.asyncio
async def test_model_receives_only_instructions_and_question(
    tmp_path: Path,
    document: OriginalDocumentV2,
    monkeypatch: pytest.MonkeyPatch,
    generation_stop,
    check_generation_stop,
) -> None:
    binding, metadata, expected = generation_stop
    requests: list[httpx.Request] = []

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = (
            {"choices": [{"message": {"content": "42"}, **metadata}]}
            if binding == "openai"
            else {"response": "42", **metadata}
        )
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(capture)),
    )
    monkeypatch.setenv("QUERY_LLM_BINDING_HOST", "https://gateway.invalid")
    monkeypatch.setenv("QUERY_LLM_BINDING_API_KEY", "sensitive-key")
    adapter = ClosedBookAdapter()
    profile = SystemProfileRegistry().get("closed-book", "1.0.0")
    config = profile.defaults["adapter_config"]
    config["model"].update(query_llm_binding=binding, query_llm_model="selected")
    prepared = await adapter.prepare(document, _config(tmp_path, **config))
    assert requests == []
    query = _query(user_prompt="Use digits only.", max_tokens=8)
    result = await adapter.query(prepared, query)
    assert len(requests) == 1
    request = requests[0]
    assert request.headers["Authorization"] == "Bearer sensitive-key"
    prompt = f"Use digits only.\n\nQuestion: {query.question}"
    assert result.trace.prompt_trace.content == prompt
    assert result.trace.answer.content == "42"
    _, support = check_generation_stop(
        result,
        document,
        query,
        adapter_id="closed-book",
        reference="42",
        evidence=BenchmarkEvidenceV2(
            evidence_id="addition",
            document_id=document.document_id,
            canonical_object_id="secret-paragraph",
            role="required",
            canonical_object_type="paragraph",
            source_spans=(
                SourceSpan(part="word/document.xml", coordinates={"body_ordinal": 0}),
            ),
            canonical_value=PRIVATE_EVIDENCE,
            canonical_witness_sha256=hashlib.sha256(
                PRIVATE_EVIDENCE.encode()
            ).hexdigest(),
        ),
    )
    assert not support["reviewable"]
    if expected == ObservationCompleteness.COMPLETE:
        assert support["unavailable_reason"] == "context_unobserved"
    assert "sensitive-key" not in prepared.model_dump_json() + result.model_dump_json()
    assert b"SECRET" not in request.content
    if binding == "openai":
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content) == {
            "model": "selected",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 8,
        }
    else:
        assert request.url.path == "/api/generate"
        assert json.loads(request.content) == {
            "model": "selected",
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.0, "num_predict": 8},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["input.docx", "canonical.jsonl"])
@pytest.mark.parametrize("operation", ["prepare", "query"])
async def test_source_digest_drift_fails_before_generation(
    tmp_path: Path,
    document: OriginalDocumentV2,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    operation: str,
) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected HTTP")
    )
    adapter = ClosedBookAdapter()
    config = _config(tmp_path, model={"llm_binding": "ollama"})
    path = Path(config.source_dir) / filename
    if operation == "prepare":
        path.write_bytes(b"tampered")
        with pytest.raises(ValueError, match="SHA-256"):
            await adapter.prepare(document, config)
    else:
        prepared = await adapter.prepare(document, config)
        path.write_bytes(b"tampered")
        with pytest.raises(ValueError, match="SHA-256"):
            await adapter.query(prepared, _query())


@pytest.mark.asyncio
async def test_query_rejects_symlink_escape_even_with_matching_digest(
    tmp_path: Path, document: OriginalDocumentV2
) -> None:
    adapter = ClosedBookAdapter()
    config = _config(tmp_path)
    prepared = await adapter.prepare(document, config)
    path = Path(config.source_dir) / document.source_path
    moved = path.rename(tmp_path / "outside.docx")
    path.symlink_to(moved)
    with pytest.raises(ValueError, match="outside"):
        await adapter.query(prepared, _query())


@pytest.mark.asyncio
async def test_warmup_and_lifecycle_do_not_generate(
    tmp_path: Path, document: OriginalDocumentV2, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected HTTP")
    )
    config = _config(tmp_path, model={"llm_binding": "ollama"})
    adapter = ClosedBookAdapter()
    prepared = await adapter.prepare(document, config)
    with pytest.raises(RuntimeError, match="already prepared"):
        await adapter.prepare(document, config)
    with pytest.raises(ValueError, match="different prepared"):
        await adapter.query(
            prepared.model_copy(update={"effective_config": {}}), _query()
        )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        await adapter.query(prepared, _query(messages=["untrusted"]))
    warmup = await adapter.query(prepared, _query(generate=False))
    for content in (warmup.trace.answer, warmup.trace.prompt_trace):
        assert content.observation_status == ObservationStatus.UNOBSERVED
        assert content.content is None
    await adapter.close()
    with pytest.raises(RuntimeError, match="not prepared"):
        await adapter.query(prepared, _query())
    with pytest.raises(RuntimeError, match="closed"):
        await adapter.prepare(document, config)


@pytest.mark.asyncio
async def test_rejects_retrieval_and_direct_service_configuration(
    tmp_path: Path, document: OriginalDocumentV2, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = ClosedBookAdapter()
    with pytest.raises(ValidationError, match="query_mode"):
        await adapter.prepare(document, _config(tmp_path, query_mode="hybrid"))
    with pytest.raises(ValidationError, match="embedding_model"):
        await adapter.prepare(
            document, _config(tmp_path, model={"embedding_model": "unused"})
        )
    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "direct_service")
    with pytest.raises(ValueError, match="managed Worker"):
        create_worker_definition()
