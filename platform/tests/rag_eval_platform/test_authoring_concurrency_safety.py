"""CAS, publication, and crash-recovery safety for Authoring mutations."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    CandidateEvidence,
    CandidateState,
    DiscoveryJobPhase,
    DiscoveryJobStatus,
    DiscoveryMethod,
    GenerationJobItemState,
    GenerationJobStatus,
)
from rag_eval.authoring.service import AuthoringService
from rag_eval.authoring.workflow import _has_strong_normalized_answer_containment
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx


def _authoring_with_targets(tmp_path: Path) -> tuple[AuthoringService, object, list[object]]:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    targets = [
        item
        for item in authoring.workflow.discover_targets(
            dataset, provider=DiscoveryMethod.RULE
        )
        if item.generation_eligible
    ]
    return authoring, dataset, targets


def _resolution(target: object, answer: str = "42 ms") -> AnswerEvidenceCandidate:
    return AnswerEvidenceCandidate(
        answer_kind="text",
        canonical_answer=answer,
        evidence=[
            CandidateEvidence(
                source_object_id=target.primary_object_ids[0],  # type: ignore[attr-defined]
                required_group="direct-source",
            )
        ],
    )


def test_candidate_resolution_and_review_require_fresh_http_version(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.authoring is not None
    dataset = service.authoring.analyze(
        service.authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    target = next(
        item
        for item in service.authoring.workflow.discover_targets(
            dataset, provider=DiscoveryMethod.RULE
        )
        if item.generation_eligible
    )
    client = TestClient(create_app(service, start_supervisor=False))
    created = client.post(
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}/candidates",
        json={"editor": "writer", "target_id": target.target_id, "question": "延迟指标是多少？"},
    ).json()
    path = (
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}"
        f"/candidates/{created['candidate_id']}"
    )
    body = {
        "editor": "writer",
        "expected_candidate_version": created["version"],
        "resolution": _resolution(target).model_dump(mode="json"),
    }

    resolved = client.post(f"{path}/resolve", json=body)
    assert resolved.status_code == 200
    assert resolved.json()["version"] == created["version"] + 1

    stale_resolution = client.post(f"{path}/resolve", json=body)
    assert stale_resolution.status_code == 409
    assert "expected version" in stale_resolution.json()["detail"]

    missing_cas = client.post(
        f"{path}/review",
        json={"decision": "reject", "reviewer": "independent-reviewer"},
    )
    assert missing_cas.status_code == 422


def test_active_authoring_jobs_return_http_conflict_for_duplicate_create_and_retry(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.authoring is not None
    authoring = service.authoring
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
    candidate = authoring.workflow.create_question(
        dataset, editor="authoring-author", target_id=target.target_id, question="延迟指标是多少？"
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        expected_candidate_version=candidate.version,
        resolution=_resolution(target),
    )
    discovery = authoring.workflow.create_discovery_job(
        dataset, provider=DiscoveryMethod.RULE
    )
    generation = authoring.workflow.create_generation_job(
        dataset,
        target_ids=[target.target_id],
        provider=DiscoveryMethod.RULE,
    )
    quality = authoring.workflow.create_quality_assessment_job(
        dataset,
        candidate_ids=[candidate.candidate_id],
        provider=DiscoveryMethod.RULE,
    )
    root = f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}"
    client = TestClient(create_app(service, start_supervisor=False))

    calls = [
        (f"{root}/discovery-jobs", {"provider": "rule"}),
        (f"{root}/discovery-jobs/{discovery.job_id}/retry", {}),
        (
            f"{root}/generation-jobs",
            {"target_ids": [target.target_id], "provider": "rule"},
        ),
        (f"{root}/generation-jobs/{generation.job_id}/retry", {}),
        (
            f"{root}/quality-jobs",
            {"candidate_ids": [candidate.candidate_id], "provider": "rule"},
        ),
        (f"{root}/quality-jobs/{quality.job_id}/retry", {}),
    ]
    for path, body in calls:
        response = client.post(path, json=body)
        assert response.status_code == 409, (path, response.text)
        assert "already running" in response.json()["detail"]


def test_rejected_candidate_cannot_be_half_written_back_to_life(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.authoring is not None
    authoring = service.authoring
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
    candidate = authoring.workflow.create_question(
        dataset, editor="authoring-author", target_id=target.target_id, question="延迟指标是多少？"
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        expected_candidate_version=candidate.version,
        resolution=_resolution(target),
    )
    client = TestClient(create_app(service, start_supervisor=False))
    endpoint = (
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}"
        f"/candidates/{candidate.candidate_id}/review"
    )
    rejected = client.post(
        endpoint,
        json={
            "expected_candidate_version": candidate.version,
            "decision": "reject",
            "reviewer": "independent-reviewer",
        },
    )
    assert rejected.status_code == 200
    assert rejected.json()["state"] == CandidateState.REJECTED
    candidate_path = authoring.store.candidate_path(
        dataset.authoring_dataset_id, candidate.candidate_id
    )
    before_bytes = candidate_path.read_bytes()
    case_id = authoring.workflow.ledger.case_id_for_candidate(candidate.candidate_id)
    before_case_revisions = len(
        authoring.workflow.ledger.case_history(dataset.authoring_dataset_id, case_id)
    )

    stale_edit = client.post(
        endpoint,
        json={
            "expected_candidate_version": candidate.version,
            "decision": "edit",
            "reviewer": "independent-reviewer",
            "edited_question": "陈旧请求不应复活此候选。",
        },
    )

    assert stale_edit.status_code == 409
    assert candidate_path.read_bytes() == before_bytes
    assert len(
        authoring.workflow.ledger.case_history(dataset.authoring_dataset_id, case_id)
    ) == before_case_revisions


def test_generation_restart_does_not_automatically_replay_unknown_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, targets = _authoring_with_targets(tmp_path)
    job = authoring.workflow.create_generation_job(
        dataset, target_ids=[targets[0].target_id]
    )
    assert job.items[0].candidate_id is not None
    now = datetime.now(UTC)
    running_item = job.items[0].model_copy(
        update={
            "state": GenerationJobItemState.RUNNING,
            "attempts": 1,
            "started_at": now,
        }
    )
    authoring.workflow._save_generation_job(
        job.model_copy(
            update={
                "state": GenerationJobStatus.RUNNING,
                "started_at": now,
                "items": [running_item],
            }
        )
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("automatic recovery must not repeat a provider call")

    monkeypatch.setattr(authoring.workflow, "generate_question_and_answer", unexpected)
    monkeypatch.setattr(authoring.workflow, "generate_answer_evidence", unexpected)

    recovered = authoring.workflow.run_generation_job(dataset, job_id=job.job_id)

    assert recovered.state == GenerationJobStatus.FAILED
    assert recovered.items[0].state == GenerationJobItemState.FAILED
    assert (
        recovered.items[0].error_code
        == "generation_interrupted_unknown_outcome"
    )
    assert not authoring.store.candidate_path(
        dataset.authoring_dataset_id, running_item.candidate_id
    ).exists()


def test_generation_restart_recovers_persisted_candidate_without_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, targets = _authoring_with_targets(tmp_path)
    target = targets[0]
    job = authoring.workflow.create_generation_job(
        dataset, target_ids=[target.target_id]
    )
    candidate_id = job.items[0].candidate_id
    assert candidate_id is not None
    candidate = authoring.workflow.create_question(
        dataset,
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标是多少？",
        candidate_id=candidate_id,
    )
    authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        expected_candidate_version=candidate.version,
        resolution=_resolution(target),
    )
    now = datetime.now(UTC)
    authoring.workflow._save_generation_job(
        job.model_copy(
            update={
                "state": GenerationJobStatus.RUNNING,
                "started_at": now,
                "items": [
                    job.items[0].model_copy(
                        update={
                            "state": GenerationJobItemState.RUNNING,
                            "attempts": 1,
                            "started_at": now,
                        }
                    )
                ],
            }
        )
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("persisted candidate must be recovered without a provider")

    monkeypatch.setattr(authoring.workflow, "generate_question_and_answer", unexpected)
    monkeypatch.setattr(authoring.workflow, "generate_answer_evidence", unexpected)

    recovered = authoring.workflow.run_generation_job(dataset, job_id=job.job_id)

    assert recovered.state == GenerationJobStatus.COMPLETED
    assert recovered.items[0].state == GenerationJobItemState.SUCCEEDED
    assert recovered.items[0].candidate_id == candidate_id


def test_discovery_restart_requires_explicit_retry_without_replaying_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, _targets = _authoring_with_targets(tmp_path)
    job = authoring.workflow.create_discovery_job(dataset)
    running = job.model_copy(
        update={
            "state": DiscoveryJobStatus.RUNNING,
            "phase": DiscoveryJobPhase.AWAITING_MODEL,
            "started_at": datetime.now(UTC),
        }
    )
    authoring.workflow._save_discovery_job(running)

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("automatic recovery must not repeat discovery")

    monkeypatch.setattr(authoring.workflow, "_discover_targets", unexpected)
    recovered = authoring.workflow.run_discovery_job(dataset, job_id=job.job_id)

    assert recovered.state == DiscoveryJobStatus.FAILED
    assert recovered.error_code == "discovery_interrupted_unknown_outcome"


def test_quality_restart_fails_running_item_without_replaying_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, targets = _authoring_with_targets(tmp_path)
    candidate = authoring.workflow.create_question(
        dataset,
        editor="authoring-author",
        target_id=targets[0].target_id,
        question="受控延迟是多少？",
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        expected_candidate_version=candidate.version,
        resolution=_resolution(targets[0]),
    )
    job = authoring.workflow.create_quality_assessment_job(
        dataset,
        candidate_ids=[candidate.candidate_id],
    )
    now = datetime.now(UTC)
    running_item = job.items[0].model_copy(
        update={
            "state": GenerationJobItemState.RUNNING,
            "attempts": 1,
            "started_at": now,
        }
    )
    authoring.workflow._save_quality_assessment_job(
        job.model_copy(
            update={
                "state": GenerationJobStatus.RUNNING,
                "started_at": now,
                "items": [running_item],
            }
        )
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("automatic recovery must not repeat quality assessment")

    monkeypatch.setattr(authoring.workflow, "assess_candidate_semantically", unexpected)
    recovered = authoring.workflow.run_quality_assessment_job(
        dataset,
        job_id=job.job_id,
    )

    assert recovered.state == GenerationJobStatus.FAILED
    assert recovered.items[0].state == GenerationJobItemState.FAILED
    assert (
        recovered.items[0].error_code
        == "quality_assessment_interrupted_unknown_outcome"
    )


def test_blocked_cross_target_exact_question_is_a_hard_duplicate(
    tmp_path: Path,
) -> None:
    authoring, dataset, targets = _authoring_with_targets(tmp_path)
    assert len(targets) >= 2
    question = "文档表格中对应的内容是什么？"
    first = authoring.workflow.create_question(
        dataset, editor="authoring-author", target_id=targets[0].target_id, question=question
    )
    first = authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=first.candidate_id,
        expected_candidate_version=first.version,
        resolution=_resolution(targets[0], "第一项答案"),
    )
    authoring.workflow._save_candidate(
        dataset, first.model_copy(update={"state": CandidateState.BLOCKED})
    )
    second = authoring.workflow.create_question(
        dataset, editor="authoring-author", target_id=targets[1].target_id, question=question
    )
    second = authoring.workflow.resolve_answer_evidence(
        dataset,
        editor="authoring-author",
        candidate_id=second.candidate_id,
        expected_candidate_version=second.version,
        resolution=_resolution(targets[1], "第二项答案"),
    )

    duplicate_gate = next(
        item for item in second.gates if item.gate_id == "duplicate_template_overlap"
    )
    assert duplicate_gate.status == "FAIL"
    assert duplicate_gate.details["duplicate_type"] == "EXACT_DUPLICATE"
    assert first.candidate_id in duplicate_gate.details["duplicate_candidate_ids"]
    assert second.state == CandidateState.BLOCKED


def test_short_answer_fragment_is_not_an_alternative_containment_witness() -> None:
    answers = {"目前xx公司暂不涉及外包运维故此项不适用"}

    assert not _has_strong_normalized_answer_containment("外包运维", answers)
    assert _has_strong_normalized_answer_containment(
        "结果为目前xx公司暂不涉及外包运维故此项不适用", answers
    )
    assert _has_strong_normalized_answer_containment(
        "目前xx公司暂不涉及外包运维故此项不适", answers
    )
