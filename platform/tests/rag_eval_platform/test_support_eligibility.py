"""Support is a property of this recorded context, independent of correctness."""

import pytest

from rag_eval.authoring.providers import LocalOllamaProvider
from rag_eval.contracts.observation import ObservationCompleteness
from rag_eval.reviews import AnswerSupportVerdict, CaseReviewSource
from tests.rag_eval_platform import test_review_eligibility as fx
from tests.rag_eval_platform.test_run_artifact_v2 import _trace_for_case


def _context_case(kind):
    benchmark, case = fx.fx._evaluated_case()
    if kind == "unobserved":
        return fx._evaluated(fx._artifact(benchmark, "42 ms"))
    trace = case.adapter_result.trace
    context = trace.final_context
    if kind == "empty":
        context = context.model_copy(update={"items": ()})
    elif kind == "hash_only":
        context = context.model_copy(
            update={"items": (context.items[0].model_copy(update={"content": None}),)}
        )
    elif kind != "complete":
        changes = {"completeness": ObservationCompleteness(kind)}
        if kind == "truncated":
            changes.update(configured_cutoff=1, proven_prefix_depth=1)
        context = context.model_copy(update=changes)
    trace = _trace_for_case(
        trace.model_copy(update={"final_context": context}), case.case_id
    )
    response = case.adapter_result.model_copy(update={"trace": trace})
    return fx._evaluated(case.model_copy(update={"adapter_result": response}))


def _summary(client):
    result = client.get(fx.BASE + "/reviews/summary").raise_for_status().json()
    assert result["schema_version"] == "run-review-summary/3"
    return result["answer_support"]


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("unobserved", "context_unobserved"),
        ("empty", "context_empty"),
        ("hash_only", "context_content_missing"),
        ("partial", "context_incomplete"),
        ("truncated", "context_incomplete"),
        ("unknown", "context_incomplete"),
    ],
)
def test_no_effective_support_without_auditable_final_context(
    tmp_path, monkeypatch, kind, reason
):
    case = _context_case(kind)
    service, client = fx._publish(tmp_path, monkeypatch, case)
    monkeypatch.setattr(
        LocalOllamaProvider, "propose", lambda *_a, **_kw: pytest.fail("no call")
    )
    assert (
        client.post(fx.CASE + "/review", json={"verdict": "correct"}).status_code == 200
    )
    for verdict in ("supported", "unsupported", "needs_review"):
        denied = client.post(
            fx.CASE + "/answer-support-review", json={"verdict": verdict}
        )
        assert denied.status_code == 422 and reason in denied.text
    llm = client.post(fx.CASE + "/semantic-answer-support-review", json={})
    assert llm.status_code == 422 and reason in llm.text
    assert not service.semantic_support_reviewer.eligible(fx.RUN, case)
    skipped = client.post(fx.BASE + "/semantic-reviews/answer-support")
    assert skipped.status_code == 200 and skipped.json()["state"] == "skipped"

    before = fx._managed(service, case)
    service.answer_support_reviews.append(
        run_id=fx.RUN,
        case_id=case.case_id,
        repetition=1,
        artifact_case_digest=case.case_digest,
        reviewer="historical",
        source=CaseReviewSource.HUMAN,
        verdict=AnswerSupportVerdict.SUPPORTED,
    )
    overlay = client.get(fx.CASE + "/reviews").raise_for_status().json()
    assert overlay["answer_correctness"]["effective_verdict"] == "correct"
    support = overlay["answer_support"]
    assert support["review"]["latest"]["verdict"] == "supported"
    summary = _summary(client)
    for row in (support, summary["cases"][0]):
        assert not row["reviewable"] and not row["semantic_reviewable"]
        assert row["unavailable_reason"] == reason
        assert row["effective_source"] == "none"
        assert row["effective_verdict"] == "not_reviewed"
        assert row["review_revision"] is None
    assert summary["counts"]["supported"] == 0
    assert summary["coverage"] == {
        "eligible": 0,
        "judged": 0,
        "supported_rate": None,
        "unavailable_reasons": {reason: 1},
    }
    decision = fx._managed(service, case)
    assert decision.verdict == "correct" and decision.correctness_revision == 1
    assert decision.support_revision == 0 and decision.support_verdict is None
    assert decision.support_digest != before.support_digest
    assert decision.support_unavailable_reason == reason
    if kind == "unobserved":
        assert decision.evidence_result == "no_trace"


@pytest.mark.parametrize(
    "verdict,rate", [("supported", 1.0), ("unsupported", 0.0), ("needs_review", None)]
)
def test_complete_recorded_body_enables_both_support_paths(
    tmp_path, monkeypatch, verdict, rate
):
    case = _context_case("complete")
    service, client = fx._publish(tmp_path, monkeypatch, case)
    initial = (
        client.get(fx.CASE + "/reviews").raise_for_status().json()["answer_support"]
    )
    assert initial["reviewable"] and initial["semantic_reviewable"]
    assert initial["unavailable_reason"] is None
    assert service.semantic_support_reviewer.eligible(fx.RUN, case)
    assert _summary(client)["coverage"]["judged"] == 0

    def propose(self, *, source, **_):
        assert source[0]["final_context"][0]["content"] == "content:gold"
        assert "gold_answer" not in source[0]
        return {"verdict": "uncertain", "reason": "synthetic fixture"}

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    client.post(fx.CASE + "/semantic-answer-support-review", json={}).raise_for_status()
    client.post(
        fx.CASE + "/answer-support-review", json={"verdict": verdict}
    ).raise_for_status()
    summary = _summary(client)
    assert summary["counts"][verdict] == 1
    assert summary["coverage"] == {
        "eligible": 1,
        "judged": int(rate is not None),
        "supported_rate": rate,
        "unavailable_reasons": {},
    }
    decision = fx._managed(service, case)
    assert decision.support_verdict == verdict and decision.support_revision == 2
    assert decision.support_unavailable_reason is None
    assert decision.support_source == "human" and decision.evidence_result != "no_trace"
