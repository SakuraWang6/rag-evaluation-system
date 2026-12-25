"""Shared public observation contracts for the separately installed native Workers."""

from datetime import UTC, datetime

import pytest
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.contracts.benchmark import (
    BenchmarkAnswerV2,
    BenchmarkCaseV2,
    BenchmarkEvidenceV2,
    BenchmarkGoldV2,
    BenchmarkMsesClauseV2,
    BenchmarkMsesPathV2,
    BenchmarkSourceIdentityV2,
)
from rag_eval.contracts.observation import ObservationCompleteness
from rag_eval.evaluation.unified import EvaluationProfile
from rag_eval.reviews import (
    AnswerSupportReviewStore,
    CaseReviewStore,
    run_review_summary_api_view,
)
from rag_eval.runs import (
    BenchmarkResolver,
    EvaluationEngine,
    TraceValidator,
    derive_leaderboard_eligibility,
)


@pytest.fixture(
    params=(
        pytest.param(("openai", {"finish_reason": "stop"}, "complete"), id="openai"),
        pytest.param(("ollama", {"done_reason": "stop"}, "complete"), id="ollama"),
        pytest.param(
            ("openai", {"finish_reason": "length"}, "truncated"), id="openai-length"
        ),
        pytest.param(
            ("ollama", {"done_reason": "length"}, "truncated"), id="ollama-length"
        ),
        pytest.param(
            ("openai", {"finish_reason": "untrusted-secret"}, "unknown"),
            id="unknown-stop",
        ),
        pytest.param(("openai", {"finish_reason": None}, "unknown"), id="openai-null"),
        pytest.param(("openai", {}, "unknown"), id="openai-missing"),
        pytest.param(("ollama", {}, "unknown"), id="ollama-missing"),
        pytest.param(("ollama", {"done": False}, "unknown"), id="ollama-in-progress"),
        pytest.param(
            ("ollama", {"done": False, "done_reason": "stop"}, "unknown"),
            id="ollama-conflict",
        ),
        pytest.param(
            ("ollama", {"done": "true", "done_reason": "stop"}, "unknown"),
            id="ollama-invalid-done",
        ),
        pytest.param(("ollama", {"done": True}, "unknown"), id="ollama-no-reason"),
        pytest.param(
            ("ollama", {"done": True, "done_reason": "stop"}, "complete"),
            id="ollama-finished",
        ),
        pytest.param(
            ("ollama", {"done": True, "done_reason": "length"}, "truncated"),
            id="ollama-limit",
        ),
    ),
)
def generation_stop(request):
    return request.param


def _generation_gold(
    document, query, reference, evidence: BenchmarkEvidenceV2
) -> BenchmarkGoldV2:
    return BenchmarkGoldV2(
        gold_id="gold",
        gold_revision_id="g-1",
        case_id=query.case_id,
        case_revision_id="c-1",
        source_identity=BenchmarkSourceIdentityV2(
            document_id=document.document_id,
            source_sha256=document.source_sha256,
            canonical_schema_version="1.3",
            canonical_digest="c" * 64,
            canonical_catalog_sha256=document.canonical_catalog_sha256,
            parser_identity="fixture-parser/1",
            canonicalizer_identity="fixture-canonicalizer/1",
            configuration_digest="d" * 64,
        ),
        answer=BenchmarkAnswerV2(kind="text", canonical=reference),
        evidence=(evidence,),
        mses_paths=(
            BenchmarkMsesPathV2(
                path_id="path",
                clauses=(
                    BenchmarkMsesClauseV2(
                        clause_id="c", alternatives=(evidence.evidence_id,)
                    ),
                ),
            ),
        ),
    )


