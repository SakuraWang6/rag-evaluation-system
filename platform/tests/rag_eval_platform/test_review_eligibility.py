"""Invalid output cannot acquire a score through a review overlay."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from rag_eval.contracts.observation import ObservationCompleteness, ObservationStatus
from rag_eval.managed.reports import RunPin, _arm_stats, _decision
from rag_eval.reviews import AnswerSupportVerdict, CaseReviewSource, CaseReviewVerdict
from rag_eval.runs import EvaluationEngine, TraceValidator
from rag_eval.runs.models import ArtifactCaseErrorV2
from tests.rag_eval_platform import test_artifact_presentation_v2 as fx
from tests.rag_eval_platform.test_answer_scope import _artifact
from tests.rag_eval_platform.test_case_reviews import _semantic_case

RUN = "a" * 32
DIGEST = "sha256:" + "a" * 64
BASE = f"/api/v1/runs/{RUN}"
CASE = BASE + "/cases/case-1"


def _managed(service, case):
    run = RunPin(
        run_id=RUN,
        experiment_id="fixture",
        member_id=UUID(int=1),
        domain="qasper",
        arm_code="A",
        plan_digest=DIGEST,
        artifact_digest=DIGEST,
    )
    dispatch = SimpleNamespace(authorization=DIGEST, expected={})
    return _decision(service, run, case, dispatch, None)


def _publish(tmp_path, monkeypatch, case):
    service = fx.PlatformService(fx.PlatformPaths(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(fx, "_evaluated_case", lambda **_: (case.benchmark_case, case))
        fx._write_v2_run(service, RUN)
    client = fx.TestClient(fx.create_app(service, start_supervisor=False))
    return service, client


def _evaluated(case):
    """Match the profile and seed of the persisted test plan."""
    return EvaluationEngine(fx._profile(1)).evaluate(
        case.benchmark_case,
        TraceValidator().validate(case.adapter_result, expected_case_id=case.case_id),
        started_at=case.started_at,
        completed_at=case.completed_at,
        repetition=1,
        seed=7,
        status=case.status,
        error=case.error,
    )


_EMPTY = {
    "empty": "",
    "blank": " \t\n",
    "missing": None,
    "zero-width": " \u200b ",
    "bom": "\ufeff",
    "format": "\u200e\u2060\u200c\u200d",
    "nul": "\0",
    "selector": "\ufe0f",
    "fillers": "\u115f\u1160\u2800\u3164\uffa0",
}


@pytest.mark.parametrize("text", ["中\u200d文", "👨‍👩‍👧", "a\u0301", "25%", "−"])
def test_visible_answers_are_not_erased_by_the_blank_check(text):
    from rag_eval.evaluation.unified.answer_observation import has_complete_answer

    case = _artifact(fx._evaluated_case()[0], text)
    assert has_complete_answer(case.adapter_result.trace.answer)
    assert case.adapter_result.trace.answer.content == text


def _unavailable(kind):
    benchmark, original = fx._evaluated_case()
    if kind in ("timeout", "unobserved"):
        timeout = kind == "timeout"
        return EvaluationEngine(fx._profile(1)).evaluate(
            benchmark,
            TraceValidator._unavailable(ObservationStatus.UNOBSERVED, kind),
            started_at=original.started_at,
            completed_at=original.completed_at,
            repetition=1,
            seed=7,
            status="timeout" if timeout else "completed",
            error=ArtifactCaseErrorV2(code=kind, message=kind) if timeout else None,
        )
    if kind in ("cancelled", "system_error"):
        return _evaluated(_artifact(benchmark, "25%", status=kind))
    if kind in _EMPTY:
        return _evaluated(_artifact(benchmark, _EMPTY[kind]))
    return _evaluated(
        _artifact(benchmark, "25%", completeness=ObservationCompleteness(kind))
    )


@pytest.mark.parametrize(
    "kind",
    [
        "timeout",
        "unobserved",
        *_EMPTY,
        "truncated",
        "partial",
        "unknown",
        "cancelled",
        "system_error",
    ],
)
def test_ineligible_responses_never_acquire_an_effective_review(
    tmp_path, monkeypatch, kind
):
    case = _unavailable(kind)
    service, client = _publish(tmp_path, monkeypatch, case)
    initial = client.get(BASE + "/reviews/summary").raise_for_status().json()
    for path, payload in (
        ("/review", {"verdict": "correct"}),
        ("/answer-support-review", {"verdict": "supported"}),
        ("/semantic-review", {}),
        ("/semantic-answer-support-review", {}),
    ):
        assert client.post(CASE + path, json=payload).status_code == 422
    assert not service.semantic_reviewer.eligible(RUN, case)
    assert not service.semantic_support_reviewer.eligible(RUN, case)
    assert initial == client.get(BASE + "/reviews/summary").json()
    assert case.answer_judgment.status == "unavailable"
    assert case.answer_judgment.reason
    # An existing, digest-bound history is auditable but cannot restore a score.
    for source in (CaseReviewSource.LLM, CaseReviewSource.HUMAN):
        for store, verdict in (
            (service.case_reviews, CaseReviewVerdict.CORRECT),
            (service.answer_support_reviews, AnswerSupportVerdict.SUPPORTED),
        ):
            store.append(
                run_id=RUN,
                case_id=case.case_id,
                repetition=1,
                artifact_case_digest=case.case_digest,
                source=source,
                reviewer="fixture",
                verdict=verdict,
            )
    overlay = client.get(CASE + "/reviews").raise_for_status().json()
    summary = client.get(BASE + "/reviews/summary").raise_for_status().json()
    assert summary == initial
    assert summary["correctness"]["counts"]["correct"] == 0
    assert summary["correctness"]["counts"]["unavailable"] == 1
    assert summary["answer_support"]["counts"]["not_reviewed"] == 1
    assert overlay["artifact_case_digest"] == case.case_digest
    for axis, key, effective, origin in (
        ("answer_correctness", "correctness", "unavailable", "rule"),
        ("answer_support", "answer_support", "not_reviewed", "none"),
    ):
        assert len(overlay[axis]["review"]["history"]) == 2
        for entry in (overlay[axis], summary[key]["cases"][0]):
            assert entry["reviewable"] is False
            assert entry["semantic_reviewable"] is False
            assert entry["effective_verdict"] == effective
            assert entry["effective_source"] == origin
            assert entry["review_revision"] is None
            if axis == "answer_correctness":
                assert entry["rule_judgment"] == case.answer_judgment.model_dump(
                    mode="json"
                )
    frozen = _managed(service, case)
    assert frozen.verdict == "unavailable" and frozen.support_verdict is None
    assert frozen.correctness_revision == frozen.support_revision == 0
    stats = _arm_stats("A", {(UUID(int=1), case.case_id, 1): frozen})
    assert stats["answerable"] == 1 and stats["judged"] == 0


@pytest.mark.parametrize("text", ["25%", "42 ms or 20 ms"])
def test_model_review_requires_eligible_gold_or_observed_context(tmp_path, monkeypatch, text):
    benchmark, _ = fx._evaluated_case()
    case = _evaluated(_artifact(benchmark, text))
    service, client = _publish(tmp_path, monkeypatch, case)
    if text == "42 ms or 20 ms":
        assert case.answer_judgment.status == "needs_review"
    overlay = client.get(CASE + "/reviews").raise_for_status().json()
    summary = client.get(BASE + "/reviews/summary").raise_for_status().json()
    for axis, key, route in (
        ("answer_correctness", "correctness", "/semantic-review"),
        ("answer_support", "answer_support", "/semantic-answer-support-review"),
    ):
        for entry in (overlay[axis], summary[key]["cases"][0]):
            assert entry["reviewable"] is (axis == "answer_correctness")
            assert entry["semantic_reviewable"] is False
        assert client.post(CASE + route, json={}).status_code == 422
    assert not service.semantic_reviewer.eligible(RUN, case)
    assert not service.semantic_support_reviewer.eligible(RUN, case)
    assert client.post(CASE + "/review", json={"verdict": "incorrect"}).status_code == 200


def test_complete_pending_answer_is_reviewable_and_prior_freeze_is_immutable(
    tmp_path, monkeypatch
):
    case = _evaluated(_semantic_case("case-1"))
    service, client = _publish(tmp_path, monkeypatch, case)
    before = _managed(service, case)
    assert before.verdict == "needs_review"
    initial = client.get(CASE + "/reviews").raise_for_status().json()
    assert initial["answer_correctness"]["semantic_reviewable"] is True
    assert client.post(CASE + "/review", json={"verdict": "correct"}).status_code == 200
    overlay = (
        client.get(CASE + "/reviews").raise_for_status().json()["answer_correctness"]
    )
    summary = (
        client.get(BASE + "/reviews/summary").raise_for_status().json()["correctness"]
    )
    for entry in (overlay, summary["cases"][0]):
        assert entry["reviewable"] is True
        assert entry["semantic_reviewable"] is False
        assert entry["effective_verdict"] == "correct"
        assert entry["effective_source"] == "human"
        assert entry["review_revision"] == 1
    assert summary["counts"]["correct"] == 1
    after = _managed(service, case)
    assert (after.verdict, after.correctness_revision) == ("correct", 1)
    assert after.correctness_digest != before.correctness_digest
    assert before.verdict == "needs_review" and before.correctness_revision == 0
