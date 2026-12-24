from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    BenchmarkTargetCandidate,
    CandidateEvidence,
    DiscoveryMethod,
)
from rag_eval.authoring.providers import LocalOllamaProvider
from rag_eval.authoring.quality import (
    P0_REGRESSION_FIXTURES,
    REQUIRED_QUALITY_DIMENSIONS,
    AssessmentConfidence,
    AssessmentResult,
    AuditMethod,
    CandidateQualityAssessment,
    DeterministicIncompleteProof,
    GoldCompletenessStatus,
    QualityDimension,
    QualityFinding,
    QualityInputBinding,
    TargetAdmissionAssessment,
    target_admission_state,
)
from rag_eval.authoring.service import AuthoringService
from rag_eval.authoring.workflow import (
    _VERSION_AUTHORITY_PATTERN,
    AuthoringWorkflowError,
)
from rag_eval.datasets.formal import FormalDatasetError, FormalDatasetReleaseService
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import (
    mini_docx,
    verified_quality_decision,
)


def _resolved_candidate(tmp_path: Path):
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    targets = authoring.workflow.discover_targets(
        dataset, provider=DiscoveryMethod.RULE
    )
    target = next(
        item
        for item in targets
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标对应的数值是多少？",
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[
                CandidateEvidence(source_object_id=target.primary_object_ids[0])
            ],
        ),
    )
    return authoring, dataset, target, candidate


def _target_assessment(
    *,
    digest: str,
    result: AssessmentResult,
    method: AuditMethod,
) -> TargetAdmissionAssessment:
    return TargetAdmissionAssessment(
        assessment_id=f"assessment-{result.value.lower()}-{method.value.lower()}",
        target_revision_digest=digest,
        assessment_result=result,
        reason_codes=(),
        reason="fixture assessment",
        confidence=AssessmentConfidence.HIGH,
        needs_human_review=(
            method == AuditMethod.LLM_ASSISTED_SEMANTIC
            or result in {AssessmentResult.WARN, AssessmentResult.REVIEW}
        ),
        audit_method=method,
        assessor_identity="fixture-assessor",
    )


def test_authoring_rejects_canonical_values_that_do_not_match_answer_kind(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, candidate = _resolved_candidate(tmp_path)

    with pytest.raises(AuthoringWorkflowError, match="non-empty list"):
        authoring.workflow.resolve_answer_evidence(
            authoring.get(dataset.authoring_dataset_id),
            editor="authoring-author",
            candidate_id=candidate.candidate_id,
            expected_candidate_version=candidate.version,
            resolution=AnswerEvidenceCandidate(
                answer_kind="set",
                canonical_answer="42 ms",
                evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
            ),
        )

    with pytest.raises(AuthoringWorkflowError, match="scalar canonical answer"):
        authoring.workflow.resolve_answer_evidence(
            authoring.get(dataset.authoring_dataset_id),
            editor="authoring-author",
            candidate_id=candidate.candidate_id,
            expected_candidate_version=candidate.version,
            resolution=AnswerEvidenceCandidate(
                answer_kind="text",
                canonical_answer=["42 ms"],
                evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
            ),
        )


def test_target_assessment_policy_derives_one_non_conflicting_state() -> None:
    digest = "a" * 64
    assert target_admission_state(()) == "PENDING"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.PASS, method=AuditMethod.AUTOMATED_STRUCTURAL),)
    ) == "ADMITTED"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.PASS, method=AuditMethod.HUMAN_VERIFIED),)
    ) == "ADMITTED"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.PASS, method=AuditMethod.LLM_ASSISTED_SEMANTIC),)
    ) == "PENDING"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.WARN, method=AuditMethod.AUTOMATED_STRUCTURAL),)
    ) == "PENDING"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.REVIEW, method=AuditMethod.AUTOMATED_STRUCTURAL),)
    ) == "PENDING"
    assert target_admission_state(
        (_target_assessment(digest=digest, result=AssessmentResult.FAIL, method=AuditMethod.AUTOMATED_STRUCTURAL),)
    ) == "REJECTED"
    old_policy_pass = _target_assessment(
        digest=digest,
        result=AssessmentResult.PASS,
        method=AuditMethod.AUTOMATED_STRUCTURAL,
    ).model_copy(update={"policy_version": "authoring-quality-gate/old"})
    assert target_admission_state((old_policy_pass,)) == "PENDING"


