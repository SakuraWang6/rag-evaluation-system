"""Predeclared paired-document inference, separate from per-question AnalysisContract."""

from __future__ import annotations

import math
import random
from statistics import fmean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class DomainRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    minimum_documents: int = Field(ge=2, le=1_000_000)
    minimum_gain: float = Field(ge=0, le=1)
    evidence_coverage: float = Field(ge=0, le=1)


class InferencePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: Literal["document-bootstrap/1"]
    data_kind: Literal["SYNTHETIC", "PUBLIC_HOLDOUT"]
    confidence_level: float = Field(ge=0.90, le=0.99)
    resamples: int = Field(ge=1000, le=100_000)
    seed: int = Field(ge=0, le=2_147_483_647)
    primary_test: Literal["centered_bootstrap_greater"]
    correction_scope: Literal["registered_domains"]
    missing_policy: Literal["complete_pairs"]
    domains: dict[
        Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")], DomainRule
    ] = Field(min_length=1)


def plan_for(analysis: dict, domains: set[str]) -> InferencePlan | None:
    if "inference" not in analysis:
        return None
    plan = InferencePlan.model_validate(analysis["inference"])
    if (
        set(plan.domains) != domains
        or analysis.get("primary_metric") != "answer_pass_rate"
        or analysis.get("uncertainty") != "document_bootstrap"
        or analysis.get("correction") != "holm"
        or analysis.get("scoring_rubric") != "v1"
        or analysis.get("exclusions") != []
    ):
        raise ValueError("inference plan differs from the registered family")
    return plan


def _holm(probabilities: dict[str, float]) -> dict[str, float]:
    """Holm step-down adjusted p-values. Keep unavailable hypotheses in the family."""
    result = {}
    previous = 0.0
    for i, (domain, p) in enumerate(
        sorted(probabilities.items(), key=lambda x: (x[1], x[0]))
    ):
        previous = max(previous, min(1.0, (len(probabilities) - i) * p))
        result[domain] = previous
    return result


def _bootstrap(deltas: list[float], domain: str, plan: InferencePlan) -> dict | None:
    """Basic bootstrap interval and one-sided test of mean improvement above the margin.

    Equal-weight document means are sufficient for this linear statistic. Drawing
    one mean preserves every paired question and repetition in that document.
    """
    if len(set(deltas)) < 2:
        return None
    rng = random.Random(f"document-bootstrap/1:{plan.seed}:{domain}")
    n = len(deltas)
    estimate = fmean(deltas)
    margin = plan.domains[domain].minimum_gain
    centered = sorted(
        fmean(rng.choice(deltas) for _ in range(n)) - estimate
        for _ in range(plan.resamples)
    )
    # Conserve the registered family confidence by allocating equal two-sided
    # tail areas. These are simultaneous Bonferroni intervals, not Holm intervals.
    tail = (1.0 - plan.confidence_level) / (2 * len(plan.domains))
    index = math.floor(tail * (plan.resamples - 1))
    lo = max(-1.0, estimate - centered[-1 - index])
    hi = min(1.0, estimate - centered[index])
    if lo >= hi:
        return None
    extreme = sum(error >= estimate - margin - 1e-12 for error in centered)
    return {
        "lower": lo,
        "upper": hi,
        "p_value": (extreme + 1) / (plan.resamples + 1),
    }


def infer(
    domains: list[dict],
    plan: InferencePlan | None,
    *,
    classification: str,
    data_kind: str,
) -> dict:
    """Add disclosure-safe results to domain rows. Never infer from a subset of missing pairs."""
    values = {}
    for domain in domains:
        key = domain["domain"]
        rule = plan.domains[key] if plan else None
        documents = domain["document_results"]
        sample = [doc["delta"] for doc in documents if doc["delta"] is not None]
        reasons = []
        if not plan:
            reasons.append("NO_INFERENCE_PLAN")
        if data_kind != "PUBLIC_HOLDOUT":
            reasons.append(
                "SYNTHETIC" if data_kind == "SYNTHETIC" else "UNKNOWN_SOURCE"
            )
        if classification != "CONFIRMATORY":
            reasons.append("EXPLORATORY_EXECUTION")
        if len(domains) != 2:
            reasons.append("INCOMPLETE_FAMILY")
        if (
            domain["missing"]
            or domain["delta"] is None
            or len(sample) != len(documents)
        ):
            reasons.append("INCOMPLETE_PAIRS")
        if len(sample) < (rule.minimum_documents if rule else 2):
            reasons.append("INSUFFICIENT_DOCUMENTS")
        if rule and any(
            arm["evidence_coverage"] is None
            or arm["evidence_coverage"] < rule.evidence_coverage
            for arm in domain["arms"]
            if arm["primary"]
        ):
            reasons.append("INSUFFICIENT_COVERAGE")
        result = {
            "status": "DESCRIPTIVE",
            "effect": "UNDETERMINED",
            "reasons": reasons,
            "complete_documents": len(sample),
            "minimum_documents": rule.minimum_documents if rule else None,
            "minimum_gain": rule.minimum_gain if rule else None,
            "evidence_coverage": rule.evidence_coverage if rule else None,
            "lower": None,
            "upper": None,
            "p_value": None,
            "adjusted_p_value": None,
        }
        domain["inference"] = result
        values[key] = 1.0
        if reasons or plan is None:
            continue
        test = _bootstrap(sample, key, plan)
        if not test:
            reasons.append("DEGENERATE_RESAMPLING")
            continue
        result.update(test, status="ESTIMATED")
        values[key] = test["p_value"]

    adjusted = _holm(values)
    for domain in domains:
        result = domain["inference"]
        if result["status"] == "ESTIMATED" and plan:
            p = adjusted[domain["domain"]]
            result["adjusted_p_value"] = p
            if (
                p <= 1.0 - plan.confidence_level
                and result["lower"] > result["minimum_gain"]
            ):
                result["effect"] = "PRACTICAL_GAIN"
            elif result["upper"] < 0:
                result["effect"] = "DECLINE"
            else:
                result["effect"] = "INCONCLUSIVE"
    both = len(domains) == 2 and all(
        domain["inference"]["effect"] == "PRACTICAL_GAIN" for domain in domains
    )
    return {
        "data_kind": data_kind,
        "method": plan.version if plan else None,
        "primary_test": plan.primary_test if plan else None,
        "correction": "holm" if plan else None,
        "interval": "bonferroni_basic" if plan else None,
        "family_size": len(domains),
        "confidence_level": plan.confidence_level if plan else None,
        "seed": plan.seed if plan else None,
        "resamples": plan.resamples if plan else None,
        "effect": "BOTH_DOMAINS_IMPROVED" if both else "NOT_ESTABLISHED",
    }
