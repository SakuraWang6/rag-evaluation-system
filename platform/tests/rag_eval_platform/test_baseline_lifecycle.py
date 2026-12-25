"""Run the real C and D Workers against immutable development releases."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.util import find_spec
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from lxml import etree

from rag_eval.adapters.installed import installed_version
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    CandidateEvidence,
    DiscoveryMethod,
)
from rag_eval.cli import main
from rag_eval.contracts.observation import (
    CanonicalMappingRecord,
    MappingTier,
    ObservationCompleteness,
    ObservationStatus,
    ReverseMappingStatus,
    UnifiedTrace,
)
from rag_eval.datasets._public_docx import DocxProjection
from rag_eval.datasets.quick_demo import build_quick_demo
from rag_eval.evaluation.answers import AnswerVerdict, score_answer
from rag_eval.evaluation.unified import (
    FORMAL_CORE_METRIC_IDS,
    EvaluationMetric,
    EvaluationMetricStatus,
    EvaluationProfile,
    FailureKind,
    evaluate_unified_trace,
)
from rag_eval.jobs import JobRecord, JobStatus
from rag_eval.llm import LLMConfigurationService, LLMHealthStatus, LLMProviderConfig
from rag_eval.runs import RunArtifactCaseV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.worker.client import WorkerClient
from tests.rag_eval_platform.test_complex_table_canonicalization import _cell
from tests.rag_eval_platform.test_executor_integration import require_loopback_bind
from tests.rag_eval_platform.test_formal_release_lineage import _approve, _case_id
from tests.rag_eval_platform.test_system_routing_and_readiness import FakeSecrets

OFFLINE_MODELS = {
    "hybrid-rag": {
        "llm_binding": "deterministic",
        "llm_model": "extractive-v1",
        "embedding_binding": "deterministic_hash",
        "embedding_model": "hash-v1",
    },
    "closed-book": {"llm_binding": "deterministic", "llm_model": "deterministic"},
}
BUDGET = {"retrieval_candidate_k": 20, "final_context_k": 5, "max_context_tokens": 2048}


def _ids(name: str) -> dict[str, str]:
    return {"profile_id": name, "system_id": name, "profile_version": "1.0.0"}


@pytest.fixture(scope="module")
def baselines(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[PlatformService, TestClient]]:
    """Persist both connections, restart, then exercise real loopback Workers."""
    require_loopback_bind()
    paths = PlatformPaths(tmp_path_factory.mktemp("baselines"))
    initial = PlatformService(paths, automatic_semantic_reviews=False)
    with TestClient(create_app(initial, start_supervisor=False)) as client:
        profiles = client.get("/api/v1/product/profiles").json()
        for name, model in OFFLINE_MODELS.items():
            profile = next(item for item in profiles if item["profile_id"] == name)
            assert profile["adapter_id"] == profile["system_id"] == name
            assert profile["retrieval_supported"] == (name == "hybrid-rag")
            assert "deterministic" in profile["offline_bindings"]
            assert profile["query_modes"] == [
                "hybrid" if name == "hybrid-rag" else "closed_book"
            ]
            assert (
                profile["docker_available"] and not profile["direct_service_supported"]
            )
            assert initial.providers.get("docker").image_by_adapter[name] == (
                f"rag-eval-adapter-{name}:0.1.0"
            )
            # Test the platform interpreter fallback, independent of developer settings.
            with pytest.MonkeyPatch.context() as patch:
                key = name.upper().replace("-", "_")
                patch.delenv(f"RAG_EVAL_{key}_WORKER_PYTHON", raising=False)
                saved = client.post(
                    "/api/v1/product/systems",
                    json={
                        "connection": {
                            **_ids(name),
                            "display_name": profile["display_name"],
                            "logical_endpoint_ref": profile["default_logical_endpoint"],
                            "adapter_overrides": {"model": model},
                        }
                    },
                )
            assert saved.status_code == 200, saved.text
            assert saved.json()["provenance_capability"] == (
                "canonical" if name == "hybrid-rag" else "answer_only"
            )

    service = PlatformService(paths, automatic_semantic_reviews=False)
    with TestClient(create_app(service, start_supervisor=False)) as client:
        for name in OFFLINE_MODELS:
            system = service.system_resolver.resolve(name)
            assert system.command.python_executable == sys.executable
            assert system.command.adapter_factory == (
                f"rag_eval_{name.replace('-', '_')}_adapter.adapter:create_worker_definition"
            )
            if name == "closed-book":
                assert (
                    system.execution_metadata["provenance_capability"] == "answer_only"
                )
                assert "EMBEDDING_BINDING_HOST" not in system.command.environment
        yield service, client


def _execute(
    service: PlatformService,
    client: TestClient,
    name: str,
    release_id: str,
    **options: object,
) -> JobRecord:
    assert service.products is not None
    if not service.products.get_connection(name).readiness_is_current:
        tested = client.post(f"/api/v1/product/systems/{name}/test")
        assert tested.status_code == 200, tested.text
        assert tested.json()["status"] == "passed", tested.text
    root = "/api/v1/product/evaluation-drafts"
    draft = client.post(
        root,
        json={
            **_ids(name),
            "dataset_release_id": release_id,
            "query_overrides": BUDGET,
            **options,
        },
    )
    assert draft.status_code == 200, draft.text
    url = f"{root}/{draft.json()['draft_id']}"
    preview = client.get(f"{url}/preview")
    assert preview.status_code == 200, preview.text
    uses_gateway = "generation_provider_id" in options
    assert preview.json()["remote_confirmation_required"] is uses_gateway
    admission = client.post(
        f"{url}/finalize",
        json={
            "preview_digest": preview.json()["preview_digest"],
            "confirm_remote": uses_gateway,
        },
    )
    assert admission.status_code == 200, admission.text
    if "generation_provider_id" not in options:
        assert (
            admission.json()["experiment"]["adapter_config"]["model"]
            == OFFLINE_MODELS[name]
        )
    assert service.supervisor.run_once()
    return service.jobs.get(admission.json()["job"]["job_id"])


def _verified_cases(
    service: PlatformService, client: TestClient, job: JobRecord
) -> tuple[RunArtifactCaseV2, ...]:
    assert job.status == JobStatus.COMPLETED, job.error
    assert job.run_id
    assert main(["--home", str(service.paths.home), "verify-run", job.run_id]) == 0
    plan = service.run_history.plan(job.run_id)
    name = job.experiment.system_id
    assert plan.system.worker_profile_kind == "product_profile"
    assert plan.system.worker_profile_id == plan.system.adapter_id == name
    response = client.get(f"/api/v1/runs/{job.run_id}/summary").json()
    assert response["availability"] == "available" and response["verification"]["valid"]
    summary = response["summary"]
    assert summary["leaderboard_eligibility"]["eligible"] == (name == "hybrid-rag")
    cases = service.run_history.artifact_reader(job.run_id).cases()
    for case in cases:
        assert case.status == "completed", case.error
        assert case.adapter_result is not None
        result = assert_unified_observation_tck(
            case.adapter_result, adapter_id=name, system_id=name, case_id=case.case_id
        )
        assert result.telemetry["native_query_executions"] == 1
        version = installed_version(f"rag-eval-adapter-{name}")
        assert result.adapter_version == version
        if name == "hybrid-rag":
            root = Path(find_spec("rag_eval_hybrid_rag_adapter").origin).parent
            source = hashlib.sha256()
            for path in sorted(root.rglob("*.py")):
                source.update(path.relative_to(root).as_posix().encode() + b"\0")
                source.update(hashlib.sha256(path.read_bytes()).digest())
            assert result.system_version == f"{version}+src.{source.hexdigest()}"
        else:
            assert result.system_version == version
        trace = result.trace
        assert (
            trace.source_identity.source_sha256 == plan.original_document.source_sha256
        )
        assert (
            trace.prompt_trace.content and case.question in trace.prompt_trace.content
        )
        assert trace.answer.observation_status == ObservationStatus.OBSERVED
        verdict = score_answer(trace.answer.content, case.gold_answer)
        assert case.answer_judgment.reason == verdict.reason
        if verdict.verdict == AnswerVerdict.NEEDS_REVIEW:
            assert case.answer_judgment.status == "needs_review"
        else:
            assert case.answer_judgment.value == (
                "correct" if verdict.passed else "incorrect"
            )
    return cases


def _assert_unknown(metric: EvaluationMetric) -> None:
    assert metric.status == EvaluationMetricStatus.UNAVAILABLE
    assert metric.value is None and metric.reason
    assert (metric.lower_bound, metric.upper_bound) == (0, 1)


def _assert_retrieval(case: RunArtifactCaseV2, name: str) -> None:
    trace = case.adapter_result.trace
    stages = (
        trace.ingestion_catalog,
        trace.raw_retrieval,
        trace.ranked_retrieval,
        trace.final_context,
    )
    core = [case.evaluation.metric(key) for key in FORMAL_CORE_METRIC_IDS]
    assert len(core) == 7
    if name == "closed-book":
        for stage in stages:
            assert stage.observation_status == ObservationStatus.UNSUPPORTED
            assert stage.completeness == ObservationCompleteness.UNKNOWN
            assert not stage.items
        assert not trace.provenance_edges and not trace.canonical_mapping_records
        assert case.evidence_judgment.status == "unavailable"
        assert case.evaluation.failure.kind == FailureKind.UNOBSERVABLE
        for metric in core:
            _assert_unknown(metric)
        return

    for stage in stages:
        assert stage.observation_status == ObservationStatus.OBSERVED
        assert stage.completeness == ObservationCompleteness.COMPLETE
        assert stage.items
    assert all(
        item.content in trace.prompt_trace.content for item in trace.final_context.items
    )
    assert {item.canonical_object_id for item in case.gold.evidence} <= {
        edge.canonical_object_id
        for edge in trace.provenance_edges
        if edge.mapping_tier
        in {MappingTier.NATIVE_LINEAGE, MappingTier.DETERMINISTIC_CROSSWALK}
    }
    for metric in core:
        assert metric.status == EvaluationMetricStatus.OBSERVED, metric
        assert metric.lower_bound == metric.value == metric.upper_bound


@pytest.mark.parametrize("name", ["hybrid-rag", "closed-book"])
def test_offline_baselines_on_quick_demo(baselines, name: str) -> None:
    service, client = baselines
    suites = build_quick_demo(service)
    assert {suite.domain for suite in suites} == {"qasper", "tatqa"}
    for suite in suites:
        job = _execute(
            service, client, name, suite.members[0].release_id, repetitions=2
        )
        cases = _verified_cases(service, client, job)
        first = {case.case_id: case for case in cases if case.repetition == 1}
        second = {case.case_id: case for case in cases if case.repetition == 2}
        assert len(first) == len(second) == 5
        for case_id, case in first.items():
            _assert_retrieval(case, name)
            # Persisted latency belongs to telemetry. The entire actual trace,
            # including the ranked list, context, mappings and digests, is stable.
            assert case.adapter_result.trace == second[case_id].adapter_result.trace
            assert case.evaluation == second[case_id].evaluation
        if name == "hybrid-rag":
            example = first["basin" if suite.domain == "qasper" else "growth-rate"]
            assert (
                example.evaluation.metric("ranked_complete_evidence_recall@5").value
                == 1
            )


def _merged_release(service: PlatformService) -> str:
    """One eligible logical cell spans rows 2–3 and columns 2–3."""
    projection = DocxProjection()
    table = (
        b'<w:tbl xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:tblGrid><w:gridCol/><w:gridCol/><w:gridCol/></w:tblGrid>"
        b"<w:tr><w:trPr><w:tblHeader/></w:trPr>"
        + _cell("City")
        + _cell("Region", b'<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>')
        + b"</w:tr>"
        + _cell_row("Ningbo", "East", b'<w:vMerge w:val="restart"/>')
        + _cell_row("Hangzhou", "", b"<w:vMerge/>")
        + b"</w:tbl>"
    )
    projection.body.append(etree.fromstring(table))
    authoring, formal = service.authoring, service.formal_datasets
    assert authoring and formal
    source = authoring.upload_docx(
        filename="regions.docx", payload=projection.package()
    )
    dataset = authoring.analyze(source.authoring_dataset_id)
    targets = authoring.workflow.discover_targets(
        dataset, provider=DiscoveryMethod.RULE
    )
    (target,) = (
        item
        for item in targets
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="Which region contains both Ningbo and Hangzhou?",
        language="en",
    )
    authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="East",
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    _approve(authoring, dataset, candidate)
    return formal.freeze(
        dataset.authoring_dataset_id,
        release_version="1.0.0",
        case_ids=(_case_id(formal, candidate),),
        actor="fixture-release-manager",
    ).release_id


def _cell_row(city: str, region: str, merge: bytes) -> bytes:
    properties = b'<w:tcPr><w:gridSpan w:val="2"/>' + merge + b"</w:tcPr>"
    return b"<w:tr>" + _cell(city) + _cell(region, properties) + b"</w:tr>"


@pytest.fixture(scope="module")
def merged_case(baselines) -> RunArtifactCaseV2:
    service, client = baselines
    job = _execute(
        service,
        client,
        "hybrid-rag",
        _merged_release(service),
        adapter_overrides={"chunk_size": 14, "chunk_overlap": 0},
    )
    (case,) = _verified_cases(service, client, job)
    return case


def test_hybrid_merged_cell_requires_both_physical_rows(
    merged_case: RunArtifactCaseV2,
) -> None:
    _assert_retrieval(merged_case, "hybrid-rag")
    (evidence,) = merged_case.gold.evidence
    assert evidence.canonical_object_type == "logical_cell"
    trace = merged_case.adapter_result.trace
    edges = [
        edge
        for edge in trace.provenance_edges
        if edge.canonical_object_id == evidence.canonical_object_id
    ]
    assert {edge.coverage_status for edge in edges} == {"partial"}
    assert {
        (cell.row, cell.grid_span, cell.v_merge)
        for edge in edges
        for cell in edge.physical_cell_footprint
    } == {(2, 2, "restart"), (3, 2, "continue")}
    chunks = {edge.native_chunk_id for edge in edges}
    assert len(chunks) == 2
    ranks = {
        item.native_rank
        for item in trace.ranked_retrieval.items
        if item.native_chunk_id in chunks
    }
    assert len(ranks) == 2 and max(ranks) <= 5
    metric = merged_case.evaluation.metric
    assert metric("ranked_evidence_coverage@1").value == 0
    assert metric("ranked_complete_evidence_recall@5").value == 1
    assert metric("ranked_complete_evidence_mrr@5").value == pytest.approx(
        1 / max(ranks)
    )
    assert merged_case.evidence_judgment.value == "complete"


@pytest.mark.parametrize("gap", ["unmapped", "prefix"])
def test_hybrid_observation_gaps_retain_uncertainty(
    merged_case: RunArtifactCaseV2, gap: str
) -> None:
    """Replay a valid observation with missing mapping or incomplete order."""
    trace = merged_case.adapter_result.trace
    fields = dict(trace)
    for computed in ("schema_version", "trace_digest", "provenance_map_digest"):
        del fields[computed]
    if gap == "unmapped":
        # Clear only the affected logical cell. Positive mappings for the
        # table, its rows and its physical cells cannot stand in for it.
        object_id = merged_case.gold.evidence[0].canonical_object_id
        fields["provenance_edges"] = tuple(
            edge
            for edge in trace.provenance_edges
            if edge.canonical_object_id != object_id
        )
        kept = {edge.edge_id for edge in fields["provenance_edges"]}
        fields["canonical_mapping_records"] = tuple(
            CanonicalMappingRecord.build(
                canonical_object_id=object_id,
                expected_extent=record.expected_extent,
                reverse_mapping_status=ReverseMappingStatus.UNSUPPORTED,
                native_chunk_ids=(),
            )
            if record.canonical_object_id == object_id
            else record
            for record in trace.canonical_mapping_records
        )
        for key in ("raw_retrieval", "ranked_retrieval", "final_context"):
            stage = fields[key]
            items = tuple(
                item.model_copy(
                    update={
                        "provenance_edge_ids": tuple(
                            key for key in item.provenance_edge_ids if key in kept
                        )
                    }
                )
                for item in stage.items
            )
            fields[key] = stage.model_copy(update={"items": items})
    else:
        fields["ranked_retrieval"] = trace.ranked_retrieval.model_copy(
            update={
                "items": trace.ranked_retrieval.items[:1],
                "completeness": ObservationCompleteness.TRUNCATED,
                "proven_prefix_depth": 1,
            }
        )
    incomplete = UnifiedTrace.model_validate_json(
        UnifiedTrace.build(**fields).model_dump_json()
    )
    result = evaluate_unified_trace(
        merged_case.gold,
        incomplete,
        profile=EvaluationProfile(candidate_cutoff=20, context_budget=2048),
    )
    assert result.failure.kind == FailureKind.UNOBSERVABLE
    for key in FORMAL_CORE_METRIC_IDS:
        if gap == "prefix" and key.endswith("@1"):
            assert result.metric(key).value == 0
        else:
            _assert_unknown(result.metric(key))


def test_hybrid_version_change_between_health_and_prepare_blocks_queries(
    baselines, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = baselines
    original_health = WorkerClient.health

    def drifted_health(worker):
        report = original_health(worker)
        report.identity.system_version = "unexpected-build"
        return report

    monkeypatch.setattr(WorkerClient, "health", drifted_health)
    monkeypatch.setattr(
        WorkerClient, "query", lambda *_: pytest.fail("unexpected query")
    )
    suite = build_quick_demo(service)[0]
    job = _execute(service, client, "hybrid-rag", suite.members[0].release_id)
    assert job.status == JobStatus.FAILED
    assert "prepared identity differs from Worker identity" in job.error


@pytest.fixture
def gateway(tmp_path: Path, baselines, monkeypatch: pytest.MonkeyPatch):
    """Use a loopback OpenAI-compatible gateway with different keys per role."""
    service, _ = baselines
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), body))
            if self.path == "/v1/embeddings":
                response = {
                    "data": [
                        {"index": index, "embedding": [1, index]}
                        for index in reversed(range(len(body["input"])))
                    ]
                }
            elif self.path == "/v1/rerank":
                response = {
                    "results": [
                        {"index": index, "relevance_score": index}
                        for index in range(len(body["documents"]))
                    ]
                }
            elif self.path == "/v1/chat/completions":
                response = {
                    "choices": [
                        {"message": {"content": "25%"}, "finish_reason": "stop"}
                    ]
                }
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        secrets = FakeSecrets()
        llm = LLMConfigurationService(tmp_path / "gateway")
        monkeypatch.setattr(service, "llm", llm)
        monkeypatch.setattr(service.system_resolver, "llm", llm)
        monkeypatch.setattr(service.system_resolver, "secrets", secrets)
        monkeypatch.setenv("RERANK_BINDING_HOST", "http://127.0.0.1:1")

        current = llm.current()
        providers = [
            LLMProviderConfig(
                provider_id=role,
                display_name=role,
                kind="openai_compatible",
                endpoint=endpoint,
                api_key_ref=secrets.set(f"test-{role}-credential"),
            )
            for role in ("chat", "vector")
        ]
        llm.save(
            [*current.providers, *providers],
            current.bindings,
            actor="test",
            reason="gateway",
        )
        for provider in providers:
            llm.update_health(
                provider.provider_id,
                status=LLMHealthStatus.HEALTHY,
                models=[provider.provider_id],
                message=None,
            )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield calls, secrets, providers[1].api_key_ref
        finally:
            server.shutdown()
            thread.join()


def test_same_generator_with_and_without_document_context(baselines, gateway) -> None:
    """Compare C and D using the same question, provider, answer and rubric."""
    service, client = baselines
    calls, secrets, vector_ref = gateway
    suite = next(s for s in build_quick_demo(service) if s.domain == "tatqa")
    selection = {
        "generation_provider_id": "chat",
        "generation_model": "chat",
        "embedding_provider_id": "vector",
        "embedding_model": "vector",
    }
    for name in ("hybrid-rag", "closed-book"):
        if name == "closed-book":
            # A product model selection is paired. D must never even resolve
            # the embedding credential, regardless of the paired catalogue.
            secrets.delete(vector_ref)
        job = _execute(
            service,
            client,
            name,
            suite.members[0].release_id,
            case_ids=["growth-rate"],
            adapter_overrides=(
                {
                    "enable_rerank": True,
                    "rerank_binding": "jina",
                    "rerank_model": "test-ranker",
                }
                if name == "hybrid-rag"
                else {}
            ),
            **selection,
        )
        (case,) = _verified_cases(service, client, job)
        _assert_retrieval(case, name)
        assert case.answer_judgment.value == "correct"
        trace = case.adapter_result.trace
        assert calls[-1][:2] == ("/v1/chat/completions", "Bearer test-chat-credential")
        assert calls[-1][2]["messages"] == [
            {"role": "user", "content": trace.prompt_trace.content}
        ]
        assert "25%" not in trace.prompt_trace.content
        persisted = job.experiment.model_dump_json() + case.model_dump_json()
        assert "127.0.0.1" not in persisted
        assert (
            "test-chat-credential" not in persisted
            and "test-vector-credential" not in persisted
        )
        if name == "hybrid-rag":
            assert [path for path, _, _ in calls] == [
                "/v1/embeddings",
                "/v1/embeddings",
                "/v1/rerank",
                "/v1/chat/completions",
            ]
            assert calls[0][1] == calls[1][1] == "Bearer test-vector-credential"
            assert calls[0][2]["input"] == [
                item.content for item in trace.ingestion_catalog.items
            ]
            assert calls[1][2]["input"] == [case.question]
            reranked = calls[2][2]["documents"]
            assert reranked == [item.content for item in trace.raw_retrieval.items]
            assert reranked[::-1] == [
                item.content for item in trace.ranked_retrieval.items
            ]
            assert (
                "120" in trace.prompt_trace.content
                and "150" in trace.prompt_trace.content
            )
        else:
            assert len(calls) == 1
            instructions = job.experiment.adapter_config["generation"]["user_prompt"]
            assert (
                trace.prompt_trace.content
                == f"{instructions}\n\nQuestion: {case.question}"
            )
        calls.clear()