def test_manual_target_uses_policy_and_rejected_revision_cannot_be_overridden(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    records = authoring.workflow._records(dataset.authoring_dataset_id)
    paragraph = next(
        item
        for item in records
        if item.get("block_kind") == "paragraph"
        and item.get("canonical_value") == "受控延迟为 42 ms。"
    )
    caption = next(
        item for item in records if item.get("block_kind") == "caption"
    )
    table_header = next(
        item
        for item in records
        if item.get("object_type") == "logical_cell"
        and item.get("canonical_value") == "数值"
    )

    admitted = authoring.workflow.create_target(
        authoring.get(dataset.authoring_dataset_id),
        capability="single_document_retrieval",
        source_object_ids=[str(paragraph["object_id"])],
        retrieval_route=["section", "text"],
        rationale="manual provenance does not replace policy",
    )
    rejected = authoring.workflow.create_target(
        authoring.get(dataset.authoring_dataset_id),
        capability="single_document_retrieval",
        source_object_ids=[str(caption["object_id"])],
        retrieval_route=["section", "text"],
        rationale="a very persuasive rationale still cannot admit a caption",
    )
    pending = authoring.workflow.create_target(
        authoring.get(dataset.authoring_dataset_id),
        capability="negative_candidate",
        source_object_ids=[str(paragraph["object_id"])],
        retrieval_route=["section", "scoped_absence"],
        rationale="manual semantic target requires independent review",
    )
    rejected_header = authoring.workflow.create_target(
        authoring.get(dataset.authoring_dataset_id),
        capability="table_lookup",
        source_object_ids=[str(table_header["object_id"])],
        retrieval_route=["table", "row", "cell"],
        rationale="HRQ-P0-01 header-only Gold regression fixture",
    )

    assert admitted.generation_eligible
    assert rejected.admission_state == "REJECTED"
    reviewed = authoring.workflow.review_target_admission(
        authoring.get(dataset.authoring_dataset_id),
        target_id=pending.target_id,
        decision=AssessmentResult.PASS,
        reviewer="independent-reviewer",
        reason="fixture reviewer verified the bounded negative target",
    )
    assert reviewed.generation_eligible
    rediscovered = authoring.workflow.discover_targets(
        authoring.get(dataset.authoring_dataset_id), provider=DiscoveryMethod.RULE
    )
    preserved = next(item for item in rediscovered if item.target_id == pending.target_id)
    assert preserved.admission_assessments == reviewed.admission_assessments
    assert set(P0_REGRESSION_FIXTURES) == {
        "HRQ-P0-01",
        "HRQ-P0-02",
        "HRQ-P0-03",
        "HRQ-P0-04",
    }
    assert "case-a3c206fcba4140e9b51b8ed4152dd4f9" in P0_REGRESSION_FIXTURES["HRQ-P0-01"]
    assert "case-1a91abee7ca046daaccc6ee1d638f1f8" in P0_REGRESSION_FIXTURES["HRQ-P0-02"]
    assert "candidate-7a0f13c385c04be2b1e8318d724d9fcb" in P0_REGRESSION_FIXTURES["HRQ-P0-03"]
    assert "candidate-a31f8ea7c8ec421e90ac55a3d9cef30d" in P0_REGRESSION_FIXTURES["HRQ-P0-04"]
    assert "table_header_as_primary" in rejected_header.admission_assessments[-1].reason_codes
    with pytest.raises(AuthoringWorkflowError, match="cannot be reassessed"):
        authoring.workflow.review_target_admission(
            authoring.get(dataset.authoring_dataset_id),
            target_id=rejected.target_id,
            decision=AssessmentResult.PASS,
            reviewer="independent-reviewer",
            reason="attempted override",
        )
    payload = rejected.model_dump(mode="json")
    payload["admission_assessments"].append(
        _target_assessment(
            digest=rejected.target_revision_digest or "0" * 64,
            result=AssessmentResult.PASS,
            method=AuditMethod.HUMAN_VERIFIED,
        ).model_dump(mode="json")
    )
    with pytest.raises(ValidationError, match="cannot be reassessed"):
        BenchmarkTargetCandidate.model_validate(payload)


def test_terminal_target_correction_creates_pending_successor_and_keeps_audit(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, candidate = _resolved_candidate(tmp_path)
    original_assessments = target.model_dump(mode="json")["admission_assessments"]

    superseded, successor = authoring.workflow.create_target_revision(
        authoring.get(dataset.authoring_dataset_id),
        target_id=target.target_id,
        reviewer="correction-owner",
        reason="the terminal admission decision needs correction",
    )

    assert superseded.superseded_by_target_id == successor.target_id
    assert not superseded.generation_eligible
    assert superseded.model_dump(mode="json")["admission_assessments"] == original_assessments
    assert successor.parent_target_id == target.target_id
    assert successor.revision_family_id == target.target_id
    assert successor.revision_number == 2
    assert successor.admission_state == "PENDING"
    assert not successor.generation_eligible
    with pytest.raises(AuthoringWorkflowError, match="not generation-eligible"):
        authoring.workflow.review(
            authoring.get(dataset.authoring_dataset_id),
            candidate_id=candidate.candidate_id,
            decision="edit",
            reviewer="independent-reviewer",
            edited_question="This historical candidate must not advance.",
        )
    reviewed = authoring.workflow.review_target_admission(
        authoring.get(dataset.authoring_dataset_id),
        target_id=successor.target_id,
        decision=AssessmentResult.PASS,
        reviewer="independent-reviewer",
        reason="verified the correction revision",
    )
    assert reviewed.generation_eligible
    with pytest.raises(AuthoringWorkflowError, match="already has a correction"):
        authoring.workflow.create_target_revision(
            authoring.get(dataset.authoring_dataset_id),
            target_id=target.target_id,
            reviewer="correction-owner",
            reason="attempted second successor",
        )


def test_advanced_batch_admission_is_atomic_and_human_verified(tmp_path: Path) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    targets = authoring.workflow.discover_targets(
        dataset, provider=DiscoveryMethod.RULE
    )
    pending = [item for item in targets if item.admission_state == "PENDING"][:2]
    assert len(pending) == 2

    updated = authoring.workflow.batch_admit_targets(
        authoring.get(dataset.authoring_dataset_id),
        target_ids=[item.target_id for item in pending],
        reviewer="coverage-reviewer",
        reason="advanced coverage review verified both targets",
    )

    assert len(updated) == 2
    assert all(item.generation_eligible for item in updated)
    assert all(
        item.admission_assessments[-1].audit_method == AuditMethod.HUMAN_VERIFIED
        for item in updated
    )
    before = authoring.workflow.list_targets(
        authoring.get(dataset.authoring_dataset_id)
    )
    with pytest.raises(AuthoringWorkflowError, match="unknown target"):
        authoring.workflow.batch_admit_targets(
            authoring.get(dataset.authoring_dataset_id),
            target_ids=["missing-target", pending[0].target_id],
            reviewer="coverage-reviewer",
            reason="must not partially commit",
        )
    after = authoring.workflow.list_targets(
        authoring.get(dataset.authoring_dataset_id)
    )
    assert after == before


def test_version_authority_rule_does_not_treat_ip_addresses_or_bare_release_as_version() -> None:
    assert _VERSION_AUTHORITY_PATTERN.search("版本：V2.0")
    assert _VERSION_AUTHORITY_PATTERN.search("批准单位：安全委员会")
    assert not _VERSION_AUTHORITY_PATTERN.search("192.168.1.1")
    assert not _VERSION_AUTHORITY_PATTERN.search("2001:db8::1")
    assert not _VERSION_AUTHORITY_PATTERN.search("发布")


def test_invalid_model_citation_is_retained_as_a_rejected_proposal(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    proposed = authoring.workflow._proposal_targets(
        dataset,
        {
            "targets": [
                {
                    "capability": "single_document_retrieval",
                    "source_object_ids": ["invented-object-id"],
                    "retrieval_route": ["section", "text"],
                    "confidence": 0.9,
                    "rationale": "model supplied an invalid citation",
                }
            ]
        },
        provider=DiscoveryMethod.OLLAMA,
        metadata={"provider": "fixture"},
    )
    assessed = authoring.workflow._assess_target_snapshot(
        dataset,
        proposed,
        authoring.workflow._records(dataset.authoring_dataset_id),
    )

    assert len(assessed) == 1
    assert assessed[0].admission_state == "REJECTED"
    assert "invalid_model_citation" in assessed[0].flags
    assert "primary_object_missing" in assessed[0].admission_assessments[-1].reason_codes


def test_target_api_keeps_default_census_and_filters_generation_eligibility(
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
    client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze")
    discovered = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    ).json()

    census = client.get(
        f"/api/v1/authoring/datasets/{dataset_id}/targets"
    ).json()
    eligible = client.get(
        f"/api/v1/authoring/datasets/{dataset_id}/targets",
        params={"generation_eligible": "true"},
    ).json()
    rejected = client.get(
        f"/api/v1/authoring/datasets/{dataset_id}/targets",
        params={"admission_state": "REJECTED"},
    ).json()
    pilot = client.get(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/successor-pilot-selection"
    )

    assert {item["target_id"] for item in census} == {
        item["target_id"] for item in discovered
    }
    assert eligible and all(item["generation_eligible"] for item in eligible)
    assert rejected and all(item["admission_state"] == "REJECTED" for item in rejected)
    assert pilot.status_code == 200
    assert pilot.json()["selected_count"] == len(pilot.json()["target_ids"])

    mixed = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/generation-jobs",
        json={"target_ids": [eligible[0]["target_id"], rejected[0]["target_id"]]},
    )
    assert mixed.status_code == 400
    assert rejected[0]["target_id"] in mixed.json()["detail"]


def test_target_revision_and_advanced_batch_admission_api(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    uploaded = client.post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )
    dataset_id = uploaded.json()["authoring_dataset_id"]
    client.post(f"/api/v1/authoring/datasets/{dataset_id}/analyze")
    targets = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    ).json()
    terminal = next(item for item in targets if item["admission_state"] != "PENDING")
    pending = [item for item in targets if item["admission_state"] == "PENDING"][:2]
    assert len(pending) == 2

    revision = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/{terminal['target_id']}/revisions",
        json={"reviewer": "correction-owner", "reason": "correct terminal state"},
    )
    assert revision.status_code == 201
    assert revision.json()["superseded"]["generation_eligible"] is False
    assert revision.json()["successor"]["admission_state"] == "PENDING"
    assert revision.json()["successor"]["parent_target_id"] == terminal["target_id"]

    batch = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/admission-reviews/batch",
        json={
            "target_ids": [item["target_id"] for item in pending],
            "reviewer": "coverage-reviewer",
            "reason": "advanced coverage verified against the source",
        },
    )
    assert batch.status_code == 200
    assert len(batch.json()["targets"]) == 2
    assert all(item["generation_eligible"] for item in batch.json()["targets"])


