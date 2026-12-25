"""Paired stage diagnostics use checked, native observations and persisted scoring proof."""

from types import SimpleNamespace

import pytest

from rag_eval.contracts.observation import ObservationCompleteness, ReverseMappingStatus
from rag_eval.evaluation.unified import evaluate_unified_trace
from rag_eval.managed import attribution
from tests.rag_eval_platform.test_unified_evaluation_v2 import (
    _chunk,
    _edge,
    _gold,
    _item,
    _profile,
    _text_extent,
    _trace,
)


def _arm(code, candidate="gxy", ranked="gxy", context="g", *, seed=17, truncated=False):
    chunks = {key: _chunk(key) for key in "gxyz"}
    extent = _text_extent("gold-a")
    edge = _edge(chunks["g"], "gold-a", extent, extent)

    def items(keys):
        return tuple(
            _item(chunks[k], rank, (edge,) if k == "g" else ())
            for rank, k in enumerate(keys, start=1)
        )

    trace = _trace(
        chunks=tuple(chunks.values()),
        edges=(edge,),
        mapping_statuses={"gold-a": ReverseMappingStatus.COMPLETE},
        candidate=items(candidate),
        ranked=items(ranked),
        ranked_completeness=ObservationCompleteness.TRUNCATED
        if truncated
        else ObservationCompleteness.COMPLETE,
        context=items(context),
    )
    score = evaluate_unified_trace(_gold(("gold-a",)), trace, profile=_profile(3))
    case = SimpleNamespace(
        repetition=1,
        seed=seed,
        adapter_result=SimpleNamespace(trace=trace),
        evaluation=score,
    )
    receipt = SimpleNamespace(
        index_artifact_digest="sha256:" + "3" * 64,
        details={
            "preparation_mode": "snapshot_mount" if code == "B" else "fresh_build",
            "source_run_id": "A",
            "source_round": 1,
        },
    )
    return SimpleNamespace(run_id=code, observations=attribution.observe(case, receipt))


def _compare(a, b):
    return attribution.diagnose(a, b, shared=True, controlled=True)


def test_same_observed_upstream_can_localize_context_loss_only_with_proof():
    a, b = _arm("A", context=""), _arm("B")
    result = _compare(a, b)
    assert result["status"] == "LESS_CONTEXT_LOSS"
    assert result["shared_index_verified"]
    assert [stage["status"] for stage in result["stages"]] == [
        "MATCH",
        "MATCH",
        "DIFFERENT",
    ]
    assert attribution.summarize([result])["scope"] == "CONTEXT_STAGE"
    assert _compare(_arm("A"), b)["status"] == "NO_CONTEXT_CHANGE"
    assert (
        attribution.diagnose(a, b, shared=False, controlled=True)["status"]
        == "CONFIGURATION_ONLY"
    )
    assert (
        attribution.diagnose(a, b, shared=True, controlled=False)["status"]
        == "UNVERIFIED_CONTROL"
    )
    b.observations = b.observations.model_copy(update={"context_loss": None})
    assert _compare(a, b)["status"] == "UNAVAILABLE"
    b.observations = b.observations.model_copy(update={"mount_of": "different"})
    assert _compare(a, b)["status"] == "UNVERIFIED_CONTROL"


def test_noncritical_rank_change_candidate_change_and_missing_rank_restrict_attribution():
    a = _arm("A")
    reordered = _compare(a, _arm("B", ranked="gyx"))
    different = _compare(a, _arm("B", candidate="gxyz"))
    partial = _compare(a, _arm("B", truncated=True))
    b = _arm("B")
    b.observations = b.observations.model_copy(update={"ranked": None})
    missing = _compare(a, b)
    assert reordered["stages"][0]["status"] == "MATCH"
    assert reordered["stages"][1]["first_difference"] == 2
    assert different["stages"][0]["first_difference"] == 4
    assert different["stages"][1]["status"] == "MATCH"
    assert missing["status"] == partial["status"] == "UNAVAILABLE"
    summary = attribution.summarize([reordered, different, partial, missing])
    assert (
        summary["scope"] == "CONFIGURATION_ONLY"
        and summary["upstream_differences"] == 2
    )
    assert summary["stages"][1] == {
        "stage": "ranked",
        "comparable": 2,
        "matched": 1,
        "different": 1,
        "unavailable": 2,
    }
    assert "content:" not in str(reordered) and "sequence" not in str(summary)


def test_identity_is_content_sensitive_and_seed_mismatch_is_not_a_retrieval_difference():
    a, b = _arm("A"), _arm("B", seed=19)
    with pytest.raises(ValueError, match="same query"):
        _compare(a, b)

    def observation(key, content):
        return SimpleNamespace(
            observation_status="observed",
            completeness="complete",
            items=[SimpleNamespace(native_chunk_id=key, content_sha256=content)],
        )

    left = attribution._stage(observation("x", "hash-a"))
    for item in (observation("x", "hash-b"), observation("y", "hash-a")):
        assert attribution.compare(left, attribution._stage(item)).status == "DIFFERENT"
