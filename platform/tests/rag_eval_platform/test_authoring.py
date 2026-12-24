from __future__ import annotations

import io
import json
from threading import Event, Thread
from time import sleep
from types import SimpleNamespace
import zipfile
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnalysisJobPhase,
    AnalysisJobStatus,
    AuthoringState,
    BenchmarkTargetCandidate,
    DiscoveryJobPhase,
    DiscoveryJobStatus,
    GenerationJobItemState,
    GenerationJobStatus,
)
from rag_eval.authoring.models import AnswerEvidenceCandidate, CandidateEvidence, CandidateState, DiscoveryMethod
from rag_eval.authoring.service import AuthoringService
from rag_eval.authoring.canonical import CANONICALIZER_VERSION
from rag_eval.authoring.providers import ProposalProviderError
from rag_eval.authoring.quality import (
    AlternativeEvidenceReview,
    HumanQualityDecisionInput,
)
from rag_eval.authoring.storage import CANONICALIZER_IDENTITY, AuthoringStorageError
from rag_eval.authoring.workflow import (
    AuthoringWorkflow,
    AuthoringWorkflowError,
    _eligible_rule_body_block,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


DOCX_MAIN = """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
 xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"
 xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
 xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
 xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">
<w:body>
 <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>系统概述</w:t></w:r></w:p>
 <w:p><w:bookmarkStart w:id="8" w:name="Scope"/><w:r><w:t>受控延迟为 42 ms。</w:t></w:r><w:bookmarkEnd w:id="8"/></w:p>
 <w:p><w:hyperlink r:id="rIdHyper"><w:r><w:t>产品说明</w:t></w:r></w:hyperlink></w:p>
 <w:tbl>
  <w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>
  <w:tr><w:trPr><w:tblHeader/></w:trPr><w:tc><w:p><w:r><w:t>指标</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>数值</w:t></w:r></w:p></w:tc></w:tr>
  <w:tr><w:tc><w:p><w:r><w:t>延迟</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>42 ms</w:t></w:r></w:p></w:tc></w:tr>
 </w:tbl>
 <w:p><w:pPr><w:pStyle w:val="Caption"/></w:pPr><w:r><w:t>表 1 延迟指标</w:t></w:r></w:p>
 <w:p><w:r><w:drawing><wp:inline><wp:docPr id="1" name="架构图" descr="系统架构"/><a:graphic><a:graphicData><a:blip r:embed="rIdImage"/></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
 <w:p><m:oMath><m:r><m:t>x = 42</m:t></m:r></m:oMath></w:p>
 <w:p><w:r><w:t>注释正文</w:t></w:r><w:r><w:footnoteReference w:id="1"/></w:r></w:p>
 <w:p><w:r><w:pict><v:shape id="shape1" title="流程图"/></w:pict></w:r><w:r><w:object><o:OLEObject ProgID="Excel.Sheet.12" r:id="rIdOle"/></w:object></w:r></w:p>
 <w:p><w:fldSimple w:instr="PAGEREF Scope \\h"><w:r><w:t>第 1 页</w:t></w:r></w:fldSimple></w:p>
 <w:sectPr/>
</w:body></w:document>"""

STYLES = """<?xml version="1.0" encoding="UTF-8"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
 <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>
 <w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="Caption"/></w:style>
</w:styles>"""

RELATIONSHIPS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rIdImage" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>
 <Relationship Id="rIdHyper" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.invalid/product" TargetMode="External"/>
 <Relationship Id="rIdOle" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject" Target="embeddings/object1.bin"/>
</Relationships>"""

FOOTNOTES = """<?xml version="1.0" encoding="UTF-8"?>
<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
 <w:footnote w:id="1"><w:p><w:r><w:t>已锚定脚注</w:t></w:r></w:p></w:footnote>
 <w:footnote w:id="2"><w:p><w:r><w:t>未锚定脚注</w:t></w:r></w:p></w:footnote>
</w:footnotes>"""

DOCX_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def mini_docx() -> bytes:
    value = io.BytesIO()
    with zipfile.ZipFile(value, "w") as archive:
        members = (
            ("[Content_Types].xml", "<Types/>"),
            ("word/document.xml", DOCX_MAIN),
            ("word/styles.xml", STYLES),
            ("word/_rels/document.xml.rels", RELATIONSHIPS),
            ("word/footnotes.xml", FOOTNOTES),
            ("word/media/image1.png", b"not-rendered-in-test"),
            ("word/embeddings/object1.bin", b"ole"),
        )
        for name, payload in members:
            info = zipfile.ZipInfo(name, date_time=DOCX_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, payload)
    return value.getvalue()


def verified_quality_decision(
    authoring: AuthoringService,
    dataset,
    candidate_id: str,
) -> HumanQualityDecisionInput:
    """Build an explicit human fixture decision bound to current alternatives."""

    alternatives = authoring.workflow.discover_alternative_evidence(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate_id,
    )
    reviews = tuple(
        AlternativeEvidenceReview(
            alternative_id=item.alternative_id,
            decision="not_equivalent",
            reason="fixture reviewer checked this discovered evidence candidate",
        )
        for item in alternatives
    )
    return HumanQualityDecisionInput.pass_all(
        reason="fixture independent reviewer verified the exact benchmark payload",
        alternative_reviews=reviews,
    )


def test_rule_body_filter_excludes_structure_and_toc_rows() -> None:
    assert not _eligible_rule_body_block(
        {"object_type": "block", "block_kind": "heading", "canonical_value": "系统概述"}
    )
    assert not _eligible_rule_body_block(
        {"object_type": "block", "block_kind": "caption", "canonical_value": "表 1 延迟指标"}
    )
    assert not _eligible_rule_body_block(
        {"object_type": "block", "block_kind": "paragraph", "canonical_value": "4 整体测评 46"}
    )
    assert _eligible_rule_body_block(
        {"object_type": "block", "block_kind": "paragraph", "canonical_value": "受控延迟为 42 ms。"}
    )


def test_source_manifest_identity_tracks_canonicalizer_implementation() -> None:
    assert CANONICALIZER_IDENTITY == CANONICALIZER_VERSION


def test_answer_proposal_keeps_only_distinct_noncanonical_accepted_values() -> None:
    normalized, changes = AuthoringWorkflow._normalize_answer_evidence_proposal(
        {
            "answer_kind": "text",
            "canonical_answer": "Audit",
            "accepted_values": [
                "",
                "  ",
                "ＡＵＤＩＴ",
                "audit trail",
                " Audit Trail ",
                "审计",
            ],
            "evidence": [],
        }
    )

    assert normalized["accepted_values"] == ["audit trail", "审计"]
    assert "accepted_values:removed-empty-or-normalized-duplicate" in changes


def runtime_provenance_map(
    *,
    document_id: str,
    canonical_digest: str,
    object_id: str,
    coverage: str,
) -> dict[str, object]:
    chunk_id = "runtime-chunk-001"
    overlap_span = {"start": 10, "end": 20}
    return {
        "schema_version": 1,
        "documents": {
            document_id: {
                "document_id": document_id,
                "canonical_digest": canonical_digest,
            }
        },
        "runtime_chunks": {
            chunk_id: {
                "runtime_chunk_id": chunk_id,
                "document_id": document_id,
                "provenance_status": "full",
                "canonical_objects": [
                    {
                        "object_id": object_id,
                        "coverage": coverage,
                        "overlap_span": overlap_span,
                    }
                ],
            }
        },
        "object_to_runtime_chunks": {
            object_id: [
                {
                    "runtime_chunk_id": chunk_id,
                    "coverage": coverage,
                    "overlap_span": overlap_span,
                }
            ]
        },
    }


def test_docx_ingest_rejects_extension_zip_and_traversal(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    with pytest.raises(AuthoringStorageError, match=".docx"):
        authoring.upload_docx(filename="source.txt", payload=mini_docx())
    with pytest.raises(AuthoringStorageError, match="OOXML ZIP"):
        authoring.upload_docx(filename="source.docx", payload=b"not a zip")

    unsafe = io.BytesIO()
    with zipfile.ZipFile(unsafe, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", DOCX_MAIN)
        archive.writestr("../outside.txt", "unsafe")
    with pytest.raises(AuthoringStorageError, match="unsafe ZIP"):
        authoring.upload_docx(filename="source.docx", payload=unsafe.getvalue())


def test_authoring_archive_is_soft_and_preserves_source_workspace(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="source.docx", payload=mini_docx())

    archived = authoring.archive(dataset.authoring_dataset_id)

    assert archived.state == AuthoringState.ARCHIVED
    assert archived.archived_at is not None
    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.ARCHIVED
    assert authoring.store.source_path(dataset.authoring_dataset_id).is_file()


def test_authoring_delete_requires_an_explicit_archive(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="source.docx", payload=mini_docx())

    with pytest.raises(AuthoringStorageError, match="only an archived"):
        authoring.delete(dataset.authoring_dataset_id)
    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.UPLOADED

    authoring.archive(dataset.authoring_dataset_id)
    authoring.delete(dataset.authoring_dataset_id)
    with pytest.raises(FileNotFoundError):
        authoring.get(dataset.authoring_dataset_id)


def test_analysis_job_persists_failure_and_retries_without_model_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    original = authoring.canonicalizer.canonicalize
    attempts = 0

    def flaky_canonicalize(**kwargs: object):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("fixture canonicalizer failure")
        return original(**kwargs)

    def unexpected_discovery(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("analysis must not trigger target/model discovery")

    monkeypatch.setattr(authoring.canonicalizer, "canonicalize", flaky_canonicalize)
    monkeypatch.setattr(authoring.workflow, "discover_targets", unexpected_discovery)
    job = authoring.create_analysis_job(dataset.authoring_dataset_id)

    failed = authoring.run_analysis_job(dataset.authoring_dataset_id, job_id=job.job_id)

    assert failed.state == AnalysisJobStatus.FAILED
    assert failed.phase == AnalysisJobPhase.FAILED
    assert failed.error_code == "document_analysis_failed"
    assert failed.error_detail == "fixture canonicalizer failure"
    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.FAILED
    assert authoring.get(dataset.authoring_dataset_id).failure == "fixture canonicalizer failure"

    queued = authoring.retry_analysis_job(dataset.authoring_dataset_id, job_id=job.job_id)
    assert queued.state == AnalysisJobStatus.QUEUED
    assert queued.error_detail is None
    completed = authoring.run_analysis_job(
        dataset.authoring_dataset_id, job_id=job.job_id
    )

    assert completed.state == AnalysisJobStatus.COMPLETED
    assert completed.phase == AnalysisJobPhase.COMPLETED
    assert completed.attempts == 2
    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.ANALYZED


def test_analysis_job_cancellation_is_durable_and_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    job = authoring.create_analysis_job(dataset.authoring_dataset_id)
    original = authoring.canonicalizer.canonicalize

    def cancel_after_parse(**kwargs: object):
        result = original(**kwargs)
        authoring.cancel_analysis_job(dataset.authoring_dataset_id, job_id=job.job_id)
        return result

    monkeypatch.setattr(authoring.canonicalizer, "canonicalize", cancel_after_parse)
    cancelled = authoring.run_analysis_job(
        dataset.authoring_dataset_id, job_id=job.job_id
    )

    assert cancelled.state == AnalysisJobStatus.CANCELLED
    assert cancelled.phase == AnalysisJobPhase.CANCELLED
    assert cancelled.cancel_requested
    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.INTERRUPTED

    retried = authoring.retry_analysis_job(dataset.authoring_dataset_id, job_id=job.job_id)
    assert retried.state == AnalysisJobStatus.QUEUED
    assert not retried.cancel_requested


def test_analysis_job_duplicate_dispatch_is_serialized_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    job = authoring.create_analysis_job(dataset.authoring_dataset_id)
    original = authoring.canonicalizer.canonicalize
    started = Event()
    release = Event()
    calls = 0
    results: list[object] = []

    def paused_canonicalize(**kwargs: object):
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(2)
        return original(**kwargs)

    def run() -> None:
        results.append(
            authoring.run_analysis_job(
                dataset.authoring_dataset_id, job_id=job.job_id
            )
        )

    monkeypatch.setattr(authoring.canonicalizer, "canonicalize", paused_canonicalize)
    first = Thread(target=run)
    second = Thread(target=run)
    first.start()
    assert started.wait(1)
    second.start()
    sleep(0.05)
    assert calls == 1
    release.set()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert calls == 1
    assert len(results) == 2
    completed = authoring.get_analysis_job(
        dataset.authoring_dataset_id, job.job_id
    )
    assert completed.state == AnalysisJobStatus.COMPLETED
    assert completed.attempts == 1


def test_analysis_job_api_exposes_durable_progress_and_elapsed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.authoring is not None
    canonicalize = service.authoring.canonicalizer.canonicalize
    run_analysis_job = service.authoring.run_analysis_job
    started_or_finished = Event()
    release = Event()
    finished = Event()

    def paused_canonicalize(**kwargs):
        started_or_finished.set()
        assert release.wait(2), "analysis fixture was not released"
        return canonicalize(**kwargs)

    def observed_run(*args, **kwargs):
        try:
            return run_analysis_job(*args, **kwargs)
        finally:
            started_or_finished.set()
            finished.set()

    monkeypatch.setattr(
        service.authoring.canonicalizer, "canonicalize", paused_canonicalize
    )
    monkeypatch.setattr(service.authoring, "run_analysis_job", observed_run)
    # The application owns the task beyond the POST request. Keep its loop alive.
    with TestClient(create_app(service, start_supervisor=False)) as client:
        uploaded = client.post(
            "/api/v1/authoring/datasets",
            content=mini_docx(),
            headers={"x-rag-eval-filename": "private.docx"},
        )
        assert uploaded.status_code == 201
        dataset_id = uploaded.json()["authoring_dataset_id"]
        jobs_url = f"/api/v1/authoring/datasets/{dataset_id}/analysis-jobs"

        def read_job():
            listed = client.get(jobs_url)
            assert listed.status_code == 200
            (current,) = listed.json()
            assert current["job_id"] == job["job_id"]
            return current

        try:
            queued = client.post(jobs_url)
            assert queued.status_code == 202
            job = queued.json()
            assert job["state"] == AnalysisJobStatus.QUEUED
            assert job["phase"] == AnalysisJobPhase.QUEUED
            assert job["elapsed_seconds"] == 0.0

            assert started_or_finished.wait(2), "analysis worker did not start"
            running = read_job()
            assert running["state"] == AnalysisJobStatus.RUNNING, running
            assert running["phase"] == AnalysisJobPhase.CANONICALIZING
            assert running["elapsed_seconds"] >= 0
        finally:
            release.set()

        assert finished.wait(2), "analysis worker did not finish"
        completed = read_job()
        assert completed["state"] == AnalysisJobStatus.COMPLETED, completed
        assert completed["phase"] == AnalysisJobPhase.COMPLETED
        assert completed["elapsed_seconds"] >= 0

    persisted = service.authoring.get_analysis_job(dataset_id, job["job_id"])
    assert persisted.state == AnalysisJobStatus.COMPLETED
    assert persisted.attempts == 1
    assert persisted.started_at is not None and persisted.completed_at is not None
    elapsed = (persisted.completed_at - persisted.started_at).total_seconds()
    assert completed["elapsed_seconds"] == round(elapsed, 3)


def test_compatibility_analysis_endpoint_does_not_block_other_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.authoring is not None
    original = service.authoring.canonicalizer.canonicalize
    started = Event()
    release = Event()
    response: dict[str, Response] = {}

    def paused_canonicalize(**kwargs: object):
        started.set()
        if not release.wait(2):
            raise AssertionError("fixture analysis was not released")
        return original(**kwargs)

    monkeypatch.setattr(
        service.authoring.canonicalizer, "canonicalize", paused_canonicalize
    )
    with TestClient(create_app(service, start_supervisor=False)) as client:
        uploaded = client.post(
            "/api/v1/authoring/datasets",
            content=mini_docx(),
            headers={"x-rag-eval-filename": "private.docx"},
        )
        dataset_id = uploaded.json()["authoring_dataset_id"]

        def analyze_request() -> None:
            response["value"] = client.post(
                f"/api/v1/authoring/datasets/{dataset_id}/analyze"
            )

        worker = Thread(target=analyze_request)
        worker.start()
        try:
            assert started.wait(1)
            assert client.get("/api/v1/health").status_code == 200
        finally:
            release.set()
            worker.join(2)

    assert not worker.is_alive()
    assert response["value"].status_code == 200


def test_app_startup_resumes_queued_analysis_discovery_and_quality_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.authoring is not None
    dataset = SimpleNamespace(authoring_dataset_id="dataset-startup-fixture")
    analysis_job = SimpleNamespace(
        job_id="analysis-job-startup-fixture",
        state=AnalysisJobStatus.QUEUED,
    )
    discovery_job = SimpleNamespace(
        job_id="discovery-job-startup-fixture",
        state=DiscoveryJobStatus.RUNNING,
    )
    quality_job = SimpleNamespace(
        job_id="quality-job-startup-fixture",
        state=GenerationJobStatus.QUEUED,
    )
    analysis_resumed = Event()
    discovery_resumed = Event()
    resumed = Event()
    monkeypatch.setattr(service.authoring, "list", lambda: [dataset])
    monkeypatch.setattr(
        service.authoring,
        "list_analysis_jobs",
        lambda _dataset_id: [analysis_job],
    )
    monkeypatch.setattr(
        service.authoring.workflow, "list_generation_jobs", lambda _dataset: []
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "list_discovery_jobs",
        lambda _dataset: [discovery_job],
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "list_quality_assessment_jobs",
        lambda _dataset: [quality_job],
    )

    def resume_analysis(
        _dataset_id: str, *, job_id: str, should_interrupt: object
    ) -> SimpleNamespace:
        assert job_id == analysis_job.job_id
        assert callable(should_interrupt)
        analysis_resumed.set()
        return SimpleNamespace(state=AnalysisJobStatus.COMPLETED)

    def resume_discovery(_dataset: object, *, job_id: str) -> None:
        assert job_id == discovery_job.job_id
        discovery_resumed.set()

    def resume_quality(_dataset: object, *, job_id: str) -> None:
        assert job_id == quality_job.job_id
        resumed.set()

    monkeypatch.setattr(service.authoring, "run_analysis_job", resume_analysis)
    monkeypatch.setattr(
        service.authoring.workflow, "run_discovery_job", resume_discovery
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "run_quality_assessment_job",
        resume_quality,
    )

    with TestClient(create_app(service, start_supervisor=False)):
        assert analysis_resumed.wait(2)
        assert discovery_resumed.wait(2)
        assert resumed.wait(2)


def test_app_startup_never_replays_terminal_authoring_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.authoring is not None
    dataset = SimpleNamespace(authoring_dataset_id="dataset-terminal-fixture")
    scanned = Event()
    monkeypatch.setattr(service.authoring, "list", lambda: [dataset])
    monkeypatch.setattr(
        service.authoring,
        "list_analysis_jobs",
        lambda _dataset_id: [
            SimpleNamespace(
                job_id="analysis-terminal", state=AnalysisJobStatus.COMPLETED
            )
        ],
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "list_generation_jobs",
        lambda _dataset: [
            SimpleNamespace(
                job_id="generation-terminal", state=GenerationJobStatus.COMPLETED
            )
        ],
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "list_discovery_jobs",
        lambda _dataset: [
            SimpleNamespace(
                job_id="discovery-terminal", state=DiscoveryJobStatus.COMPLETED
            )
        ],
    )

    def terminal_quality_jobs(_dataset: object) -> list[SimpleNamespace]:
        scanned.set()
        return [
            SimpleNamespace(
                job_id="quality-terminal", state=GenerationJobStatus.CANCELLED
            )
        ]

    monkeypatch.setattr(
        service.authoring.workflow,
        "list_quality_assessment_jobs",
        terminal_quality_jobs,
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("startup must not replay a terminal authoring job")

    monkeypatch.setattr(service.authoring, "run_analysis_job", unexpected)
    monkeypatch.setattr(service.authoring.workflow, "run_generation_job", unexpected)
    monkeypatch.setattr(service.authoring.workflow, "run_discovery_job", unexpected)
    monkeypatch.setattr(
        service.authoring.workflow, "run_quality_assessment_job", unexpected
    )

    with TestClient(create_app(service, start_supervisor=False)):
        assert scanned.wait(2)


def test_canonicalization_is_deterministic_and_inventories_rich_objects(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    first = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    second = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    first = authoring.analyze(first.authoring_dataset_id)
    second = authoring.analyze(second.authoring_dataset_id)

    assert first.state == AuthoringState.ANALYZED
    assert first.source.sha256 == second.source.sha256
    assert first.canonical_digest == second.canonical_digest
    assert first.document_id == second.document_id
    assert (tmp_path / "authoring" / first.authoring_dataset_id / "source" / "original.docx").read_bytes() == mini_docx()

    view = authoring.canonical_view(first.authoring_dataset_id)
    records = [json.loads(line) for line in (tmp_path / "authoring" / first.authoring_dataset_id / view.evidence_records_path).read_text().splitlines()]
    types = {(item["object_type"], item["status"]) for item in records}
    assert ("block", "supported") in types
    assert ("text_span", "supported") in types
    assert ("table", "supported") in types
    assert ("row", "supported") in types
    assert ("cell", "supported") in types
    assert ("figure", "supported") in types
    assert ("equation", "supported") in types
    assert ("embedded_object", "unsupported") in types
    assert ("note", "partial") in types
    assert ("note", "unsupported") in types
    assert ("reference", "partial") in types
    equation = next(item for item in records if item["object_type"] == "equation")
    assert equation["placement"] == "inline"
    assert equation["raw_omml"]
    assert equation["omml_tree"]
    assert equation["gold_evidence_eligible"] is False
    cell = next(item for item in records if item["object_type"] == "cell" and item["canonical_value"] == "42 ms")
    assert cell["table_id"] and cell["row"] == 2 and cell["column"] == 2
    markdown = authoring.canonical_markdown(first.authoring_dataset_id)
    assert "# 系统概述" in markdown
    assert "| 指标 | 数值 |" in markdown
    assert first.document_id not in markdown


def test_authoring_api_uses_private_workspace_and_explicit_analysis(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx", "content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    )
    assert uploaded.status_code == 201
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert uploaded.json()["state"] == "uploaded"
    assert client.get("/api/v1/authoring/datasets").json()[0]["authoring_dataset_id"] == dataset_id

    analyzed = client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze")
    assert analyzed.status_code == 200
    assert analyzed.json()["state"] == "analyzed"
    canonical = client.get(f"/api/v1/authoring/datasets/{dataset_id}/canonical")
    assert canonical.status_code == 200
    assert "系统概述" in canonical.json()["execution_markdown"]
    document = client.get(f"/api/v1/authoring/datasets/{dataset_id}/document")
    assert document.status_code == 200
    assert document.json()["filename"] == "private.docx"
    assert any(block["kind"] == "heading" and block["text"] == "系统概述" for block in document.json()["blocks"])
    table = next(block for block in document.json()["blocks"] if block["kind"] == "table")
    assert any(cell["text"] == "42 ms" and cell["object_ids"] for cell in table["cells"])
    native = client.get(f"/api/v1/authoring/datasets/{dataset_id}/document/native")
    assert native.status_code == 200
    assert native.headers["content-type"].startswith("text/html")
    assert "系统概述" in native.text
    assert "docx-heading-1" in native.text
    assert "docx-table" in native.text
    assert "第 1 页" in native.text
    # Word margins are often fractional pixels after twip conversion. The
    # native paginator must use integer layout space so it does not split each
    # following paragraph into its own otherwise blank page.
    assert "Math.floor(pageHeight - marginTop - marginBottom)" in native.text
    cannot_remove_active = client.delete(f"/api/v1/authoring/datasets/{dataset_id}")
    assert cannot_remove_active.status_code == 409
    assert "only an archived" in cannot_remove_active.json()["detail"]
    archived = client.post(f"/api/v1/authoring/datasets/{dataset_id}/archive")
    assert archived.status_code == 200
    assert archived.json()["state"] == "archived"
    assert client.get(f"/api/v1/authoring/datasets/{dataset_id}/source").status_code == 200
    removed = client.delete(f"/api/v1/authoring/datasets/{dataset_id}")
    assert removed.status_code == 204
    assert client.get(f"/api/v1/authoring/datasets/{dataset_id}").status_code == 404


def test_authoring_document_view_is_cached_until_canonical_reanalysis(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )

    first = authoring.document_view(dataset.authoring_dataset_id)
    second = authoring.document_view(dataset.authoring_dataset_id)

    assert first is second
    heading = next(item for item in first.blocks if item.kind == "heading")
    assert heading.heading_level == 1
    assert heading.page_break_before is False
    authoring.analyze(dataset.authoring_dataset_id)
    assert authoring.document_view(dataset.authoring_dataset_id) is not first


def test_authoring_api_accepts_utf8_encoded_filename_header(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    filename = "示例手册（Demo01）_V2.0.docx"

    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={
            "content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "x-rag-eval-filename": f"utf-8''{quote(filename, safe='')}",
        },
    )

    assert uploaded.status_code == 201
    assert uploaded.json()["source"]["original_filename"] == filename


def test_authoring_api_is_not_available_when_product_layer_is_disabled(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=False)
    client = TestClient(create_app(service, start_supervisor=False))
    assert client.get("/api/v1/authoring/datasets").status_code == 404


def test_rule_targets_manual_candidate_review_and_native_release(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.authoring is not None
    dataset = service.authoring.upload_docx(filename="private.docx", payload=mini_docx())
    dataset = service.authoring.analyze(dataset.authoring_dataset_id)
    targets = service.authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    table_target = next(
        item for item in targets if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = service.authoring.workflow.create_question(
        service.authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=table_target.target_id,
        question="延迟指标对应的数值是多少？",
    )
    resolved = service.authoring.workflow.resolve_answer_evidence(
        service.authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[CandidateEvidence(source_object_id=table_target.primary_object_ids[0])],
        ),
    )
    assert resolved.state == CandidateState.REVIEW_REQUIRED
    assert all(item.status != "FAIL" for item in resolved.gates)
    approved = service.authoring.workflow.review(
        service.authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        decision="accept",
        reviewer="fixture-reviewer",
        quality_decision=verified_quality_decision(
            service.authoring, dataset, candidate.candidate_id
        ),
    )
    assert approved.state == CandidateState.APPROVED
    assert service.formal_datasets is not None
    case_id = service.formal_datasets.ledger.case_id_for_candidate(
        candidate.candidate_id
    )
    release = service.formal_datasets.freeze(
        dataset.authoring_dataset_id,
        release_version="1.0.0",
        case_ids=(case_id,),
        actor="fixture-release-manager",
    )
    native = service.formal_datasets.resolve_native_benchmark(release.release_id)
    assert native.cases[0].case_id == case_id
    assert native.original_docx_path.suffix == ".docx"
    assert native.source_identity.source_sha256 == release.document.source_digest


def test_positive_target_cannot_be_resolved_as_an_abstention(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标对应的数值是多少？",
    )

    resolved = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="abstain",
            negative_scope_object_ids=list(target.source_object_ids),
            negative_rationale="provider returned no answer",
        ),
    )

    assert resolved.state == CandidateState.BLOCKED
    gate = next(item for item in resolved.gates if item.gate_id == "negative_absence")
    assert gate.status == "FAIL"


@pytest.mark.parametrize(
    ("coverage", "expected_gate_status", "expected_case_status"),
    [
        ("full", "PASS", "FULL"),
        ("partial", "FLAG", "PARTIAL_UNOBSERVABLE"),
    ],
)
def test_runtime_evidence_representability_remains_a_review_diagnostic(
    tmp_path: Path,
    coverage: str,
    expected_gate_status: str,
    expected_case_status: str,
) -> None:
    authoring = AuthoringService(tmp_path / coverage / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup" and item.generation_eligible
    )
    assert dataset.document_id and dataset.canonical_digest
    profile = authoring.workflow.register_representability_profile(
        authoring.get(dataset.authoring_dataset_id),
        profile_id="lightrag-canonical-fixture",
        system_id="lightrag",
        adapter_id="lightrag",
        execution_profile_digest="0" * 64,
        runtime_map=runtime_provenance_map(
            document_id=dataset.document_id,
            canonical_digest=dataset.canonical_digest,
            object_id=target.primary_object_ids[0],
            coverage=coverage,
        ),
    )
    assert profile.runtime_chunk_count == 1
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标对应的数值是多少？",
    )
    resolved = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    gate = next(
        item
        for item in resolved.gates
        if item.gate_id == "runtime_evidence_representability"
    )
    assert gate.status == expected_gate_status
    assert gate.details["case_status"] == expected_case_status

    approved = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        decision="accept",
        reviewer="fixture-reviewer",
        note="representability classification reviewed",
        quality_decision=verified_quality_decision(
            authoring, dataset, candidate.candidate_id
        ),
    )
    assert approved.state == CandidateState.APPROVED
    approved_gate = next(
        item
        for item in approved.gates
        if item.gate_id == "runtime_evidence_representability"
    )
    assert approved_gate.status == expected_gate_status
    assert approved_gate.details["case_status"] == expected_case_status


def test_runtime_evidence_representability_rejects_non_round_tripping_map(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup" and item.generation_eligible
    )
    assert dataset.document_id and dataset.canonical_digest
    runtime_map = runtime_provenance_map(
        document_id=dataset.document_id,
        canonical_digest=dataset.canonical_digest,
        object_id=target.primary_object_ids[0],
        coverage="full",
    )
    runtime_map["runtime_chunks"]["runtime-chunk-001"]["canonical_objects"] = []  # type: ignore[index]
    with pytest.raises(AuthoringWorkflowError, match="round-trip"):
        authoring.workflow.register_representability_profile(
            authoring.get(dataset.authoring_dataset_id),
            profile_id="invalid-map",
            system_id="lightrag",
            adapter_id="lightrag",
            execution_profile_digest="0" * 64,
            runtime_map=runtime_map,
        )


def test_gold_prohibited_negative_cell_scope_is_rejected_before_generation(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    records = [
        json.loads(line)
        for line in (
            authoring.store.workspace(dataset.authoring_dataset_id)
            / "canonical/evidence.jsonl"
        ).read_text(encoding="utf-8").splitlines()
    ]
    cell = next(
        item
        for item in records
        if item["object_type"] == "cell" and item["canonical_value"] == "42 ms"
    )
    target = authoring.workflow.create_target(
        authoring.get(dataset.authoring_dataset_id),
        capability="negative_abstention",
        source_object_ids=[cell["object_id"]],
        retrieval_route=["table", "scoped_absence"],
    )
    assert target.admission_state.value == "REJECTED"
    assert not target.generation_eligible
    with pytest.raises(AuthoringWorkflowError, match="not generation-eligible"):
        authoring.workflow.create_question(
            authoring.get(dataset.authoring_dataset_id),
            editor="authoring-author",
            target_id=target.target_id,
            question="该表是否提供了未列出的延迟版本？",
        )


def test_failed_leakage_candidate_cannot_be_accepted_and_edit_versions_candidate(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id)
    target = next(item for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE) if item.capability == "table_lookup" and item.generation_eligible)
    candidate = authoring.workflow.create_question(authoring.get(dataset.authoring_dataset_id), editor="authoring-author", target_id=target.target_id, question="42 ms 是延迟指标的数值吗？")
    failed = authoring.workflow.resolve_answer_evidence(authoring.get(dataset.authoring_dataset_id), editor="authoring-author", candidate_id=candidate.candidate_id, resolution=AnswerEvidenceCandidate(answer_kind="text", canonical_answer="42 ms", evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])]))
    assert failed.state == CandidateState.BLOCKED
    assert any(gate.gate_id == "answer_leakage" and gate.status == "FAIL" for gate in failed.gates)
    with pytest.raises(AuthoringWorkflowError, match="gate-reviewed"):
        authoring.workflow.review(authoring.get(dataset.authoring_dataset_id), candidate_id=candidate.candidate_id, decision="accept", reviewer="fixture-reviewer")
    edited = authoring.workflow.review(authoring.get(dataset.authoring_dataset_id), candidate_id=candidate.candidate_id, decision="edit", reviewer="fixture-reviewer", edited_question="延迟指标对应的数值是多少？")
    assert edited.version == failed.version + 1
    assert edited.state == CandidateState.REVIEW_REQUIRED
    assert authoring.workflow.list_reviews(authoring.get(dataset.authoring_dataset_id))[0].decision == "edit"


def test_rejected_candidate_does_not_block_regenerating_the_same_question(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup" and item.generation_eligible
    )
    question = "延迟指标对应的数值是多少？"
    first = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id), editor="authoring-author", target_id=target.target_id, question=question
    )
    first = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=first.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    assert first.state == CandidateState.REVIEW_REQUIRED
    rejected = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=first.candidate_id,
        decision="reject",
        reviewer="fixture-reviewer",
    )
    assert rejected.state == CandidateState.REJECTED

    regenerated = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id), editor="authoring-author", target_id=target.target_id, question=question
    )
    regenerated = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=regenerated.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    assert regenerated.state == CandidateState.REVIEW_REQUIRED
    duplicate_gate = next(item for item in regenerated.gates if item.gate_id == "duplicate_template_overlap")
    assert duplicate_gate.status == "PASS"

    # A failed historical proposal is likewise not an active question.  This
    # models a prior generation that was blocked before the author could
    # review it, then retries the same source after fixing the cause.
    authoring.workflow._save_candidate(
        authoring.get(dataset.authoring_dataset_id),
        regenerated.model_copy(update={"state": CandidateState.BLOCKED}),
    )
    retried = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id), editor="authoring-author", target_id=target.target_id, question=question
    )
    retried = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=retried.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    assert retried.state == CandidateState.REVIEW_REQUIRED
    duplicate_gate = next(item for item in retried.gates if item.gate_id == "duplicate_template_overlap")
    assert duplicate_gate.status == "PASS"


def test_non_ascii_evidence_group_is_serialized_with_a_safe_ledger_clause_id(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标对应的数值是多少？",
    )

    resolved = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            accepted_values=[" 42 ms ", "42ms", "42MS", ""],
            evidence=[
                CandidateEvidence(
                    source_object_id=target.primary_object_ids[0],
                    required_group="符合情况",
                )
            ],
        ),
    )

    assert resolved.state == CandidateState.REVIEW_REQUIRED
    assert resolved.answer_evidence is not None
    assert resolved.answer_evidence.accepted_values == ["42ms"]
    gold = authoring.workflow.ledger.current_gold(
        dataset.authoring_dataset_id,
        authoring.workflow.ledger.gold_id_for_case(
            authoring.workflow.ledger.case_id_for_candidate(candidate.candidate_id)
        ),
    )
    assert gold.payload.mses_paths[0].clauses[0].clause_id == "clause-1"
    assert gold.payload.answer.accepted_values == ("42ms",)


def test_target_discovery_source_is_bounded_without_witnesses(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    object_ids = [str(item["object_id"]) for item in authoring.workflow._records(dataset.authoring_dataset_id)]

    source = authoring.workflow._source_subset(
        dataset,
        object_ids,
        max_items=1,
        max_value_chars=1,
        include_witness=False,
    )

    assert len(source) == 1
    assert "witness" not in source[0]
    assert "canonical_value" in source[0]


def test_unavailable_local_model_falls_back_to_reviewable_direct_source_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    records = {
        str(record["object_id"]): record
        for record in authoring.workflow._records(dataset.authoring_dataset_id)
    }
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup"
        and not item.flags
        and any(records[object_id]["canonical_value"] == "42 ms" for object_id in item.source_object_ids)
    )

    def unavailable(**_: object) -> tuple[dict[str, object], dict[str, object], DiscoveryMethod]:
        raise ProposalProviderError("Ollama is not available in this test")

    monkeypatch.setattr(authoring.workflow, "_proposal", unavailable)
    candidate = authoring.workflow.generate_question(
        authoring.get(dataset.authoring_dataset_id), target_id=target.target_id
    )
    resolved = authoring.workflow.generate_answer_evidence(
        authoring.get(dataset.authoring_dataset_id), candidate_id=candidate.candidate_id
    )

    assert candidate.generation_method == DiscoveryMethod.RULE
    assert candidate.question.startswith("文档表格中")
    assert resolved.answer_evidence is not None
    assert resolved.answer_evidence.canonical_answer == "42 ms"
    assert resolved.answer_evidence.resolution_method == DiscoveryMethod.RULE
    assert resolved.state == CandidateState.REVIEW_REQUIRED
    assert resolved.state != CandidateState.APPROVED


def test_combined_proposal_normalizes_known_model_schema_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    records = {
        str(record["object_id"]): record
        for record in authoring.workflow._records(dataset.authoring_dataset_id)
    }
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup"
        and not item.flags
        and any(records[object_id]["canonical_value"] == "42 ms" for object_id in item.source_object_ids)
    )
    answer_object_id = next(
        object_id
        for object_id in target.source_object_ids
        if records[object_id]["canonical_value"] == "42 ms"
    )
    answer_prompts: list[str] = []

    def generated(**kwargs: object) -> tuple[dict[str, object], dict[str, object], DiscoveryMethod]:
        if kwargs["task"] == "question_generation":
            return (
                {
                    "question": "延迟指标对应的数值是多少？",
                    "source_object_ids": [answer_object_id],
                },
                {"provider": "fixture-model"},
                DiscoveryMethod.OLLAMA,
            )
        assert kwargs["task"] == "answer_evidence_resolution"
        answer_prompts.append(str(kwargs["prompt"]))
        # These are realistic provider variants, not valid Platform contract
        # values.  The workflow must normalize their shape before validation.
        return (
            {
                "answer_kind": "canonical",
                "canonical_answer": "42 ms",
                "accepted_values": None,
                "evidence": {"source_object_id": answer_object_id},
                "dependency_graph": {
                    answer_object_id: {
                        "description": "该单元格给出延迟指标的数值",
                        "dependency_type": "defines",
                    }
                },
            },
            {"provider": "fixture-model"},
            DiscoveryMethod.OLLAMA,
        )

    monkeypatch.setattr(authoring.workflow, "_proposal", generated)
    candidate = authoring.workflow.generate_question_and_answer(
        authoring.get(dataset.authoring_dataset_id), target_id=target.target_id
    )

    assert candidate.state == CandidateState.REVIEW_REQUIRED
    assert candidate.answer_evidence is not None
    assert candidate.answer_evidence.answer_kind == "text"
    assert candidate.answer_evidence.accepted_values == []
    assert candidate.answer_evidence.evidence[0].source_object_id == answer_object_id
    assert candidate.answer_evidence.dependency_graph == [
        {
            "node_id": answer_object_id,
            "description": "该单元格给出延迟指标的数值",
            "dependency_type": "defines",
        }
    ]
    assert "answer_kind:canonical->text" in candidate.answer_evidence.provider_metadata["contract_normalizations"]
    assert "dependency_graph:adjacency-object->list" in candidate.answer_evidence.provider_metadata["contract_normalizations"]
    assert "do not repeat canonical_answer" in answer_prompts[0]
    assert "same required_group" in answer_prompts[0]
    assert "near-miss objects in near_miss_object_ids" in answer_prompts[0]
    assert "never treat conflicting evidence as positive" in answer_prompts[0]


def test_malformed_local_answer_proposal_safely_falls_back_to_direct_canonical_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    records = {
        str(record["object_id"]): record
        for record in authoring.workflow._records(dataset.authoring_dataset_id)
    }
    target = next(
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.capability == "table_lookup"
        and not item.flags
        and any(records[object_id]["canonical_value"] == "42 ms" for object_id in item.source_object_ids)
    )
    answer_object_id = next(
        object_id
        for object_id in target.source_object_ids
        if records[object_id]["canonical_value"] == "42 ms"
    )

    def malformed(**kwargs: object) -> tuple[dict[str, object], dict[str, object], DiscoveryMethod]:
        if kwargs["task"] == "question_generation":
            return (
                {
                    "question": "延迟指标对应的数值是多少？",
                    "source_object_ids": [answer_object_id],
                },
                {"provider": "fixture-model"},
                DiscoveryMethod.OLLAMA,
            )
        return (
            {
                "answer_kind": "not-a-formal-answer-kind",
                "canonical_answer": "42 ms",
                "evidence": [{"source_object_id": answer_object_id}],
                "dependency_graph": [],
            },
            {"provider": "fixture-model"},
            DiscoveryMethod.OLLAMA,
        )

    monkeypatch.setattr(authoring.workflow, "_proposal", malformed)
    candidate = authoring.workflow.generate_question_and_answer(
        authoring.get(dataset.authoring_dataset_id), target_id=target.target_id
    )

    assert candidate.state == CandidateState.REVIEW_REQUIRED
    assert candidate.answer_evidence is not None
    assert candidate.answer_evidence.canonical_answer == "42 ms"
    assert candidate.answer_evidence.resolution_method == DiscoveryMethod.RULE
    assert candidate.answer_evidence.provider_metadata["reason"] == "invalid_local_model_answer_contract"


def test_malformed_local_target_discovery_falls_back_to_safe_rule_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )

    def malformed(*args: object, **kwargs: object) -> list[object]:
        raise AuthoringWorkflowError("target proposal must contain a targets array")

    monkeypatch.setattr(authoring.workflow, "_ollama_targets", malformed)
    targets = authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.OLLAMA)

    assert targets
    assert all("invalid_local_model_target_contract" in target.flags for target in targets)
    assert any(target.capability == "table_lookup" for target in targets)
    assert any(target.capability == "negative_candidate" for target in targets)


def test_unexpected_local_target_discovery_error_falls_back_to_safe_rule_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider integration failures must not disconnect the authoring UI."""

    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )

    def unexpected(*args: object, **kwargs: object) -> list[object]:
        raise RuntimeError("fixture provider normalization failed")

    monkeypatch.setattr(authoring.workflow, "_ollama_targets", unexpected)
    targets = authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.OLLAMA)

    assert targets
    assert all(
        "local_model_discovery_failed_rule_fallback:RuntimeError" in target.flags
        for target in targets
    )
    assert any(target.capability == "table_lookup" for target in targets)