def test_successor_pilot_selection_is_stable_and_does_not_force_quota_fill(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx", payload=mini_docx()
        ).authoring_dataset_id
    )
    authoring.workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)

    first = authoring.workflow.select_successor_pilot_targets(
        authoring.get(dataset.authoring_dataset_id)
    )
    second = authoring.workflow.select_successor_pilot_targets(
        authoring.get(dataset.authoring_dataset_id)
    )

    assert first == second
    assert len(first.prose_target_ids) <= 12
    assert len(first.table_target_ids) <= 12
    assert len(first.target_ids) < 24
    targets = {
        item.target_id: item
        for item in authoring.workflow.list_targets(
            authoring.get(dataset.authoring_dataset_id)
        )
    }
    assert all(targets[target_id].generation_eligible for target_id in first.target_ids)


def test_generation_worker_rechecks_admission_before_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    target = next(item for item in targets if item.generation_eligible)
    rejected = next(item for item in targets if item.admission_state == "REJECTED")

    with pytest.raises(AuthoringWorkflowError, match="not generation-eligible"):
        authoring.workflow.generate_question(
            authoring.get(dataset.authoring_dataset_id),
            target_id=rejected.target_id,
        )
    with pytest.raises(AuthoringWorkflowError, match="not generation-eligible"):
        authoring.workflow.generate_question_and_answer(
            authoring.get(dataset.authoring_dataset_id),
            target_id=rejected.target_id,
        )

    job = authoring.workflow.create_generation_job(
        authoring.get(dataset.authoring_dataset_id),
        target_ids=[target.target_id],
    )
    withdrawn = target.model_copy(
        update={
            "admission_assessments": [
                *target.admission_assessments,
                _target_assessment(
                    digest=target.target_revision_digest or "0" * 64,
                    result=AssessmentResult.FAIL,
                    method=AuditMethod.AUTOMATED_STRUCTURAL,
                ),
            ]
        }
    )
    authoring.workflow._save_target_snapshot(
        authoring.get(dataset.authoring_dataset_id),
        [withdrawn if item.target_id == target.target_id else item for item in targets],
    )
    called = False

    def unexpected_model_call(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("model must not be called")

    monkeypatch.setattr(
        authoring.workflow, "generate_question_and_answer", unexpected_model_call
    )
    completed = authoring.workflow.run_generation_job(
        authoring.get(dataset.authoring_dataset_id), job_id=job.job_id
    )

    assert not called
    assert completed.items[0].error_code == "target_not_generation_eligible"
    with pytest.raises(AuthoringWorkflowError, match="not generation-eligible"):
        authoring.workflow.retry_generation_job(
            authoring.get(dataset.authoring_dataset_id), job_id=job.job_id
        )


def test_candidate_human_pass_is_exact_and_old_assessment_becomes_stale(
    tmp_path: Path,
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)
    with pytest.raises(AuthoringWorkflowError, match="HUMAN_VERIFIED"):
        authoring.workflow.review(
            authoring.get(dataset.authoring_dataset_id),
            candidate_id=candidate.candidate_id,
            decision="accept",
            reviewer="independent-reviewer",
        )

    decision = verified_quality_decision(
        authoring, dataset, candidate.candidate_id
    )
    assessment = authoring.workflow.record_human_quality_assessment(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        reviewer="independent-reviewer",
        decision=decision,
    )
    assert assessment.human_release_eligible
    assert not authoring.workflow.quality_assessment_is_stale(
        authoring.get(dataset.authoring_dataset_id), assessment
    )

    edited = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        decision="edit",
        reviewer="independent-reviewer",
        edited_question="受控延迟指标的数值是多少？",
    )
    assert edited.version == candidate.version + 1
    assert authoring.workflow.quality_assessment_is_stale(
        authoring.get(dataset.authoring_dataset_id), assessment
    )


