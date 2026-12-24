"""No public material. All document-level effects are prespecified synthetic inputs."""

import json
import runpy
from copy import deepcopy
from importlib.resources import files
from math import exp, log, sqrt
from pathlib import Path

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
                "minimum_evidence_observation_rate": 0.8,
            }
            for name in domains
        },
        **overrides,
    }


def test_resample_protocol_ceiling_matches_published_contract():
    maximum = InferencePlan.model_json_schema()["properties"]["resamples"]["maximum"]
    assert maximum == 100_000
    analysis = study_analysis()
    analysis["inference"]["resamples"] = maximum
    assert plan_for(analysis).resamples == maximum
    analysis["inference"]["resamples"] = maximum + 1
    with pytest.raises(ValidationError, match="resamples"):
        plan_for(analysis)


def guarded_parameters(**overrides):
    return parameters(
        version="document-bootstrap/2",
        primary_test="hoeffding_guarded_bootstrap_greater",
        **overrides,
    )


def study_analysis(domains=("qasper", "tatqa"), *, data_kind="SYNTHETIC"):
    catalog = json.loads(
        files("rag_eval.managed").joinpath("protocols.json").read_bytes()
    )
    return {
        "primary_metric": "answer_pass_rate",
        "paired_comparison": "A:B",
        "protocol": catalog["native-context/1"],
        "scoring_rubric": "v1",
        "uncertainty": "document_bootstrap",
        "correction": "holm",
        "exclusions": [],
        "inference": guarded_parameters(domains=domains, data_kind=data_kind),
    }


def _domain(name, values, missing=0):
    return {
        "domain": name,
        "document_results": [{"planned": 1, "delta": value} for value in values],
        "delta": None if missing else sum(values) / len(values),
        "missing": missing,
        "arms": [{"primary": True, "evidence_observation_rate": 1.0}] * 2
        + [{"primary": False, "evidence_observation_rate": None}],
    }


def _estimate(rows, **kwargs):
    return infer(
        rows,
        InferencePlan(**kwargs.get("plan", parameters())),
        classification=kwargs.get("classification", "CONFIRMATORY"),
        data_kind=kwargs.get("kind", "PUBLIC_HOLDOUT"),
    )


def test_document_draws_are_reproducible_and_reversing_a_domain_limits_the_claim():
    positive = [0.4, 0.45, 0.55, 0.6] * 16
    plan = guarded_parameters()
    rows = [_domain(name, positive) for name in ("qasper", "tatqa")]
    independent = deepcopy(rows[::-1])
    result = _estimate(rows, plan=plan)
    assert result["effect"] == "BOTH_DOMAINS_IMPROVED"
    assert result["interval"] == "bonferroni_basic_hoeffding"
    assert _estimate(independent, plan=plan) == result
    assert rows == independent[::-1]
    a = rows[0]["inference"]
    assert 0.03 < a["lower"] < rows[0]["delta"] < a["upper"]
    assert a["p_value"] <= a["adjusted_p_value"] < 0.05
    radius = sqrt(2 * log(4 / 0.05) / len(positive))
    assert a["lower"] == pytest.approx(0.5 - radius)
    assert a["upper"] == pytest.approx(0.5 + radius)
    assert a["p_value"] == pytest.approx(exp(-len(positive) * (0.5 - 0.03) ** 2 / 2))
    assert a["adjusted_p_value"] == 2 * a["p_value"]
    rows[1] = _domain("tatqa", [-x for x in positive])
    assert _estimate(rows, plan=plan)["effect"] == "NOT_ESTABLISHED"
    assert rows[0]["inference"] == a
    assert rows[1]["inference"]["effect"] == "DECLINE"
    rows[1] = _domain("tatqa", [-0.1, 0.1] * 10)
    assert _estimate(rows, plan=plan)["effect"] == "NOT_ESTABLISHED"
    assert rows[1]["inference"]["effect"] == "INCONCLUSIVE"
    rows[1] = _domain("tatqa", [0.1] * len(positive))
    assert _estimate(rows, plan=plan)["effect"] == "NOT_ESTABLISHED"
    assert rows[1]["inference"]["reasons"] == ["DEGENERATE_RESAMPLING"]
    assert rows[0]["inference"] == a


def test_baseline_roundoff_cannot_manufacture_document_variance():
    for plan in (parameters(), guarded_parameters()):
        for sign in (1, -1, 0):
            values = [sign * ((k + 1) / 10 - k / 10) for k in range(8)]
            rows = [_domain(name, values) for name in ("qasper", "tatqa")]
            assert _estimate(rows, plan=plan)["effect"] == "NOT_ESTABLISHED"
            for row in rows:
                test = row["inference"]
                assert test["status"] == "DESCRIPTIVE"
                assert test["reasons"] == ["DEGENERATE_RESAMPLING"]
                assert test["lower"] is test["upper"] is None
                assert test["p_value"] is test["adjusted_p_value"] is None
        # Much smaller than any reported percentage precision, but well resolved.
        values = [0.1, 0.1 + 1e-13] * 4
        rows = [_domain(name, values) for name in ("qasper", "tatqa")]
        _estimate(rows, plan=plan)
        assert all(row["inference"]["status"] == "ESTIMATED" for row in rows)


