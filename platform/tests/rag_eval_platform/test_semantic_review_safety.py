"""Safety boundaries for optional post-run semantic review."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.providers import LocalOllamaProvider
from rag_eval.llm import LLMConfigurationService
from rag_eval.reviews import (
    AnswerSupportVerdict,
    CaseReviewSource,
    CaseReviewStore,
    CaseReviewVerdict,
    SemanticAnswerReviewer,
    SemanticAnswerSupportReviewer,
    SemanticReviewCoordinator,
    SemanticReviewRunState,
    SemanticReviewRunStatus,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_answer_support_reviews import _case as support_case
from tests.rag_eval_platform.test_artifact_presentation_v2 import _write_v2_run
from tests.rag_eval_platform.test_case_reviews import _semantic_case


def _service(tmp_path: Path, **kwargs: object) -> PlatformService:
    return PlatformService(
        PlatformPaths(tmp_path / "platform"),
        product_enabled=True,
        **kwargs,
    )


def test_automatic_semantic_batches_are_disabled_by_default_and_time_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RAG_EVAL_AUTOMATIC_SEMANTIC_REVIEWS", raising=False)
    monkeypatch.delenv("RAG_EVAL_SEMANTIC_REVIEW_TIMEOUT_SECONDS", raising=False)

    service = _service(tmp_path)

    assert service.automatic_semantic_reviews_enabled is False
    assert service.supervisor.on_run_completed is None
    assert service.semantic_reviewer is not None
    assert service.semantic_support_reviewer is not None
    assert service.semantic_reviewer.timeout_seconds == 120.0
    assert service.semantic_support_reviewer.timeout_seconds == 120.0

    opted_in = _service(
        tmp_path / "opted-in",
        automatic_semantic_reviews=True,
        semantic_review_timeout_seconds=7.5,
    )
    assert opted_in.supervisor.on_run_completed is not None
    assert opted_in.semantic_reviewer is not None
    assert opted_in.semantic_support_reviewer is not None
    assert opted_in.answer_support_reviews is not None
    assert opted_in.semantic_reviewer.timeout_seconds == 7.5
    assert opted_in.semantic_support_reviewer.timeout_seconds == 7.5

    with pytest.raises(ValueError, match="between 0 and 3600"):
        SemanticAnswerReviewer(
            CaseReviewStore(tmp_path / "invalid-correctness-timeout"),
            None,
            timeout_seconds=3600.1,
        )
    with pytest.raises(ValueError, match="between 0 and 3600"):
        SemanticAnswerSupportReviewer(
            opted_in.answer_support_reviews,
            None,
            timeout_seconds=0,
        )
    with pytest.raises(ValueError, match="between 0 and 3600"):
        _service(
            tmp_path / "non-finite-timeout",
            semantic_review_timeout_seconds=float("nan"),
        )


def test_both_semantic_reviewers_pass_the_configured_finite_timeout_to_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: list[tuple[str, float | None]] = []

    def propose(self, *, task, source, prompt, seed):
        del source, prompt, seed
        observed.append((task, self.timeout_seconds))
        if task == "semantic_answer_adjudication":
            return {"verdict": "equivalent", "reason": "fixture equivalent"}
        return {"verdict": "supported", "reason": "fixture supported"}

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    llm = LLMConfigurationService(tmp_path / "llm")
    correctness = SemanticAnswerReviewer(
        CaseReviewStore(tmp_path / "correctness"),
        llm,
        timeout_seconds=3.25,
    )
    service = _service(
        tmp_path / "support-service",
        semantic_review_timeout_seconds=4.5,
    )
    assert service.semantic_support_reviewer is not None

    correctness.review("run-correctness", _semantic_case("case-correctness"))
    service.semantic_support_reviewer.review("run-support", support_case())

    assert observed == [
        ("semantic_answer_adjudication", 3.25),
        ("semantic_answer_support_adjudication", 4.5),
    ]


def test_running_batch_cancellation_stops_before_next_case_and_retains_decision(
    tmp_path: Path,
) -> None:
    store = CaseReviewStore(tmp_path / "case-reviews")
    calls: list[str] = []
    coordinator: SemanticReviewCoordinator

    class FakeReviewer:
        def __init__(self) -> None:
            self.store = store

        def eligible(self, run_id, case):
            del run_id, case
            return True

        def review(self, run_id, case, *, batch_id):
            assert batch_id == 1
            calls.append(case.case_id)
            record = store.append(
                run_id=run_id,
                case_id=case.case_id,
                repetition=case.repetition,
                artifact_case_digest=case.case_digest,
                verdict=CaseReviewVerdict.CORRECT,
                source=CaseReviewSource.LLM,
                reviewer="fixture-reviewer",
                model="fixture-model",
                prompt_digest="a" * 64,
            )
            coordinator.cancel(run_id)
            return record

    reviewer = FakeReviewer()
    coordinator = SemanticReviewCoordinator(reviewer, lambda _run_id: [])  # type: ignore[arg-type]
    first = _semantic_case("case-one")
    second = _semantic_case("case-two")

    status = coordinator.review_cases("run-cancel", [first, second])

    assert status.state == SemanticReviewRunState.CANCELLED
    assert status.cancel_requested is True
    assert status.processed_count == 1
    assert status.adjudicated_count == 1
    assert calls == ["case-one"]
    retained = store.get(
        "run-cancel",
        first.case_id,
        first.repetition,
        artifact_case_digest=first.case_digest,
    )
    assert retained.latest is not None
    assert retained.latest.verdict == CaseReviewVerdict.CORRECT


def test_queued_batch_cancels_immediately_and_explicit_start_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CaseReviewStore(tmp_path / "case-reviews")
    reviewer = SemanticAnswerReviewer(
        store,
        LLMConfigurationService(tmp_path / "llm"),
    )
    case = _semantic_case("case-retry")
    coordinator = SemanticReviewCoordinator(reviewer, lambda _run_id: [case])
    store.save_review_run_status(
        SemanticReviewRunStatus(
            run_id="run-retry",
            state=SemanticReviewRunState.QUEUED,
            candidate_count=1,
        )
    )

    cancelled = coordinator.cancel("run-retry")

    assert cancelled.state == SemanticReviewRunState.CANCELLED
    assert cancelled.cancel_requested is True

    monkeypatch.setattr(
        LocalOllamaProvider,
        "propose",
        lambda *_args, **_kwargs: {
            "verdict": "equivalent",
            "reason": "fixture equivalent",
        },
    )
    assert not coordinator.schedule("run-retry").accepted
    queued, accepted = coordinator.schedule("run-retry", retry_of=cancelled.batch_id)
    assert queued.batch_id != cancelled.batch_id
    assert accepted
    thread = coordinator._threads["run-retry"]
    thread.join(timeout=2)

    assert queued.state == SemanticReviewRunState.QUEUED
    assert store.review_run_status("run-retry").state == SemanticReviewRunState.COMPLETED


def test_safe_startup_cancels_nonterminal_batches_without_scheduling_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, automatic_semantic_reviews=False)
    assert service.case_reviews is not None
    assert service.semantic_review_coordinator is not None
    service.case_reviews.save_review_run_status(
        SemanticReviewRunStatus(
            run_id="run-interrupted",
            state=SemanticReviewRunState.RUNNING,
            candidate_count=2,
            processed_count=1,
            started_at=datetime(2026, 9, 12, tzinfo=UTC),
        )
    )
    completed = SemanticReviewRunStatus(
        run_id="run-completed",
        state=SemanticReviewRunState.COMPLETED,
        candidate_count=1,
        processed_count=1,
        adjudicated_count=1,
        started_at=datetime(2026, 9, 12, tzinfo=UTC),
        completed_at=datetime(2026, 9, 12, tzinfo=UTC),
    )
    completed = service.case_reviews.save_review_run_status(completed)

    def unexpected_schedule(_run_id: str) -> None:
        raise AssertionError("safe startup must not schedule semantic model work")

    monkeypatch.setattr(
        service.semantic_review_coordinator,
        "schedule",
        unexpected_schedule,
    )
    with TestClient(create_app(service, start_supervisor=True)) as client:
        assert client.get("/api/v1/health").status_code == 200

    interrupted = service.case_reviews.review_run_status("run-interrupted")
    assert interrupted.state == SemanticReviewRunState.CANCELLED
    assert interrupted.processed_count == 1
    assert service.case_reviews.review_run_status("run-completed") == completed


def test_opted_in_startup_resume_does_not_touch_terminal_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, automatic_semantic_reviews=True)
    assert service.case_reviews is not None
    assert service.answer_support_reviews is not None
    assert service.semantic_review_coordinator is not None
    assert service.semantic_support_review_coordinator is not None
    terminal = (
        SemanticReviewRunState.COMPLETED,
        SemanticReviewRunState.COMPLETED_WITH_ERRORS,
        SemanticReviewRunState.SKIPPED,
        SemanticReviewRunState.CANCELLED,
        SemanticReviewRunState.NOT_CONFIGURED,
    )
    expected: dict[str, SemanticReviewRunStatus] = {}
    for index, state in enumerate(terminal):
        status = SemanticReviewRunStatus(
            run_id=f"terminal-{index}",
            state=state,
            completed_at=(
                datetime(2026, 9, 12, tzinfo=UTC)
                if state
                in {
                    SemanticReviewRunState.COMPLETED,
                    SemanticReviewRunState.COMPLETED_WITH_ERRORS,
                    SemanticReviewRunState.SKIPPED,
                    SemanticReviewRunState.CANCELLED,
                }
                else None
            ),
        )
        saved = service.case_reviews.save_review_run_status(status)
        assert service.answer_support_reviews.save_review_run_status(status) == saved
        expected[status.run_id] = saved

    def unexpected_schedule(_run_id: str) -> None:
        raise AssertionError("startup resume must ignore terminal review batches")

    monkeypatch.setattr(
        service.semantic_review_coordinator,
        "schedule",
        unexpected_schedule,
    )
    monkeypatch.setattr(
        service.semantic_support_review_coordinator,
        "schedule",
        unexpected_schedule,
    )
    with TestClient(create_app(service, start_supervisor=True)) as client:
        assert client.get("/api/v1/health").status_code == 200

    for run_id, status in expected.items():
        assert service.case_reviews.review_run_status(run_id) == status
        assert service.answer_support_reviews.review_run_status(run_id) == status


def test_cancel_api_is_cooperative_and_returns_durable_status_shape(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    _write_v2_run(service)
    assert service.case_reviews is not None
    service.case_reviews.save_review_run_status(
        SemanticReviewRunStatus(
            run_id="run-1",
            state=SemanticReviewRunState.RUNNING,
            candidate_count=3,
            processed_count=1,
            started_at=datetime(2026, 9, 12, tzinfo=UTC),
        )
    )

    client = TestClient(create_app(service, start_supervisor=False))
    route = "/api/v1/runs/run-1/semantic-reviews/answer-correctness/cancel"
    assert client.post(route).status_code == 422
    assert client.post(route, params={"batch_id": 0}).status_code == 422
    response = client.post(route, params={"batch_id": 1})

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {
        "schema_version",
        "run_id",
        "batch_id",
        "state",
        "candidate_count",
        "processed_count",
        "adjudicated_count",
        "needs_human_count",
        "error_count",
        "cancel_requested",
        "detail",
        "started_at",
        "completed_at",
    }
    # There is no live owner for this interrupted batch. Cancellation must
    # finish here instead of leaving a durable state nobody can complete.
    assert payload["batch_id"] == 1
    assert payload["state"] == "cancelled"
    assert payload["completed_at"] is not None
    assert payload["cancel_requested"] is True
    assert payload["candidate_count"] == 3
    assert payload["processed_count"] == 1


def test_semantic_batch_starts_only_from_explicit_api_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path, automatic_semantic_reviews=False)
    _write_v2_run(service)
    assert service.semantic_review_coordinator is not None
    calls: list[str] = []

    def schedule(
        run_id: str, *, retry_of: int | None
    ) -> tuple[SemanticReviewRunStatus, bool]:
        assert retry_of is None
        calls.append(run_id)
        return SemanticReviewRunStatus(
            run_id=run_id,
            state=SemanticReviewRunState.QUEUED,
            candidate_count=1,
        ), True

    monkeypatch.setattr(service.semantic_review_coordinator, "schedule", schedule)
    response = TestClient(create_app(service, start_supervisor=False)).post(
        "/api/v1/runs/run-1/semantic-reviews/answer-correctness"
    )

    assert service.supervisor.on_run_completed is None
    assert response.status_code == 202
    assert response.json()["state"] == "queued"
    assert calls == ["run-1"]


def test_semantic_batch_api_distinguishes_missing_run_from_batch_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    _write_v2_run(service)
    assert service.semantic_review_coordinator is not None
    client = TestClient(create_app(service, start_supervisor=False))

    missing = client.post(
        "/api/v1/runs/missing-run/semantic-reviews/answer-correctness"
    )
    assert missing.status_code == 404

    def conflict(_run_id: str, *, retry_of: int | None) -> None:
        assert retry_of is None
        raise ValueError("review ledger belongs to another artifact digest")

    monkeypatch.setattr(service.semantic_review_coordinator, "schedule", conflict)
    response = client.post(
        "/api/v1/runs/run-1/semantic-reviews/answer-correctness"
    )
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "review ledger belongs to another artifact digest"
    )


def test_run_review_summary_prioritizes_human_then_llm_then_rule_and_binds_digest(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    _write_v2_run(service)
    assert service.case_reviews is not None
    assert service.answer_support_reviews is not None
    case = service.run_history.artifact_case_model("run-1", "case-1", repetition=1)
    client = TestClient(create_app(service, start_supervisor=False))

    rule_only = client.get("/api/v1/runs/run-1/reviews/summary")
    assert rule_only.status_code == 200
    rule_case = rule_only.json()["correctness"]["cases"][0]
    assert rule_case["effective_source"] == "rule"
    assert rule_case["effective_verdict"] == case.answer_judgment.value
    assert rule_only.json()["answer_support"]["counts"]["not_reviewed"] == 1

    service.case_reviews.append(
        run_id="run-1",
        case_id=case.case_id,
        repetition=case.repetition,
        artifact_case_digest=case.case_digest,
        verdict=CaseReviewVerdict.INCORRECT,
        source=CaseReviewSource.LLM,
        reviewer="fixture-llm",
        model="fixture-model",
        prompt_digest="b" * 64,
    )
    service.case_reviews.append(
        run_id="run-1",
        case_id=case.case_id,
        repetition=case.repetition,
        artifact_case_digest=case.case_digest,
        verdict=CaseReviewVerdict.CORRECT,
        source=CaseReviewSource.HUMAN,
        reviewer="fixture-human",
    )
    service.answer_support_reviews.append(
        run_id="run-1",
        case_id=case.case_id,
        repetition=case.repetition,
        artifact_case_digest=case.case_digest,
        verdict=AnswerSupportVerdict.SUPPORTED,
        source=CaseReviewSource.LLM,
        reviewer="fixture-llm",
        model="fixture-model",
        prompt_digest="c" * 64,
    )
    service.answer_support_reviews.append(
        run_id="run-1",
        case_id=case.case_id,
        repetition=case.repetition,
        artifact_case_digest=case.case_digest,
        verdict=AnswerSupportVerdict.UNSUPPORTED,
        source=CaseReviewSource.HUMAN,
        reviewer="fixture-human",
    )

    reviewed = client.get("/api/v1/runs/run-1/reviews/summary")

    assert reviewed.status_code == 200
    payload = reviewed.json()
    assert payload["raw_artifact_metrics_immutable"] is True
    effective = payload["correctness"]["cases"][0]
    assert effective["effective_verdict"] == "correct"
    assert effective["effective_source"] == "human"
    assert effective["review_revision"] == 2
    assert payload["correctness"]["counts"]["correct"] == 1
    support = payload["answer_support"]["cases"][0]
    assert support["effective_verdict"] == "unsupported"
    assert support["effective_source"] == "human"
    assert payload["answer_support"]["counts"]["unsupported"] == 1

    mismatched = _service(tmp_path / "mismatched")
    _write_v2_run(mismatched)
    assert mismatched.case_reviews is not None
    mismatched_case = mismatched.run_history.artifact_case_model(
        "run-1", "case-1", repetition=1
    )
    mismatched.case_reviews.append(
        run_id="run-1",
        case_id=mismatched_case.case_id,
        repetition=mismatched_case.repetition,
        artifact_case_digest="sha256:" + "f" * 64,
        verdict=CaseReviewVerdict.CORRECT,
        source=CaseReviewSource.HUMAN,
        reviewer="fixture-human",
    )
    conflict = TestClient(create_app(mismatched, start_supervisor=False)).get(
        "/api/v1/runs/run-1/reviews/summary"
    )
    assert conflict.status_code == 409