def test_structural_quality_refresh_replaces_only_stale_policy_result_and_is_idempotent(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    authoring = service.authoring
    assert authoring is not None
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
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标对应的数值是多少？",
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[
                CandidateEvidence(source_object_id=target.primary_object_ids[0])
            ],
        ),
    )
    original = authoring.workflow.list_quality_assessments(
        authoring.get(dataset.authoring_dataset_id), candidate_id=candidate.candidate_id
    )[-1]
    client = TestClient(create_app(service, start_supervisor=False))
    endpoint = (
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}/candidates/"
        f"{candidate.candidate_id}/quality-assessments/structural"
    )

    current = client.post(endpoint)
    assert current.status_code == 200
    assert current.json()["assessment_id"] == original.assessment_id
    assert current.json()["stale"] is False

    edited = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        expected_candidate_version=candidate.version,
        decision="edit",
        reviewer="independent-reviewer",
        edited_question="受控延迟指标的数值是多少？",
    )
    refreshed = client.post(endpoint)
    assert refreshed.status_code == 200
    assert refreshed.json()["assessment_id"] != original.assessment_id
    assert refreshed.json()["candidate_version"] == edited.version
    assert refreshed.json()["binding"]["policy_version"] == "authoring-quality-gate/1.1"
    assert len(refreshed.json()["alternative_candidates"]) <= 8
    assert client.post(endpoint).json()["assessment_id"] == refreshed.json()["assessment_id"]

    history = client.get(endpoint.removesuffix("/structural")).json()
    assert [item["stale"] for item in history] == [True, False]


def test_successor_release_profile_enforces_case_and_capability_minimums(
    tmp_path: Path,
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)
    approved = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        decision="accept",
        reviewer="independent-reviewer",
        quality_decision=verified_quality_decision(
            authoring, dataset, candidate.candidate_id
        ),
    )
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store,
        release_root=tmp_path / "formal-releases",
    )
    case_id = formal.ledger.case_id_for_candidate(approved.candidate_id)

    with pytest.raises(FormalDatasetError, match="formal validation failed"):
        formal.freeze(
            dataset.authoring_dataset_id,
            release_version="successor-pilot-1",
            case_ids=(case_id,),
            actor="release-manager",
            quality_profile="successor_pilot",
        )
    report = formal.validate(
        dataset.authoring_dataset_id,
        case_revision_ids=(
            formal.ledger.current_case(
                dataset.authoring_dataset_id, case_id
            ).case_revision_id,
        ),
        gold_revision_ids=(
            formal.ledger.current_gold_for_case(
                dataset.authoring_dataset_id, case_id
            ).gold_revision_id,
        ),
        require_quality_admission=True,
        quality_profile="successor_pilot",
        known_p0_regressions=("HRQ-P0-01",),
    )
    pilot = next(
        item for item in report.findings if item.rule_id == "release.successor_pilot_gate"
    )
    assert pilot.result == "FAIL"
    assert "HRQ-P0-01" in pilot.message


