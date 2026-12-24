"""Eligibility shared by answer scoring, attribution and review."""

from __future__ import annotations

import unicodedata

from rag_eval.contracts.observation import (
    ContentObservation,
    ObservationCompleteness,
    ObservationStatus,
)


def has_complete_answer(observation: ContentObservation) -> bool:
    return (
        observation.observation_status == ObservationStatus.OBSERVED
        and observation.completeness == ObservationCompleteness.COMPLETE
        # A format control, variation selector or isolated combining mark
        # does not constitute an answer. Keep the original text untouched.
        and any(
            unicodedata.category(char)[0] in "LNPS"
            and char not in "\u115f\u1160\u2800\u3164\uffa0"
            for char in observation.content or ""
        )
    )
