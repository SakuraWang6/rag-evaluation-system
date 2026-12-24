"""Eligibility shared by answer scoring, attribution and review."""

from __future__ import annotations

from rag_eval.contracts.observation import (
    ContentObservation,
    ObservationCompleteness,
    ObservationStatus,
)


def has_complete_answer(observation: ContentObservation) -> bool:
    return (
        observation.observation_status == ObservationStatus.OBSERVED
        and observation.completeness == ObservationCompleteness.COMPLETE
        and bool((observation.content or "").strip())
    )