def test_human_completeness_requires_review_of_every_discovered_candidate(
    tmp_path: Path,
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)
    alternatives = authoring.workflow.discover_alternative_evidence(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
    )
    assert alternatives
    assert len(alternatives) <= 8
    methods = {
        method for alternative in alternatives for method in alternative.discovery_methods
    }
    assert "normalized_answer_containment" in methods
    assert "bm25" in methods
    records = {
        str(item["object_id"]): item
        for item in authoring.workflow._records(dataset.authoring_dataset_id)
    }
    omitted_paragraph = next(
        item
        for item in alternatives
        if records[item.canonical_object_id].get("block_kind") == "paragraph"
        and "42 ms" in str(records[item.canonical_object_id].get("canonical_value"))
    )
    assert omitted_paragraph.alternative_id
    with pytest.raises(AuthoringWorkflowError, match="exact current alternative"):
        authoring.workflow.record_human_quality_assessment(
            authoring.get(dataset.authoring_dataset_id),
            candidate_id=candidate.candidate_id,
            reviewer="independent-reviewer",
            decision=verified_quality_decision(
                authoring, dataset, candidate.candidate_id
            ).model_copy(update={"alternative_reviews": ()}),
        )


def test_structural_proximity_alone_does_not_create_human_alternative_work(
    tmp_path: Path,
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)
    alternatives = authoring.workflow.discover_alternative_evidence(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
    )

    semantic_methods = {
        "normalized_witness_exact",
        "normalized_answer_containment",
        "lexical_overlap",
        "bm25",
    }
    for alternative in alternatives:
        assert semantic_methods.intersection(alternative.discovery_methods)


def test_positive_target_abstention_is_blocked_by_hrq_p0_03(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, _candidate = _resolved_candidate(tmp_path)
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="表格给出的受控时延是多少？",
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="abstain",
            negative_scope_object_ids=target.primary_object_ids,
            negative_rationale="incorrect fixture abstention",
        ),
    )

    gate = next(item for item in candidate.gates if item.gate_id == "negative_absence")
    assessment = authoring.workflow.list_quality_assessments(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
    )[-1]
    findings = {item.dimension: item for item in assessment.findings}
    assert candidate.state == "blocked"
    assert gate.status == "FAIL"
    assert findings[QualityDimension.ANSWER_CORRECTNESS].judgment == "FAIL"
    assert findings[QualityDimension.QUESTION_NATURALNESS].judgment == "REVIEW"


def test_caption_cannot_replace_table_primary_evidence_hrq_p0_04(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, _candidate = _resolved_candidate(tmp_path)
    caption = next(
        item
        for item in authoring.workflow._records(dataset.authoring_dataset_id)
        if item.get("block_kind") == "caption"
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="该表格记录的性能数值是什么？",
    )
    candidate = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[
                CandidateEvidence(source_object_id=str(caption["object_id"]))
            ],
        ),
    )

    gate = next(
        item
        for item in candidate.gates
        if item.gate_id == "target_primary_evidence_alignment"
    )
    assessment = authoring.workflow.list_quality_assessments(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
    )[-1]
    findings = {item.dimension: item for item in assessment.findings}
    assert candidate.state == "blocked"
    assert gate.status == "FAIL"
    assert findings[QualityDimension.EVIDENCE_SUPPORT].judgment == "FAIL"
    assert findings[QualityDimension.ANSWER_CORRECTNESS].judgment == "REVIEW"


def test_duplicate_gate_distinguishes_normalized_duplicate_from_semantic_review(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, _candidate = _resolved_candidate(tmp_path)
    duplicate = authoring.workflow.create_question(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        target_id=target.target_id,
        question="延迟指标 对应的数值是多少?",
    )
    duplicate = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset.authoring_dataset_id),
        editor="authoring-author",
        candidate_id=duplicate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer="42 ms",
            evidence=[
                CandidateEvidence(source_object_id=target.primary_object_ids[0])
            ],
        ),
    )
    assessment = authoring.workflow.list_quality_assessments(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=duplicate.candidate_id,
    )[-1]
    finding = next(
        item
        for item in assessment.findings
        if item.dimension == QualityDimension.DUPLICATE_STATUS
    )

    assert duplicate.state == "blocked"
    assert finding.judgment == AssessmentResult.FAIL
    assert finding.reason.startswith("NORMALIZED_DUPLICATE")


