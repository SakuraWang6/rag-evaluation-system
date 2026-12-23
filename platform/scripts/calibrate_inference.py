"""Rehearse the statistical rules on synthetic independent documents only."""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter
from itertools import product
from pathlib import Path
from statistics import fmean

from rag_eval.managed.inference import InferencePlan, infer

DOMAINS = ("qasper", "tatqa")
SIZES = (8, 32, 64)
SAMPLE_SEED = 431
BOOTSTRAP_SEEDS = (17, 29)
TRIALS = 400
MARGIN = 0.03
CONFIDENCE = 0.95
RESAMPLES = 2_000
# Integer percentage points and relative frequencies avoid rounding the null
# mean up or down at the boundary. Both domains sample independently from it.
POPULATIONS = {
    "symmetric_null": ((-10, 10), (1, 1)),
    "margin": ((-7, 13), (1, 1)),
    "negative_skew": ((-36, 8, 10), (1, 2, 2)),
    "rare_large_loss": ((-90, 8, 12), (2, 9, 9)),
    "positive_control": ((40, 60), (1, 1)),
}


def _plans(seed: int) -> tuple[InferencePlan, ...]:
    # Exercise the numeric branch directly, assuming the execution gates have
    # passed. No registration, report, study, document or authorization is used.
    return tuple(
        InferencePlan(
            version=f"document-bootstrap/{version}",
            primary_test=method,
            data_kind="PUBLIC_HOLDOUT",
            confidence_level=CONFIDENCE,
            resamples=RESAMPLES,
            seed=seed,
            correction_scope="registered_domains",
            missing_policy="complete_pairs",
            domains={
                key: {
                    "minimum_documents": 8,
                    "minimum_gain": MARGIN,
                    "minimum_evidence_observation_rate": 0.8,
                }
                for key in DOMAINS
            },
        )
        for version, method in (
            (1, "centered_bootstrap_greater"),
            (2, "hoeffding_guarded_bootstrap_greater"),
        )
    )


def _evaluate(samples, plan):
    rows = [
        {
            "domain": key,
            "document_results": [{"planned": 1, "delta": value} for value in sample],
            "delta": fmean(sample),
            "missing": 0,
            "arms": [{"primary": True, "evidence_observation_rate": 1.0}] * 2,
        }
        for key, sample in zip(DOMAINS, samples, strict=True)
    ]
    outcome = infer(rows, plan, classification="CONFIRMATORY", data_kind=plan.data_kind)
    tests = [row["inference"] for row in rows]
    claims = [test["effect"] == "PRACTICAL_GAIN" for test in tests]
    if all(claims) != (outcome["effect"] == "BOTH_DOMAINS_IMPROVED"):
        raise ValueError("inconsistent family decision")
    return tests, claims


def _historical_claim(test):
    # Reconstruct the old decision rule only in this synthetic comparison.
    return (
        test["status"] == "ESTIMATED"
        and test["adjusted_p_value"] <= 1 - CONFIDENCE
        and test["lower"] > MARGIN
    )


def _enumerate():
    """Exhaust the ordered all-positive sequences in issue #37, not all samples."""
    v1, v2 = _plans(17)
    counts = Counter()
    for sequence in product((0.08, 0.12), repeat=8):
        samples = [sequence, sequence]
        tests, old_claims = _evaluate(samples, v1)
        _, new_claims = _evaluate(samples, v2)
        mixed = len(set(sequence)) == 2
        for test in tests:
            if _historical_claim(test) != mixed or (
                mixed and test["adjusted_p_value"] != 2 / (RESAMPLES + 1)
            ):
                raise ValueError("historical all-positive calibration changed")
        counts["sequences"] += 1
        counts["historical_v1_both"] += mixed
        counts["current_v1_both"] += all(old_claims)
        counts["current_v2_both"] += all(new_claims)
    # Positive mixed sequences have equal probability and both domains have
    # the same raw p for each sequence. Any independent pairing passes Holm.
    return {
        "population": "rare_large_loss",
        "documents_per_domain": 8,
        "bootstrap_seed": 17,
        **counts,
        "historical_v1_false_both_probability_lower_bound": (0.9**8 - 2 * 0.45**8) ** 2,
    }


