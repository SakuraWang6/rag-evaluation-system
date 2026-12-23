"""Predeclared paired-document inference, separate from per-question AnalysisContract."""

from __future__ import annotations

import math
import random
from statistics import fmean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.managed.protocols import protocol_for

# Direct callers can supply differences of rounded rates in [0, 1]. Allow a
# few rounding steps at the scale of the operands, including near zero.
_ROUNDING_SPAN = 4 * math.ulp(1.0)


class DomainRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    minimum_documents: int = Field(ge=2, le=1_000_000)
    minimum_gain: float = Field(ge=0, le=1)
    minimum_evidence_observation_rate: float = Field(ge=0, le=1)


class InferencePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: Literal["document-bootstrap/1", "document-bootstrap/2"]
    data_kind: Literal["SYNTHETIC", "PUBLIC_HOLDOUT"]
    confidence_level: float = Field(ge=0.90, le=0.99)
    resamples: int = Field(ge=1000, le=100_000)
    seed: int = Field(ge=0, le=2_147_483_647)
    primary_test: Literal[
        "centered_bootstrap_greater", "hoeffding_guarded_bootstrap_greater"
    ]
    correction_scope: Literal["registered_domains"]
    missing_policy: Literal["complete_pairs"]
    domains: dict[
        Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")], DomainRule
    ] = Field(min_length=1)

    @property
    def guarded(self) -> bool:
        return self.version == "document-bootstrap/2"

    @property
    def interval(self) -> str:
        return "bonferroni_basic_hoeffding" if self.guarded else "bonferroni_basic"

    @model_validator(mode="after")
    def check_method(self):
        if self.guarded != (self.primary_test == "hoeffding_guarded_bootstrap_greater"):
            raise ValueError("primary test differs from the registered version")
        return self


class _StudyAnalysis(BaseModel):
    """The same sealed execution contract applies to real and synthetic studies."""

    model_config = ConfigDict(extra="forbid", strict=True)
    primary_metric: Literal["answer_pass_rate"]
    paired_comparison: str
    protocol: dict[str, object]
    scoring_rubric: Literal["v1"]
    inference: InferencePlan
    uncertainty: Literal["document_bootstrap"]
    correction: Literal["holm"]
    exclusions: list[str] = Field(max_length=0)


def plan_for(analysis: dict, domains: set[str] | None = None) -> InferencePlan:
    """Validate an active study before dispatch or freeze. V1 is for replay only."""
    plan = _StudyAnalysis.model_validate(analysis).inference
    protocol_for(analysis)
    if not plan.guarded:
        raise ValueError("sealed studies require document-bootstrap/2")
    if (domains is not None and set(plan.domains) != domains) or (
        plan.data_kind == "PUBLIC_HOLDOUT" and len(plan.domains) != 2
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
    if any(not -1 <= delta <= 1 for delta in deltas):
        raise ValueError("document pass-rate difference outside [-1, 1]")
    if not deltas or max(deltas) - min(deltas) <= _ROUNDING_SPAN:
        return None
    # Version 2 envelops the very same bootstrap draws as version 1.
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
    if hi - lo <= _ROUNDING_SPAN:
        return None
    extreme = sum(error >= estimate - margin - 1e-12 for error in centered)
    p = (extreme + 1) / (plan.resamples + 1)
    if plan.guarded:
        # For independent documents at a fixed n and differences in [-1, 1],
        # Hoeffding bounds each tail at distance t by exp(-n*t*t/2). Enlarge
        # both the simultaneous interval and the raw p before Holm correction.
        radius = math.sqrt(-2 * math.log(tail) / n)
        lo = max(-1.0, min(lo, estimate - radius))
        hi = min(1.0, max(hi, estimate + radius))
        p = max(p, math.exp(-n * max(0.0, estimate - margin) ** 2 / 2))
    return {"lower": lo, "upper": hi, "p_value": p}


def infer(
    domains: list[dict],
    plan: InferencePlan,
    *,
    classification: str,
    data_kind: str,
) -> dict:
    """Add disclosure-safe results to domain rows. Never infer from a subset of missing pairs."""
    names = {domain["domain"] for domain in domains}
    family = set(plan.domains)
    if not names <= family:
        raise ValueError("comparison outside the registered family")
    if plan.data_kind == "SYNTHETIC":
        data_kind = "SYNTHETIC"
    values = dict.fromkeys(family, 1.0)
    for domain in domains:
        key = domain["domain"]
        rule = plan.domains[key]
        documents = [doc for doc in domain["document_results"] if doc["planned"] > 0]
        sample = [doc["delta"] for doc in documents if doc["delta"] is not None]
        reasons = []
        if data_kind != "PUBLIC_HOLDOUT":
            reasons.append(
                "SYNTHETIC" if data_kind == "SYNTHETIC" else "UNKNOWN_SOURCE"
            )
        if classification != "CONFIRMATORY":
            reasons.append("EXPLORATORY_EXECUTION")
        if len(domains) != 2 or len(names) != 2 or names != family:
            reasons.append("INCOMPLETE_FAMILY")
        if not documents:
            reasons.append("NO_APPLICABLE_DOCUMENTS")
        elif (
            domain["missing"]
            or domain["delta"] is None
            or len(sample) != len(documents)
        ):
            reasons.append("INCOMPLETE_PAIRS")
        if len(sample) < rule.minimum_documents:
            reasons.append("INSUFFICIENT_DOCUMENTS")
        observation_rates = [
            arm["evidence_observation_rate"] for arm in domain["arms"] if arm["primary"]
        ]
        if documents and (
            len(observation_rates) != 2
            or any(
                rate is None or not rule.minimum_evidence_observation_rate <= rate <= 1
                for rate in observation_rates
            )
        ):
            reasons.append("INSUFFICIENT_OBSERVATION")
        result = {
            "status": "DESCRIPTIVE",
            "effect": "UNDETERMINED",
            "reasons": reasons,
            "complete_documents": len(sample),
            "minimum_documents": rule.minimum_documents,
            "minimum_gain": rule.minimum_gain,
            "minimum_evidence_observation_rate": rule.minimum_evidence_observation_rate,
            "lower": None,
            "upper": None,
            "p_value": None,
            "adjusted_p_value": None,
        }
        domain["inference"] = result
        if reasons:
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
        if result["status"] == "ESTIMATED":
            p = adjusted[domain["domain"]]
            result["adjusted_p_value"] = p
            if not plan.guarded:
                # Keep the registered v1 estimates visible for reproducibility.
                # Stored reports retain the conclusions frozen at publication.
                result["reasons"].append("UNCALIBRATED_BOOTSTRAP")
                result["effect"] = "INCONCLUSIVE"
            elif (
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
        "method": plan.version,
        "primary_test": plan.primary_test,
        "correction": "holm",
        "interval": plan.interval,
        "family_size": len(family),
        "confidence_level": plan.confidence_level,
        "seed": plan.seed,
        "resamples": plan.resamples,
        "effect": "BOTH_DOMAINS_IMPROVED" if both else "NOT_ESTABLISHED",
    }