def test_llm_assessment_cannot_confirm_completeness_or_become_release_authority() -> None:
    binding = QualityInputBinding.build(
        case_revision_id="case-revision-fixture",
        gold_revision_id="gold-revision-fixture",
        question={"question": "fixture"},
        answer={"canonical": "answer"},
        gold_semantics={"evidence": []},
        target_revision_digest="a" * 64,
        canonical_document_digest="b" * 64,
    )
    findings = tuple(
        QualityFinding(
            dimension=dimension,
            judgment=AssessmentResult.PASS,
            reason="LLM proposal only",
            confidence=AssessmentConfidence.MEDIUM,
            needs_human_review=True,
            audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
        )
        for dimension in REQUIRED_QUALITY_DIMENSIONS
    )
    with pytest.raises(ValidationError, match="cannot confirm Gold incompleteness"):
        CandidateQualityAssessment(
            quality_schema_version="1.1",
            assessment_id="quality-assessment-fixture",
            candidate_id="candidate-fixture",
            candidate_version=1,
            question_type="single_document_retrieval",
            binding=binding,
            assessment_result=AssessmentResult.PASS,
            overall_reason="advisory only",
            confidence=AssessmentConfidence.MEDIUM,
            needs_human_review=True,
            findings=findings,
            gold_completeness=GoldCompletenessStatus.CONFIRMED_INCOMPLETE,
            audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
            assessor_identity="fixture-model",
        )

    with pytest.raises(ValidationError, match="may only propose"):
        CandidateQualityAssessment(
            quality_schema_version="1.1",
            assessment_id="quality-assessment-no-alternative",
            candidate_id="candidate-fixture",
            candidate_version=1,
            question_type="single_document_retrieval",
            binding=binding,
            assessment_result=AssessmentResult.PASS,
            overall_reason="advisory only",
            confidence=AssessmentConfidence.MEDIUM,
            needs_human_review=True,
            findings=findings,
            gold_completeness=GoldCompletenessStatus.NO_ALTERNATIVE_FOUND,
            audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
            assessor_identity="fixture-model",
        )

    advisory = CandidateQualityAssessment(
        quality_schema_version="1.1",
        assessment_id="quality-assessment-fixture",
        candidate_id="candidate-fixture",
        candidate_version=1,
        question_type="single_document_retrieval",
        binding=binding,
        assessment_result=AssessmentResult.PASS,
        overall_reason="advisory only",
        confidence=AssessmentConfidence.MEDIUM,
        needs_human_review=True,
        findings=findings,
        gold_completeness=GoldCompletenessStatus.HUMAN_REVIEW_REQUIRED,
        audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
        assessor_identity="fixture-model",
    )
    assert not advisory.human_release_eligible


def test_automated_confirmed_incomplete_requires_machine_checkable_proof() -> None:
    binding = QualityInputBinding.build(
        case_revision_id="case-revision-fixture",
        gold_revision_id="gold-revision-fixture",
        question={"question": "fixture"},
        answer={"canonical": "answer"},
        gold_semantics={"evidence": ["registered"]},
        target_revision_digest="a" * 64,
        canonical_document_digest="b" * 64,
    )
    findings = tuple(
        QualityFinding(
            dimension=dimension,
            judgment=(
                AssessmentResult.FAIL
                if dimension == QualityDimension.GOLD_COMPLETENESS
                else AssessmentResult.REVIEW
            ),
            reason="deterministic proof fixture",
            confidence=AssessmentConfidence.HIGH,
            needs_human_review=dimension != QualityDimension.GOLD_COMPLETENESS,
            audit_method=AuditMethod.AUTOMATED_STRUCTURAL,
        )
        for dimension in REQUIRED_QUALITY_DIMENSIONS
    )
    alternative = {
        "alternative_id": "alternative-fixture",
        "canonical_object_id": "block:fixture",
        "discovery_methods": ("normalized_witness_exact",),
        "score": 1.0,
        "rationale": "same normalized witness on an independent path",
        "exact_normalized_witness": True,
    }
    payload = {
        "quality_schema_version": "1.1",
        "assessment_id": "quality-assessment-confirmed-fixture",
        "candidate_id": "candidate-fixture",
        "candidate_version": 1,
        "question_type": "single_document_retrieval",
        "binding": binding,
        "assessment_result": AssessmentResult.FAIL,
        "overall_reason": "omitted exact witness",
        "confidence": AssessmentConfidence.HIGH,
        "needs_human_review": False,
        "findings": findings,
        "gold_completeness": GoldCompletenessStatus.CONFIRMED_INCOMPLETE,
        "alternative_candidates": (alternative,),
        "evidence_complete": False,
        "audit_method": AuditMethod.AUTOMATED_STRUCTURAL,
        "assessor_identity": "candidate-quality-policy",
    }
    with pytest.raises(ValidationError, match="exact deterministic proof"):
        CandidateQualityAssessment(**payload)

    confirmed = CandidateQualityAssessment(
        **payload,
        deterministic_incomplete_proof=DeterministicIncompleteProof(
            verified_support_assessment_id="quality-assessment-human-support",
            omitted_alternative_id="alternative-fixture",
            matching_normalized_witness_digest="c" * 64,
        ),
    )
    assert confirmed.gold_completeness == GoldCompletenessStatus.CONFIRMED_INCOMPLETE


