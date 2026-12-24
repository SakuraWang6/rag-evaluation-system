"""Read-only API projection for post-run answer-review ledgers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.reviews import (
    AnswerSupportVerdict,
    CaseReviewSource,
    CaseReviewVerdict,
    SemanticReviewRunState,
    SemanticReviewRunStatus,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_artifact_presentation_v2 import _write_v2_run


def _service_with_run(tmp_path: Path) -> PlatformService:
    service = PlatformService(PlatformPaths(tmp_path / "platform"))
    _write_v2_run(service)
    return service


def test_review_overlay_returns_both_ledgers_and_batch_statuses(tmp_path: Path) -> None:
    service = _service_with_run(tmp_path)
    assert service.case_reviews is not None
    assert service.answer_support_reviews is not None
    case = service.run_history.artifact_case_model("run-1", "case-1", repetition=1)

    service.case_reviews.append(
        run_id="run-1",
        case_id="case-1",
        repetition=1,
        artifact_case_digest=case.case_digest,
        verdict=CaseReviewVerdict.CORRECT,
        source=CaseReviewSource.LLM,
        reviewer="ollama:qwen",
        note="Equivalent wording.",
        model="qwen",
        prompt_digest="a" * 64,
    )
    service.answer_support_reviews.append(
        run_id="run-1",
        case_id="case-1",
        repetition=1,
        artifact_case_digest=case.case_digest,
        verdict=AnswerSupportVerdict.SUPPORTED,
        source=CaseReviewSource.HUMAN,
        reviewer="reviewer-1",
        note="All claims are present in final context.",
    )
    service.case_reviews.save_review_run_status(
        SemanticReviewRunStatus(
            run_id="run-1",
            state=SemanticReviewRunState.COMPLETED,
            candidate_count=1,
            processed_count=1,
            adjudicated_count=1,
            started_at=datetime(2026, 9, 12, tzinfo=UTC),
            completed_at=datetime(2026, 9, 12, tzinfo=UTC),
        )
    )
    service.answer_support_reviews.save_review_run_status(
        SemanticReviewRunStatus(
            run_id="run-1",
            state=SemanticReviewRunState.COMPLETED_WITH_ERRORS,
            candidate_count=1,
            processed_count=1,
            needs_human_count=1,
            error_count=1,
            detail="support model did not complete",
            started_at=datetime(2026, 9, 12, tzinfo=UTC),
            completed_at=datetime(2026, 9, 12, tzinfo=UTC),
        )
    )

    response = TestClient(create_app(service, start_supervisor=False)).get(
        "/api/v1/runs/run-1/cases/case-1/reviews",
        params={"repetition": 1},
    )

    assert response.status_code == 200
    overlay = response.json()
    assert overlay["schema_version"] == "case-review-overlay/3"
    assert overlay["artifact_case_digest"] == case.case_digest
    assert overlay["answer_correctness"]["rule_judgment"] == (
        case.answer_judgment.model_dump(mode="json")
    )
    assert overlay["answer_correctness"]["review"]["latest"]["verdict"] == "correct"
    assert overlay["answer_correctness"]["review"]["latest"]["source"] == "llm"
    assert overlay["answer_correctness"]["batch_status"]["state"] == "completed"
    assert overlay["answer_support"]["review"]["latest"]["verdict"] == "supported"
    assert overlay["answer_support"]["review"]["latest"]["source"] == "human"
    assert (
        overlay["answer_support"]["batch_status"]["state"]
        == "completed_with_errors"
    )


def test_empty_review_overlay_is_read_only_and_reports_not_started(tmp_path: Path) -> None:
    service = _service_with_run(tmp_path)
    assert service.case_reviews is not None
    assert service.answer_support_reviews is not None
    case_review_root = service.case_reviews.root
    support_review_root = service.answer_support_reviews.root
    client = TestClient(create_app(service, start_supervisor=False))

    response = client.get("/api/v1/runs/run-1/cases/case-1/reviews")

    assert response.status_code == 200
    overlay = response.json()
    assert overlay["answer_correctness"]["review"]["latest"] is None
    assert overlay["answer_correctness"]["review"]["history"] == []
    assert overlay["answer_correctness"]["batch_status"]["state"] == "not_started"
    assert overlay["answer_support"]["review"]["latest"] is None
    assert overlay["answer_support"]["review"]["history"] == []
    assert overlay["answer_support"]["batch_status"]["state"] == "not_started"
    assert list(case_review_root.rglob("*.json")) == []
    assert list(support_review_root.rglob("*.json")) == []


def test_review_overlay_requires_an_existing_case_and_repetition(tmp_path: Path) -> None:
    service = _service_with_run(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))

    missing_case = client.get("/api/v1/runs/run-1/cases/missing/reviews")
    missing_repetition = client.get(
        "/api/v1/runs/run-1/cases/case-1/reviews", params={"repetition": 2}
    )

    assert missing_case.status_code == 404
    assert missing_repetition.status_code == 404