def test_unseen_tail_retains_legacy_estimates_but_cannot_establish_gain():
    rows = [_domain(name, [0.08, 0.12] * 4) for name in ("qasper", "tatqa")]
    assert _estimate(rows)["effect"] == "NOT_ESTABLISHED"
    for row in rows:
        old = row["inference"]
        assert old["status"] == "ESTIMATED" and old["effect"] == "INCONCLUSIVE"
        assert old["reasons"] == ["UNCALIBRATED_BOOTSTRAP"]
        assert old["lower"] > 0.03 and old["adjusted_p_value"] == 2 / 2001
    assert _estimate(rows, plan=guarded_parameters())["effect"] == "NOT_ESTABLISHED"
    for row in rows:
        guarded = row["inference"]
        assert guarded["effect"] == "INCONCLUSIVE"
        assert guarded["lower"] <= 0 and guarded["upper"] == 1
        assert guarded["adjusted_p_value"] == 1


def test_v1_numeric_replay_does_not_reissue_the_historical_effect():
    values = [0.08, 0.15, 0.2, 0.3] * 5
    rows = [_domain(name, values) for name in ("qasper", "tatqa")]
    outcome = _estimate(rows)
    assert outcome["interval"] == "bonferroni_basic"
    assert outcome["effect"] == "NOT_ESTABLISHED"
    expected = [(0.142, 0.223), (0.141, 0.2195)]
    for row, bounds in zip(rows, expected, strict=True):
        test = row["inference"]
        assert (test["lower"], test["upper"]) == pytest.approx(bounds)
        assert test["p_value"] == 1 / 2001
        assert test["adjusted_p_value"] == 2 / 2001
    rows[1] = _domain("tatqa", [-x for x in values])
    _estimate(rows)
    assert rows[1]["inference"]["upper"] < 0
    assert rows[1]["inference"]["effect"] == "INCONCLUSIVE"


def test_guard_requires_registered_domains_real_sources_and_bounded_differences():
    rows = [_domain(name, [0.4, 0.6] * 32) for name in ("qasper", "tatqa")]
    outcome = _estimate(rows[:1], plan=guarded_parameters())
    assert outcome["family_size"] == 2
    assert rows[0]["inference"]["reasons"] == ["INCOMPLETE_FAMILY"]
    _estimate(rows, plan=guarded_parameters(data_kind="SYNTHETIC"))
    assert all(row["inference"]["reasons"] == ["SYNTHETIC"] for row in rows)
    rows[0]["document_results"][0]["delta"] = 1.01
    with pytest.raises(ValueError, match="outside"):
        _estimate(rows, plan=guarded_parameters())


def test_synthetic_calibration_separates_historical_and_guarded_decisions():
    script = Path(__file__).resolve().parents[2] / "scripts" / "calibrate_inference.py"
    cell = runpy.run_path(str(script))["_simulate"]("rare_large_loss", 8, 8)
    assert cell["population_mean"] == 0
    assert cell["claims"]["historical_v1"]["false_both_gain_rate"] == 2 / 8
    assert cell["claims"]["current_v1"]["false_both_gain_rate"] == 0
    assert cell["claims"]["current_v2"]["false_both_gain_rate"] == 0
    assert cell["intervals_v1"]["joint_coverage_when_both_estimated"] == 1 / 8
    assert cell["intervals_v2"]["joint_coverage_when_both_estimated"] == 1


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
    rows[0]["arms"][0]["evidence_observation_rate"] = 0.4
    _estimate(rows)
    assert rows[0]["inference"]["reasons"] == ["INSUFFICIENT_OBSERVATION"]


@pytest.mark.parametrize(
    "change",
    [
        {"seed": True},
        {"resamples": 999},
        {"confidence_level": 1},
        {"primary_test": "unregistered"},
        {"primary_test": "hoeffding_guarded_bootstrap_greater"},
        {"version": "document-bootstrap/2"},
        {"correction_scope": "significant_only"},
        {"missing_policy": "omit"},
        {"posthoc": True},
    ],
)
def test_inference_plan_is_strict(change):
    with pytest.raises(ValidationError):
        InferencePlan(**parameters(**change))


def test_inference_family_must_cover_all_registered_domains():
    analysis = study_analysis(data_kind="PUBLIC_HOLDOUT")
    assert plan_for(analysis, {"qasper", "tatqa"}).resamples == 2000
    with pytest.raises(ValueError, match="registered family"):
        plan_for(analysis, {"qasper"})
    with pytest.raises(ValueError, match="registered family"):
        plan_for(study_analysis(("qasper",), data_kind="PUBLIC_HOLDOUT"), {"qasper"})
    for change in (
        {"correction": "none"},
        {"thresholds": {"minimum_gain": 0.1, "evidence_coverage": 0.95}},
        {"inference": parameters()},
        {"protocol": {"version": "native-context/1"}},
    ):
        with pytest.raises(ValueError):
            plan_for(analysis | change, {"qasper", "tatqa"})