def test_authoring_api_generates_one_complete_reviewable_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze").status_code == 200
    targets = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    ).json()
    dataset = service.authoring.get(dataset_id)
    records = {
        str(record["object_id"]): record
        for record in service.authoring.workflow._records(dataset_id)
    }
    target = next(
        item
        for item in targets
        if item["capability"] == "table_lookup"
        and item["generation_eligible"]
        and any(records[object_id]["canonical_value"] == "42 ms" for object_id in item["primary_object_ids"])
    )
    answer_object_id = next(
        object_id
        for object_id in target["primary_object_ids"]
        if records[object_id]["canonical_value"] == "42 ms"
    )

    def generated(**kwargs: object) -> tuple[dict[str, object], dict[str, object], DiscoveryMethod]:
        if kwargs["task"] == "question_generation":
            return (
                {"question": "延迟指标对应的数值是多少？", "source_object_ids": [answer_object_id]},
                {"provider": "fixture-model"},
                DiscoveryMethod.OLLAMA,
            )
        return (
            {
                "answer_kind": "canonical",
                "canonical_answer": "42 ms",
                "evidence": [{"source_object_id": answer_object_id}],
                "dependency_graph": {},
            },
            {"provider": "fixture-model"},
            DiscoveryMethod.OLLAMA,
        )

    monkeypatch.setattr(service.authoring.workflow, "_proposal", generated)
    response = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates/generate-proposal",
        json={"target_id": target["target_id"]},
    )

    assert response.status_code == 201
    assert response.json()["state"] == "review_required"
    assert response.json()["answer_evidence"]["canonical_answer"] == "42 ms"
    assert response.json()["answer_evidence"]["answer_kind"] == "text"