def test_llm_quality_job_persists_advisory_results_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)

    def proposal(_self, *, task, source, prompt, seed):
        assert _self.timeout_seconds == 120.0
        assert task == "candidate_quality_assessment"
        assert source[0]["current_candidate"]["question"] == candidate.question
        assert "duplicate_candidates are comparison inputs" in prompt
        assert "advisory only" in prompt
        screenings = {
            item["alternative_id"]: {
                "judgment": "UNCERTAIN",
                "reason": "candidate needs human review",
                "confidence": "MEDIUM",
                "needs_human_review": True,
            }
            for item in source[0]["alternative_candidates"]
        }
        return {
            "overall_reason": "model proposes a semantic pass",
            "gold_completeness": "HUMAN_REVIEW_REQUIRED",
            "findings": {
                dimension.value: {
                    "judgment": "PASS",
                    "reason": "model proposal",
                    "confidence": "MEDIUM",
                    "needs_human_review": True,
                }
                for dimension in REQUIRED_QUALITY_DIMENSIONS
            },
            "alternative_screenings": screenings,
        }

    monkeypatch.setattr(LocalOllamaProvider, "propose", proposal)
    job = authoring.workflow.create_quality_assessment_job(
        authoring.get(dataset.authoring_dataset_id),
        candidate_ids=[candidate.candidate_id],
    )
    completed = authoring.workflow.run_quality_assessment_job(
        authoring.get(dataset.authoring_dataset_id), job_id=job.job_id
    )

    assert completed.state == "completed"
    assert completed.items[0].assessment_id is not None
    assessment = authoring.workflow.list_quality_assessments(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
    )[-1]
    assert assessment.audit_method == AuditMethod.LLM_ASSISTED_SEMANTIC
    assert assessment.assessment_result == AssessmentResult.PASS
    assert not assessment.human_release_eligible


def test_queued_quality_job_cancels_without_calling_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring, dataset, _target, candidate = _resolved_candidate(tmp_path)
    job = authoring.workflow.create_quality_assessment_job(
        authoring.get(dataset.authoring_dataset_id),
        candidate_ids=[candidate.candidate_id],
        timeout_seconds=11.0,
    )

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cancelled quality job must not call a provider")

    monkeypatch.setattr(
        authoring.workflow, "assess_candidate_semantically", unexpected
    )
    cancelled = authoring.workflow.cancel_quality_assessment_job(
        authoring.get(dataset.authoring_dataset_id), job_id=job.job_id
    )
    replayed = authoring.workflow.run_quality_assessment_job(
        authoring.get(dataset.authoring_dataset_id), job_id=job.job_id
    )

    assert cancelled.state == "cancelled"
    assert cancelled.timeout_seconds == 11.0
    assert cancelled.items[0].state == "cancelled"
    assert replayed == cancelled


def test_local_ollama_uses_strict_schema_only_for_candidate_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"response": '{"overall_reason":"ok","gold_completeness":"HUMAN_REVIEW_REQUIRED","findings":{},"alternative_screenings":{}}'}

    def fake_post(*_args: object, **kwargs: Any) -> _Response:
        captured.append(kwargs["json"])
        return _Response()

    monkeypatch.setattr("rag_eval.authoring.providers.httpx.post", fake_post)
    provider = LocalOllamaProvider()
    provider.propose(
        task="candidate_quality_assessment",
        source=[
            {
                "alternative_candidates": [
                    {"alternative_id": "alternative-a"}
                ]
            }
        ],
        prompt="quality",
        seed=7,
    )
    provider.propose(task="question", source=[], prompt="question", seed=7)

    quality_format = captured[0]["format"]
    assert isinstance(quality_format, dict)
    finding_format = quality_format["properties"]["findings"]
    assert set(finding_format["properties"]) == {
        dimension.value for dimension in REQUIRED_QUALITY_DIMENSIONS
    }
    assert set(finding_format["required"]) == set(finding_format["properties"])
    assert finding_format["additionalProperties"] is False
    assert quality_format["properties"]["gold_completeness"]["enum"] == [
        "LIKELY_INCOMPLETE",
        "HUMAN_REVIEW_REQUIRED",
    ]
    screening_format = quality_format["properties"]["alternative_screenings"]
    assert set(screening_format["properties"]) == {"alternative-a"}
    assert screening_format["required"] == ["alternative-a"]
    assert screening_format["additionalProperties"] is False
    assert captured[1]["format"] == "json"


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("case_revision_id", "case-revision-other"),
        ("gold_revision_id", "gold-revision-other"),
        ("question", {"question": "changed"}),
        ("answer", {"canonical": "changed"}),
        ("gold_semantics", {"evidence": ["changed"]}),
        ("target_revision_digest", "c" * 64),
        ("canonical_document_digest", "d" * 64),
        ("policy_version", "authoring-quality-gate/other"),
    ],
)
def test_quality_input_digest_changes_for_every_bound_component(
    change: str, value: object
) -> None:
    base = {
        "case_revision_id": "case-revision-fixture",
        "gold_revision_id": "gold-revision-fixture",
        "question": {"question": "fixture"},
        "answer": {"canonical": "answer"},
        "gold_semantics": {"evidence": []},
        "target_revision_digest": "a" * 64,
        "canonical_document_digest": "b" * 64,
        "policy_version": "authoring-quality-gate/1.0",
    }
    original = QualityInputBinding.build(**base)
    changed = QualityInputBinding.build(**{**base, change: value})
    assert changed.input_digest != original.input_digest