def _coverage(counts, tests, mean):
    estimated = [test for test in tests if test["status"] == "ESTIMATED"]
    slack = 4 * math.ulp(1.0)
    covered = sum(
        test["lower"] - slack <= mean <= test["upper"] + slack for test in estimated
    )
    counts["estimated"] += len(estimated)
    counts["covered"] += covered
    counts["estimated_both"] += len(estimated) == 2
    counts["covered_both"] += covered == 2


def _interval_rates(counts, trials):
    def ratio(a, b):
        return round(a / b, 6) if b else None

    return {
        "domain_unestimated_rate": ratio(2 * trials - counts["estimated"], 2 * trials),
        "domain_coverage_when_estimated": ratio(counts["covered"], counts["estimated"]),
        "either_unestimated_rate": ratio(trials - counts["estimated_both"], trials),
        "joint_coverage_when_both_estimated": ratio(
            counts["covered_both"], counts["estimated_both"]
        ),
        "both_estimated_and_covered_rate": ratio(counts["covered_both"], trials),
    }


def _simulate(population: str, size: int, trials: int) -> dict:
    points, weights = POPULATIONS[population]
    mean = sum(x * w for x, w in zip(points, weights, strict=True)) / (
        100 * sum(weights)
    )
    rng = random.Random(f"{SAMPLE_SEED}:{population}:{size}")
    values = [x / 100 for x in points]
    plans = [_plans(seed) for seed in BOOTSTRAP_SEEDS]
    v1_interval, v2_interval = Counter(), Counter()
    either, both = Counter(), Counter()
    for i in range(trials):
        samples = [rng.choices(values, weights, k=size) for _ in DOMAINS]
        v1, v2 = plans[i % len(plans)]
        old, old_claims = _evaluate(samples, v1)
        new, new_claims = _evaluate(samples, v2)
        _coverage(v1_interval, old, mean)
        _coverage(v2_interval, new, mean)
        for rule, claims in (
            ("historical_v1", [_historical_claim(test) for test in old]),
            ("current_v1", old_claims),
            ("current_v2", new_claims),
        ):
            either[rule] += any(claims)
            both[rule] += all(claims)
    return {
        "population": population,
        "population_mean": mean,
        "documents_per_domain": size,
        "intervals_v1": _interval_rates(v1_interval, trials),
        "intervals_v2": _interval_rates(v2_interval, trials),
        "claims": {
            rule: {
                "either_gain_rate": either[rule] / trials,
                "both_gain_rate": both[rule] / trials,
                "familywise_false_gain_rate": either[rule] / trials
                if mean <= MARGIN
                else None,
                "false_both_gain_rate": both[rule] / trials if mean <= MARGIN else None,
            }
            for rule in either
        },
    }


def calibrate():
    return {
        "scope": "synthetic_independent_documents_only",
        "trials_per_cell": TRIALS,
        "sample_seed": SAMPLE_SEED,
        "bootstrap_seeds_alternating": BOOTSTRAP_SEEDS,
        "resamples": RESAMPLES,
        "minimum_documents": 8,
        "minimum_gain": MARGIN,
        "confidence_level": CONFIDENCE,
        "domains": DOMAINS,
        "populations": {
            key: {"percentage_points": points, "weights": weights}
            for key, (points, weights) in POPULATIONS.items()
        },
        "ordered_positive_sequences": _enumerate(),
        "simulations": [
            _simulate(population, n, TRIALS)
            for population in POPULATIONS
            for n in SIZES
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", type=Path, help="verify an existing calibration JSON"
    )
    args = parser.parse_args()
    result = json.dumps(calibrate(), sort_keys=True, indent=2, allow_nan=False) + "\n"
    if args.check:
        if args.check.read_text(encoding="utf-8") != result:
            raise SystemExit("synthetic calibration differs")
    else:
        print(result, end="")