def test_authoring_api_does_not_expose_presegmented_exports(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    paths = create_app(service, start_supervisor=False).openapi()["paths"]

    assert (
        "/api/v1/authoring/datasets/{authoring_dataset_id}/exports"
        not in paths
    )
    assert (
        "/api/v1/authoring/datasets/{authoring_dataset_id}/exports/"
        "{release_id}/register/{view}"
        not in paths
    )
    assert (
        "/api/v1/product/formal-datasets/{release_id}/benchmark-contract"
        not in paths
    )


def test_authoring_api_publishes_and_removes_formal_catalog_version_without_erasing_history(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze").status_code == 200
    targets = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    ).json()
    target = next(
        item
        for item in targets
        if item["capability"] == "table_lookup" and item["generation_eligible"]
    )
    created = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates",
        json={"editor": "writer", "target_id": target["target_id"], "question": "延迟指标对应的数值是多少？"},
    )
    assert created.status_code == 201
    candidate_id = created.json()["candidate_id"]
    resolved = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates/{candidate_id}/resolve",
        json={
            "editor": "writer",
            "expected_candidate_version": 1,
            "resolution": {
                "answer_kind": "text",
                "canonical_answer": "42 ms",
                "evidence": [{"source_object_id": target["primary_object_ids"][0]}],
            }
        },
    )
    assert resolved.json()["state"] == "review_required"
    quality_decision = verified_quality_decision(
        service.authoring, service.authoring.get(dataset_id), candidate_id
    )
    assert client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates/{candidate_id}/review",
        json={
            "expected_candidate_version": resolved.json()["version"],
            "decision": "accept",
            "reviewer": "fixture-reviewer",
            "quality_decision": quality_decision.model_dump(mode="json"),
        },
    ).json()["state"] == "approved"

    plan = client.get(f"/api/v1/authoring/datasets/{dataset_id}/publication-plan").json()
    published = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/formal-releases",
        json={
            "case_ids": plan["eligible_case_ids"],
            "selection_digest": plan["selection_digest"],
            "display_name": "网络安全测评",
            "release_version": "1.0.0",
            "actor": "release-manager",
        },
    )

    assert published.status_code == 201
    release_id = published.json()["release_id"]
    assert published.json()["name"] == "网络安全测评"
    # The internal workspace is retained for immutable provenance only.  It
    # must no longer be mistaken for a resumable product-flow draft.
    assert service.authoring.get(dataset_id).state == AuthoringState.FORMAL_RELEASED
    # A list read never infers state from catalog entries. An explicit replay
    # can link the verified release again without publishing another version.
    service.authoring.store.save(
        service.authoring.get(dataset_id).model_copy(
            update={"state": AuthoringState.APPROVED, "formal_release_ids": []}
        )
    )
    assert client.get("/api/v1/authoring/datasets").status_code == 200
    assert service.authoring.get(dataset_id).state == AuthoringState.APPROVED
    replay = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/formal-releases",
        json={
            "case_ids": plan["eligible_case_ids"],
            "selection_digest": plan["selection_digest"],
            "display_name": "网络安全测评",
            "release_version": "1.0.0",
            "actor": "release-manager",
        },
    )
    assert replay.status_code == 201
    assert replay.json() == published.json()
    released_workspace = client.get(f"/api/v1/authoring/datasets/{dataset_id}")
    assert released_workspace.status_code == 200
    assert released_workspace.json()["state"] == AuthoringState.FORMAL_RELEASED
    assert released_workspace.json()["formal_release_ids"] == [release_id]
    frozen_mutation = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates/{candidate_id}/resolve",
        json={
            "editor": "writer",
            "expected_candidate_version": resolved.json()["version"],
            "resolution": {
                "answer_kind": "text",
                "canonical_answer": "42 ms",
                "evidence": [{"source_object_id": target["source_object_ids"][0]}],
            }
        },
    )
    assert frozen_mutation.status_code == 400
    assert "already published" in frozen_mutation.json()["detail"]
    catalog = client.get("/api/v1/product/formal-datasets")
    assert release_id in [item["release_id"] for item in catalog.json()["releases"]]
    assert next(item for item in catalog.json()["releases"] if item["release_id"] == release_id)["name"] == "网络安全测评"
    assert client.delete(f"/api/v1/product/formal-datasets/{release_id}").status_code == 200
    assert release_id not in [item["release_id"] for item in client.get("/api/v1/product/formal-datasets").json()["releases"]]
    # A removed catalog item remains resolvable for historical lineage and
    # never deletes the immutable Case/Gold/source snapshots.
    assert client.get(f"/api/v1/product/formal-datasets/{release_id}/content").status_code == 200


