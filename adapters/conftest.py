"""Shared public retrieval contract for the separately installed native Workers."""

from datetime import UTC, datetime

import pytest
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.contracts.benchmark import BenchmarkCaseV2
from rag_eval.contracts.observation import ObservationCompleteness
from rag_eval.evaluation.unified import EvaluationProfile
from rag_eval.runs import (
    BenchmarkResolver,
    EvaluationEngine,
    TraceValidator,
    derive_leaderboard_eligibility,
)


@pytest.fixture(
    params=(
        ("openai", "stop"),
        ("ollama", "stop"),
        ("openai", "length"),
        ("ollama", "length"),
        ("openai", "untrusted-secret"),
    ),
    ids=("openai", "ollama", "openai-length", "ollama-length", "unknown-stop"),
)
def generation_stop(request):
    return request.param


@pytest.fixture
def check_generation_stop(generation_stop):
    _, reason = generation_stop

    def check(answer):
        if reason == "untrusted-secret":
            assert answer.completeness == ObservationCompleteness.UNKNOWN
            assert reason not in answer.model_dump_json()
        else:
            assert answer.completeness == (
                ObservationCompleteness.TRUNCATED
                if reason == "length"
                else ObservationCompleteness.COMPLETE
            )
            assert answer.diagnostics["stop_reason"] == reason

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

    def evaluate(result, gold, *, adapter_id, depth):
        observed = assert_unified_observation_tck(
            result, adapter_id=adapter_id, system_id=adapter_id, case_id=gold.case_id
        )
        benchmark = BenchmarkCaseV2(
            case_id=gold.case_id,
            case_revision_id=gold.case_revision_id,
            target_id="target-1",
            question="What is the value?",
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
