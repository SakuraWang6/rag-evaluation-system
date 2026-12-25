"""Eligibility and denominators for standalone and frozen review outcomes."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Literal

from rag_eval.contracts.observation import ObservationCompleteness, ObservationStatus
from rag_eval.evaluation.unified.answer_observation import (
    has_complete_answer,
    has_visible_text,
)
from rag_eval.runs.models import ArtifactAnswerStatus, RunArtifactCaseV2

SupportUnavailable = Literal[
    "answer_unavailable",
    "context_unobserved",
    "context_incomplete",
    "context_empty",
    "context_content_missing",
]


def can_review_answer(case: RunArtifactCaseV2) -> bool:
    """Reviews judge an actual answer. They cannot repair a failed request."""
    return (
        case.status == "completed"
        and case.answer_judgment.status != ArtifactAnswerStatus.UNAVAILABLE
        and case.adapter_result is not None
        and has_complete_answer(case.adapter_result.trace.answer)
    )


def support_unavailable_reason(case: RunArtifactCaseV2) -> SupportUnavailable | None:
    """Support needs the complete text actually supplied to this generation."""
    if not can_review_answer(case) or case.adapter_result is None:
        return "answer_unavailable"
    context = case.adapter_result.trace.final_context
    if context.observation_status != ObservationStatus.OBSERVED:
        return "context_unobserved"
    if context.completeness != ObservationCompleteness.COMPLETE:
        return "context_incomplete"
    if not context.items:
        return "context_empty"
    if not all(has_visible_text(item.content) for item in context.items):
        return "context_content_missing"
    return None


def support_summary(
    rows: Iterable[tuple[str | None, SupportUnavailable | None]],
) -> dict:
    """Count every repetition once. Only decisive verdicts enter the support rate."""
    counts = {"supported": 0, "unsupported": 0, "needs_review": 0, "not_reviewed": 0}
    reasons: Counter[str] = Counter()
    for verdict, reason in rows:
        if reason:
            reasons[reason] += 1
            counts["not_reviewed"] += 1
        else:
            counts[verdict or "not_reviewed"] += 1
    judged = counts["supported"] + counts["unsupported"]
    return {
        "counts": counts,
        "coverage": {
            "eligible": sum(counts.values()) - reasons.total(),
            "judged": judged,
            "supported_rate": counts["supported"] / judged if judged else None,
            "unavailable_reasons": dict(reasons),
        },
    }