def test_authoring_batch_generation_job_persists_partial_failure_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing/reopening a flow can read a per-target job, including diagnostics."""

    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    targets = [
        item
        for item in authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.generation_eligible
    ][:2]
    assert len(targets) == 2
    attempts: dict[str, int] = {}

    class Generated:
        def __init__(self, target_id: str) -> None:
            self.candidate_id = f"candidate-{target_id.removeprefix('target-')[:16]}"

    def generated(_dataset: object, *, target_id: str, **_: object) -> Generated:
        assert _["timeout_seconds"] == 120.0
        attempts[target_id] = attempts.get(target_id, 0) + 1
        if target_id == targets[1].target_id and attempts[target_id] == 1:
            raise ProposalProviderError("fixture model connection timed out")
        return Generated(target_id)

    monkeypatch.setattr(authoring.workflow, "generate_question_and_answer", generated)
    job = authoring.workflow.create_generation_job(
        dataset, target_ids=[item.target_id for item in targets]
    )
    assert authoring.store.generation_job_path(dataset.authoring_dataset_id, job.job_id).is_file()

    partial = authoring.workflow.run_generation_job(dataset, job_id=job.job_id)
    assert partial.state == GenerationJobStatus.PARTIAL
    assert [item.state for item in partial.items] == [
        GenerationJobItemState.SUCCEEDED,
        GenerationJobItemState.FAILED,
    ]
    assert partial.items[1].error_code == "provider_unavailable"
    assert partial.items[1].error_detail == "fixture model connection timed out"

    retried = authoring.workflow.retry_generation_job(dataset, job_id=job.job_id)
    assert retried.state == GenerationJobStatus.QUEUED
    assert retried.items[0].state == GenerationJobItemState.SUCCEEDED
    assert retried.items[1].state == GenerationJobItemState.PENDING
    completed = authoring.workflow.run_generation_job(dataset, job_id=job.job_id)
    assert completed.state == GenerationJobStatus.COMPLETED
    assert [item.attempts for item in completed.items] == [1, 2]


def test_queued_generation_job_cancels_without_calling_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    target = next(
        item
        for item in authoring.workflow.discover_targets(
            dataset, provider=DiscoveryMethod.RULE
        )
        if item.generation_eligible
    )
    job = authoring.workflow.create_generation_job(
        dataset, target_ids=[target.target_id], timeout_seconds=9.0
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cancelled generation must not call a provider")

    monkeypatch.setattr(
        authoring.workflow, "generate_question_and_answer", unexpected
    )
    cancelled = authoring.workflow.cancel_generation_job(
        dataset, job_id=job.job_id
    )
    replayed = authoring.workflow.run_generation_job(dataset, job_id=job.job_id)

    assert cancelled.state == GenerationJobStatus.CANCELLED
    assert cancelled.timeout_seconds == 9.0
    assert cancelled.items[0].state == GenerationJobItemState.CANCELLED
    assert replayed == cancelled


def test_authoring_discovery_job_persists_progress_with_a_finite_model_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="private.docx", payload=mini_docx()).authoring_dataset_id
    )
    observed_timeouts: list[float | None] = []

    def model_targets(*_args: object, timeout_seconds: float | None, **_kwargs: object) -> list[object]:
        observed_timeouts.append(timeout_seconds)
        return []

    monkeypatch.setattr(authoring.workflow, "_ollama_targets", model_targets)
    job = authoring.workflow.create_discovery_job(dataset)
    assert authoring.store.discovery_job_path(dataset.authoring_dataset_id, job.job_id).is_file()

    completed = authoring.workflow.run_discovery_job(dataset, job_id=job.job_id)

    assert observed_timeouts == [120.0]
    assert completed.state == DiscoveryJobStatus.COMPLETED
    assert completed.phase == DiscoveryJobPhase.COMPLETED
    assert completed.total_source_records > 0
    assert completed.rule_target_count > 0
    assert completed.target_count > 0
    assert authoring.workflow.get_discovery_job(dataset, job.job_id) == completed
    assert authoring.workflow.list_targets(dataset)


def test_authoring_discovery_job_honors_custom_timeout_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    observed_timeouts: list[float | None] = []
    job = authoring.workflow.create_discovery_job(
        dataset, timeout_seconds=7.5
    )

    def model_targets(
        *_args: object, timeout_seconds: float | None, **_kwargs: object
    ) -> list[object]:
        observed_timeouts.append(timeout_seconds)
        authoring.workflow.cancel_discovery_job(dataset, job_id=job.job_id)
        return []

    monkeypatch.setattr(authoring.workflow, "_ollama_targets", model_targets)
    cancelled = authoring.workflow.run_discovery_job(dataset, job_id=job.job_id)

    assert observed_timeouts == [7.5]
    assert cancelled.state == DiscoveryJobStatus.CANCELLED
    assert cancelled.phase == DiscoveryJobPhase.CANCELLED
    assert cancelled.cancel_requested
    assert authoring.workflow.list_targets(dataset)

    retried = authoring.workflow.retry_discovery_job(dataset, job_id=job.job_id)
    assert retried.state == DiscoveryJobStatus.QUEUED
    assert not retried.cancel_requested


def test_legacy_targets_are_explicitly_migrated_and_reassessed_as_one_snapshot(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    targets = authoring.workflow.discover_targets(
        dataset, provider=DiscoveryMethod.RULE
    )
    current = next(
        item
        for item in targets
        if item.capability == "single_document_retrieval"
        and item.generation_eligible
    )
    legacy = BenchmarkTargetCandidate(
        **current.model_dump(
            exclude={
                "primary_object_ids",
                "context_object_ids",
                "target_revision_digest",
                "admission_assessments",
            },
            mode="python",
        ),
        primary_object_ids=[],
        context_object_ids=[],
        target_revision_digest=None,
        admission_assessments=[],
    )
    authoring.workflow._save_target_snapshot(
        dataset,
        [legacy if item.target_id == current.target_id else item for item in targets],
    )
    with pytest.raises(AuthoringWorkflowError, match="legacy_unassessed"):
        authoring.workflow.create_generation_job(
            authoring.get(dataset.authoring_dataset_id),
            target_ids=[current.target_id],
        )

    reassessed, summary = authoring.workflow.migrate_and_reassess_targets(
        authoring.get(dataset.authoring_dataset_id)
    )

    migrated = next(item for item in reassessed if item.target_id == current.target_id)
    assert migrated.target_id == current.target_id
    assert migrated.target_revision_digest
    assert migrated.primary_object_ids == legacy.source_object_ids
    assert "legacy_admission_metadata_migrated" in migrated.flags
    assert migrated.generation_eligible
    assert summary["migrated_count"] == 1
    assert summary["reassessed_count"] == 1
    assert summary["admitted_count"] >= 1
    queued = authoring.workflow.create_generation_job(
        authoring.get(dataset.authoring_dataset_id),
        target_ids=[migrated.target_id],
    )
    assert queued.state == GenerationJobStatus.QUEUED


def test_legacy_target_reassessment_is_atomic_on_invalid_source_binding(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    targets = authoring.workflow.discover_targets(
        dataset, provider=DiscoveryMethod.RULE
    )
    current = targets[0]
    invalid_legacy = BenchmarkTargetCandidate(
        **current.model_dump(
            exclude={
                "source_sha256",
                "primary_object_ids",
                "context_object_ids",
                "target_revision_digest",
                "admission_assessments",
            },
            mode="python",
        ),
        source_sha256="f" * 64,
        primary_object_ids=[],
        context_object_ids=[],
        target_revision_digest=None,
        admission_assessments=[],
    )
    authoring.workflow._save_target_snapshot(
        dataset,
        [invalid_legacy, *targets[1:]],
    )
    path = authoring.store.target_path(dataset.authoring_dataset_id)
    before = path.read_bytes()

    with pytest.raises(AuthoringWorkflowError, match="different frozen source"):
        authoring.workflow.migrate_and_reassess_targets(
            authoring.get(dataset.authoring_dataset_id)
        )

    assert path.read_bytes() == before


def test_authoring_discovery_job_api_queues_and_lists_a_persisted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze").status_code == 200
    observed_timeouts: list[float | None] = []

    def model_targets(*_args: object, timeout_seconds: float | None, **_kwargs: object) -> list[object]:
        observed_timeouts.append(timeout_seconds)
        return []

    monkeypatch.setattr(service.authoring.workflow, "_ollama_targets", model_targets)
    queued = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/discovery-jobs",
        json={"provider": "ollama"},
    )

    assert queued.status_code == 202
    job_id = queued.json()["job_id"]
    jobs = client.get(f"/api/v1/authoring/datasets/{dataset_id}/discovery-jobs")
    assert jobs.status_code == 200
    assert jobs.json()[0]["job_id"] == job_id
    assert jobs.json()[0]["state"] == DiscoveryJobStatus.COMPLETED
    assert observed_timeouts == [120.0]


def test_authoring_batch_generation_api_queues_and_lists_a_persisted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze").status_code == 200
    targets = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    ).json()
    target = next(item for item in targets if item["generation_eligible"])

    class Generated:
        candidate_id = "candidate-fixture-job"

    monkeypatch.setattr(
        service.authoring.workflow,
        "generate_question_and_answer",
        lambda *_args, **_kwargs: Generated(),
    )
    queued = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/generation-jobs",
        json={"target_ids": [target["target_id"]]},
    )

    assert queued.status_code == 202
    job_id = queued.json()["job_id"]
    jobs = client.get(f"/api/v1/authoring/datasets/{dataset_id}/generation-jobs")
    assert jobs.status_code == 200
    assert jobs.json()[0]["job_id"] == job_id
    assert jobs.json()[0]["state"] == GenerationJobStatus.COMPLETED


def test_authoring_target_preview_exposes_frozen_source_without_internal_ids(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post("/api/v1/authoring/datasets", content=mini_docx(), headers={"x-rag-eval-filename": "private.docx"})
    dataset_id = uploaded.json()["authoring_dataset_id"]
    assert client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze").status_code == 200
    targets = client.post(f"/api/v1/authoring/datasets/{dataset_id}/targets/discover", json={"provider": "rule"})
    target = next(
        item
        for item in targets.json()
        if item["capability"] == "table_lookup" and item["generation_eligible"]
    )

    preview = client.get(f"/api/v1/authoring/datasets/{dataset_id}/targets/{target['target_id']}/preview")

    assert preview.status_code == 200
    assert preview.json()["target_id"] == target["target_id"]
    source = preview.json()["source"]
    value = next(item for item in source if item["object_type"] == "logical_cell")
    assert value["object_type"] == "logical_cell"
    assert value["text"]
    assert value["table"]["row"] is not None
    assert value["table"]["column"] is not None
    assert "object_id" not in value
    assert all("object_id" not in item for item in preview.json()["context"])