def test_current_editor_requires_a_different_reviewer_to_approve(
    tmp_path: Path,
) -> None:
    authoring, dataset, _, candidate = _resolved_candidate(tmp_path)
    workflow = authoring.workflow
    edited = workflow.review(
        dataset,
        candidate_id=candidate.candidate_id,
        decision="edit",
        expected_candidate_version=candidate.version,
        reviewer="editor",
        edited_question="表格中的延迟数值为多少？",
    )
    decision = verified_quality_decision(authoring, dataset, candidate.candidate_id)

    def approve(reviewer: str):
        return workflow.review(
            dataset,
            candidate_id=edited.candidate_id,
            expected_candidate_version=edited.version,
            reviewer=reviewer,
            decision="accept",
            quality_decision=decision,
        )

    with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
        approve(" editor ")
    assert workflow.list_approved(dataset) == []
    approved = approve("peer")
    assert approved.version == edited.version
    assert workflow.list_approved(dataset)[0].approved_by == "peer"
    ledger = workflow.ledger
    history = ledger.case_history(
        dataset.authoring_dataset_id, ledger.case_id_for_candidate(edited.candidate_id)
    )
    assert history[-1].actor == "editor"
    assert history[-1].draft.origin == history[0].draft.origin


def test_question_and_gold_keep_their_own_editors_across_independent_revisions(
    tmp_path: Path,
) -> None:
    authoring, dataset, _, candidate = _resolved_candidate(tmp_path)
    workflow = authoring.workflow
    identifier = candidate.candidate_id
    workflow.review(
        dataset,
        candidate_id=identifier,
        decision="edit",
        reviewer="writer",
        edited_question="表格中报告的延迟指标是多少？",
    )
    changed = candidate.answer_evidence.model_copy(
        update={"accepted_values": ["42 milliseconds"]}
    )
    updated = workflow.review(
        dataset,
        candidate_id=identifier,
        decision="edit",
        reviewer="annotator",
        edited_resolution=changed,
    )
    decision = verified_quality_decision(authoring, dataset, identifier)
    for editor in ("writer", "annotator"):
        with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
            workflow.review(
                dataset,
                candidate_id=identifier,
                decision="accept",
                reviewer=editor,
                expected_candidate_version=updated.version,
                quality_decision=decision,
            )
    accepted = workflow.review(
        dataset,
        candidate_id=identifier,
        decision="accept",
        reviewer="peer",
        expected_candidate_version=updated.version,
        quality_decision=decision,
    )
    assert accepted.answer_evidence == changed
    ledger = workflow.ledger
    case_id = ledger.case_id_for_candidate(identifier)
    assert ledger.current_case(dataset.authoring_dataset_id, case_id).actor == "writer"
    assert (
        ledger.current_gold(
            dataset.authoring_dataset_id, ledger.gold_id_for_case(case_id)
        ).actor
        == "annotator"
    )


def test_continuing_ones_own_edit_is_a_revision_and_never_an_independent_review(
    tmp_path: Path,
) -> None:
    authoring, dataset, _, candidate = _resolved_candidate(tmp_path)
    workflow = authoring.workflow
    identifier = candidate.candidate_id
    for qualifier in ("文档里", "表格里"):
        candidate = workflow.review(
            dataset,
            candidate_id=identifier,
            decision="edit",
            reviewer="editor",
            edited_question=f"{qualifier}的延迟数值是多少？",
            edited_resolution=candidate.answer_evidence.model_copy(
                update={"accepted_values": [f"{qualifier}的 42 毫秒"]}
            ),
        )
    assert len(workflow.list_reviews(dataset)) == 2
    assert candidate.answer_evidence is not None
    with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
        workflow.review(
            dataset,
            candidate_id=identifier,
            decision="accept",
            reviewer="editor",
            quality_decision=verified_quality_decision(authoring, dataset, identifier),
        )
    assert not workflow.list_approved(dataset)


def test_resolving_an_edited_draft_keeps_its_editor_on_the_proposed_case(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, seed = _resolved_candidate(tmp_path)
    workflow = authoring.workflow
    draft = workflow.create_question(
        dataset, editor="authoring-author", target_id=target.target_id, question="需要补充核对的草稿"
    )
    workflow.review(
        dataset,
        candidate_id=draft.candidate_id,
        decision="edit",
        reviewer="editor",
        edited_question="表中指标延迟以毫秒计的值是多少？",
    )
    workflow.resolve_answer_evidence(
        dataset, editor="authoring-author", candidate_id=draft.candidate_id, resolution=seed.answer_evidence
    )
    with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
        workflow.review(
            dataset,
            candidate_id=draft.candidate_id,
            decision="accept",
            reviewer="editor",
            quality_decision=verified_quality_decision(
                authoring, dataset, draft.candidate_id
            ),
        )


def test_resubmitting_the_same_answer_cannot_erase_the_gold_editor(
    tmp_path: Path,
) -> None:
    authoring, dataset, _, candidate = _resolved_candidate(tmp_path)
    workflow = authoring.workflow
    identifier = candidate.candidate_id
    resolution = candidate.answer_evidence.model_copy(
        update={"accepted_values": ["42 milliseconds"]}
    )
    workflow.review(
        dataset,
        candidate_id=identifier,
        decision="edit",
        reviewer="editor",
        edited_resolution=resolution,
    )
    workflow.resolve_answer_evidence(
        dataset, editor="authoring-author", candidate_id=identifier, resolution=resolution
    )
    with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
        workflow.review(
            dataset,
            candidate_id=identifier,
            decision="accept",
            reviewer="editor",
            quality_decision=verified_quality_decision(authoring, dataset, identifier),
        )