@pytest.fixture
def check_generation_stop(generation_stop, evaluate_native_result, tmp_path):
    _, _, expected = generation_stop

    def check(result, document, query, *, adapter_id, reference, evidence):
        gold = _generation_gold(document, query, reference, evidence)
        case = evaluate_native_result(
            result,
            gold,
            adapter_id=adapter_id,
            depth=query.retrieval_candidate_k,
            question=query.question,
        )
        summary = run_review_summary_api_view(
            run_id="generation",
            cases=[case],
            case_reviews=CaseReviewStore(tmp_path / "correctness"),
            answer_support_reviews=AnswerSupportReviewStore(tmp_path / "support"),
        )
        complete = expected == ObservationCompleteness.COMPLETE
        expected_verdict = "correct" if complete else "unavailable"
        assert summary["correctness"]["counts"][expected_verdict] == 1
        assert summary["correctness"]["cases"][0]["reviewable"] == complete
        support = summary["answer_support"]["cases"][0]
        assert support["semantic_reviewable"] == support["reviewable"]
        if not complete:
            assert support["unavailable_reason"] == "answer_unavailable"
        assert case.answer_judgment.value == ("correct" if complete else None)
        assert case.answer_judgment.status == (
            "observed" if complete else "unavailable"
        )
        answer = result.trace.answer
        assert answer.completeness == expected
        assert "untrusted-secret" not in answer.model_dump_json()
        if expected == ObservationCompleteness.UNKNOWN:
            assert answer.reason
        else:
            reason = (
                "length" if expected == ObservationCompleteness.TRUNCATED else "stop"
            )
            assert answer.diagnostics["stop_reason"] == reason
        return case, support

    return check


@pytest.fixture(
    params=((1, 1), (3, 3), (5, 5), (3, 0), (3, 1)),
    ids=("top1", "top3", "top5", "empty", "exhausted"),
)
def retrieval_window(request):
    return request.param


@pytest.fixture
def evaluate_native_result():
    """Use the same engine and trace validation as persisted run artifacts."""

    def evaluate(result, gold, *, adapter_id, depth, question="What is the value?"):
        observed = assert_unified_observation_tck(
            result, adapter_id=adapter_id, system_id=adapter_id, case_id=gold.case_id
        )
        benchmark = BenchmarkCaseV2(
            case_id=gold.case_id,
            case_revision_id=gold.case_revision_id,
            target_id="target-1",
            question=question,
            language="en",
            source_object_ids=(gold.evidence[0].canonical_object_id,),
            gold=gold,
        )
        resolved = BenchmarkResolver(cases={gold.case_id: benchmark}).resolve(gold.case_id)
        validated = TraceValidator().validate(
            observed,
            expected_adapter_id=adapter_id,
            expected_system_id=adapter_id,
            expected_case_id=gold.case_id,
        )
        profile = EvaluationProfile(
            candidate_cutoff=depth,
            ranked_cutoffs=(1, 3, 5),
            ranked_mrr_cutoff=5,
            context_budget=4096,
        )
        now = datetime(2026, 1, 1, tzinfo=UTC)
        return EvaluationEngine(profile).evaluate(
            resolved, validated, started_at=now, completed_at=now, repetition=1, seed=7
        )

    return evaluate


@pytest.fixture
def check_retrieval_prefix(retrieval_window, evaluate_native_result):
    """The final required fragment ranks sixth in both native fixtures."""

    def check(result, gold, *, adapter_id):
        depth, count = retrieval_window
        exhausted = count < depth
        for stage in (result.trace.raw_retrieval, result.trace.ranked_retrieval):
            assert len(stage.items) == count
            assert stage.proves_prefix(depth)
            assert stage.proves_prefix(depth + 1) == exhausted
            assert stage.proven_prefix_depth == (None if exhausted else depth)
        assert result.trace.final_context.completeness == ObservationCompleteness.COMPLETE
        case = evaluate_native_result(result, gold, adapter_id=adapter_id, depth=depth)
        for cutoff in (1, 3, 5):
            recall = case.evaluation.metric(f"ranked_complete_evidence_recall@{cutoff}")
            assert recall.value == (0 if exhausted or cutoff <= depth else None)
        mrr = case.evaluation.metric("ranked_complete_evidence_mrr@5")
        eligible = exhausted or depth == 5
        assert mrr.value == (0 if eligible else None)
        assert derive_leaderboard_eligibility((case,)).eligible == eligible

    return check
