"""Eligibility shared by answer scoring, attribution and review."""

from __future__ import annotations

import unicodedata

from rag_eval.contracts.observation import (
    ContentObservation,
    ObservationCompleteness,
    ObservationStatus,
)


def has_visible_text(content: str | None) -> bool:
    # A format control, variation selector or isolated combining mark alone
    # cannot supply an answer or a context body. Keep original text untouched.
    return any(
        unicodedata.category(char)[0] in "LNPS"
        and char not in "\u115f\u1160\u2800\u3164\uffa0"
        for char in content or ""
    )


def has_complete_answer(observation: ContentObservation) -> bool:
    return (
        observation.observation_status == ObservationStatus.OBSERVED
        and observation.completeness == ObservationCompleteness.COMPLETE
        and has_visible_text(observation.content)
    )
