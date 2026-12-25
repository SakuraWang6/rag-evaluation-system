"""Evidence required to admit imported annotations and reopen a frozen projection."""

from __future__ import annotations

from typing import Final, Protocol

from rag_eval.authoring.ledger import (
    AuthoringLedger,
    CaseDraft,
    CaseRevision,
    GoldPayload,
    GoldRevision,
    OriginKind,
    ReviewDecision,
    TargetKind,
)
from rag_eval.authoring.models import AuthoringDataset
from rag_eval.authoring.quality import canonical_digest

PUBLIC_PROJECTION_VERSION: Final = "public-docx-projection/6"
IMPORTER: Final = "public-annotation-projection"


class ProjectionSource(Protocol):
    generator_identity: str | None
    generator_version: str | None
    configuration_digest: str | None
    source_world: str | None
    source_document_ids: tuple[str, ...]


class FrozenOrigin(ProjectionSource, Protocol):
    origin_kind: str


def _matches_projection(source: ProjectionSource, configuration_digest: str) -> bool:
    return (
        source.generator_identity == IMPORTER
        and source.generator_version == PUBLIC_PROJECTION_VERSION
        and source.source_world in {"qasper", "tatqa"}
        and bool(source.source_document_ids)
        and source.configuration_digest == configuration_digest
    )


def release_error(
    origins: tuple[FrozenOrigin, ...], configuration_digest: str
) -> str | None:
    """A copied development Release must carry its own projection provenance."""
    if len(origins) != 1:
        return "invalid public projection origin, review and reimport"
    origin = origins[0]
    if origin.origin_kind != OriginKind.IMPORTED.value or not _matches_projection(
        origin, configuration_digest
    ):
        return f"expected {PUBLIC_PROJECTION_VERSION} origin, review and reimport"
    return None


def independent_reviewer(reviewer: str) -> bool:
    return reviewer.strip() not in {"", IMPORTER}


def attestation(draft: CaseDraft, payload: GoldPayload, reviewer: str) -> str:
    return canonical_digest(
        {
            "policy": "public-projection-review/1",
            "reviewer": reviewer,
            "case": draft.model_dump(mode="json"),
            "gold": payload.model_dump(mode="json"),
        }
    )


def review_errors(
    dataset: AuthoringDataset,
    ledger: AuthoringLedger,
    cases: list[CaseRevision],
    gold: list[GoldRevision],
) -> list[str]:
    """Require review of the exact source-bound projection for both revisions."""
    dataset_id = dataset.authoring_dataset_id
    reviews = ledger.list_reviews(dataset_id)
    approvals = ledger.list_approvals(dataset_id)
    gold_by_case = {item.case_id: item for item in gold}
    errors = []
    for case in cases:
        answer = gold_by_case.get(case.case_id)
        origin = case.draft.origin
        if (
            answer is None
            or answer.origin != origin
            or origin.kind != OriginKind.IMPORTED
            or not _matches_projection(origin, dataset.source.configuration_digest)
            or case.draft.source_digest != dataset.source.sha256
            or case.draft.canonical_contract_digest != dataset.canonical_contract_digest
            or case.actor != IMPORTER
            or answer.actor != IMPORTER
        ):
            errors.append(f"Case {case.case_id} is not a pinned public projection")
            continue
        case_history = ledger.case_history(dataset_id, case.case_id)
        gold_history = ledger.gold_history(dataset_id, answer.gold_id)
        for kind, ids in (
            (
                TargetKind.CASE,
                {r.case_revision_id for r in case_history if r.draft == case.draft},
            ),
            (
                TargetKind.GOLD,
                {
                    r.gold_revision_id
                    for r in gold_history
                    if r.payload == answer.payload
                },
            ),
        ):
            if not any(
                review.target_kind == kind
                and review.reviewed_revision_id in ids
                and review.decision == ReviewDecision.APPROVE
                and independent_reviewer(review.reviewer_identity)
                and review.comments
                == attestation(case.draft, answer.payload, review.reviewer_identity)
                and any(
                    a.approved_revision_id in ids
                    and a.target_kind == kind
                    and a.approver_identity == review.reviewer_identity
                    and a.reason == review.comments
                    for a in approvals
                )
                for review in reviews
            ):
                errors.append(
                    f"Missing or stale {kind.value} projection review for {case.case_id}"
                )
    return errors
