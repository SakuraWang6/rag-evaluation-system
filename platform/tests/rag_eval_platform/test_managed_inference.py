"""No public material. All document-level effects are prespecified synthetic inputs."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from rag_eval.managed.inference import InferencePlan, _holm, infer, plan_for


def parameters(domains=("qasper", "tatqa"), **overrides):
    return {
        "version": "document-bootstrap/1",
        "data_kind": "PUBLIC_HOLDOUT",
        "confidence_level": 0.95,
        "resamples": 2000,
        "seed": 17,
        "primary_test": "centered_bootstrap_greater",
        "correction_scope": "registered_domains",
        "missing_policy": "complete_pairs",
        "domains": {
            name: {
                "minimum_documents": 8,
                "minimum_gain": 0.03,
                "evidence_coverage": 0.8,
            }
            for name in domains
        },
        **overrides,
    }


def _domain(name, values, missing=0):
    return {
        "domain": name,
        "document_results": [{"delta": value} for value in values],
        "delta": None if missing else sum(values) / len(values),
        "missing": missing,
        "arms": [{"primary": True, "evidence_coverage": 1.0}] * 2
        + [{"primary": False, "evidence_coverage": None}],
    }


def _estimate(rows, **kwargs):
    return infer(
        rows,
        InferencePlan(**parameters()),
        classification=kwargs.get("classification", "CONFIRMATORY"),
        data_kind=kwargs.get("kind", "PUBLIC_HOLDOUT"),
    )


def test_document_draws_are_reproducible_and_reversing_a_domain_limits_the_claim():
    positive = [0.08, 0.15, 0.2, 0.3] * 5
    rows = [_domain(name, positive) for name in ("qasper", "tatqa")]
    independent = deepcopy(rows[::-1])
    assert _estimate(rows)["effect"] == "BOTH_DOMAINS_IMPROVED"
    assert _estimate(independent)["effect"] == "BOTH_DOMAINS_IMPROVED"
    assert rows == independent[::-1]
    a = rows[0]["inference"]
    assert 0.03 < a["lower"] < rows[0]["delta"] < a["upper"]
    assert a["p_value"] <= a["adjusted_p_value"] < 0.05
    rows[1] = _domain("tatqa", [-x for x in positive])
    assert _estimate(rows)["effect"] == "NOT_ESTABLISHED"
    assert rows[0]["inference"] == a
    assert rows[1]["inference"]["effect"] == "DECLINE"
    rows[1] = _domain("tatqa", [-0.1, 0.1] * 10)
    assert _estimate(rows)["effect"] == "NOT_ESTABLISHED"
    assert rows[1]["inference"]["effect"] == "INCONCLUSIVE"


@pytest.mark.parametrize(
    ("values", "missing", "reason"),
    [
        ([0.9], 0, "INSUFFICIENT_DOCUMENTS"),
        ([0.1, 0.2] * 3, 0, "INSUFFICIENT_DOCUMENTS"),
        ([0.1] * 20, 0, "DEGENERATE_RESAMPLING"),
        ([0.0] * 20, 0, "DEGENERATE_RESAMPLING"),
        ([0.15, None] * 12, 12, "INCOMPLETE_PAIRS"),
    ],
)
def test_unavailable_comparison_never_shrinks_the_holm_family(values, missing, reason):
    rows = [_domain("qasper", values, missing), _domain("tatqa", [0.1, 0.2] * 8)]
    assert _estimate(rows)["effect"] == "NOT_ESTABLISHED"
    a, b = [row["inference"] for row in rows]
    assert reason in a["reasons"] and a["status"] == "DESCRIPTIVE"
    assert a["lower"] is a["upper"] is a["adjusted_p_value"] is None
    assert b["adjusted_p_value"] == 2 * b["p_value"]


def test_holm_step_down_and_degraded_eligibility():
    assert _holm({"x": 0.02, "y": 0.03}) == {"x": 0.04, "y": 0.04}
    assert _holm({"y": 0.04, "x": 0.005}) == {"x": 0.01, "y": 0.04}
    rows = [_domain(name, [0.1, 0.2] * 10) for name in ("qasper", "tatqa")]
    assert _estimate(rows, kind="SYNTHETIC")["effect"] == "NOT_ESTABLISHED"
    assert rows[0]["inference"]["reasons"] == ["SYNTHETIC"]
    _estimate(rows, classification="EXPLORATORY")
    assert rows[0]["inference"]["reasons"] == ["EXPLORATORY_EXECUTION"]
    rows[0]["arms"][0]["evidence_coverage"] = 0.4
    _estimate(rows)
    assert rows[0]["inference"]["reasons"] == ["INSUFFICIENT_COVERAGE"]


@pytest.mark.parametrize(
    "change",
    [
        {"seed": True},
        {"resamples": 999},
        {"confidence_level": 1},
        {"primary_test": "unregistered"},
        {"correction_scope": "significant_only"},
        {"missing_policy": "omit"},
        {"posthoc": True},
    ],
)
def test_inference_plan_is_strict(change):
    with pytest.raises(ValidationError):
        InferencePlan(**parameters(**change))


def test_inference_family_must_cover_all_registered_domains():
    analysis = {
        "primary_metric": "answer_pass_rate",
        "scoring_rubric": "v1",
        "uncertainty": "document_bootstrap",
        "correction": "holm",
        "exclusions": [],
        "inference": parameters(),
    }
    assert plan_for(analysis, {"qasper", "tatqa"}).resamples == 2000
    with pytest.raises(ValueError, match="registered family"):
        plan_for(analysis, {"qasper"})
    with pytest.raises(ValueError, match="registered family"):
        plan_for(analysis | {"correction": "none"}, {"qasper", "tatqa"})
