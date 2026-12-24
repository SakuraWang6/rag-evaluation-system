"""Select a publishable subset without modifying approval history."""

from __future__ import annotations

from collections import defaultdict
from typing import Literal

from rag_eval.authoring.ledger import LedgerConflictError
from rag_eval.authoring.models import (
    ApprovedCase,
    AuthoringModel,
    BenchmarkTargetCandidate,
)
from rag_eval.authoring.quality import canonical_digest

ExclusionReason = Literal["superseded", "not_admitted", "missing_target"]


def _exclusion(target: BenchmarkTargetCandidate | None) -> ExclusionReason | None:
    if target is None:
        return "missing_target"
    if target.superseded_by_target_id:
        return "superseded"
    if not target.generation_eligible or not target.target_revision_digest:
        return "not_admitted"
    return None


class PublicationMember(AuthoringModel):
    case_id: str
    candidate_id: str
    question: str
    target_id: str
    eligible: bool
    reason: ExclusionReason | None
    successor_target_id: str | None
    replacement_case_ids: tuple[str, ...]


class PublicationPlan(AuthoringModel):
    selection_digest: str
    members: tuple[PublicationMember, ...]
    eligible_case_ids: tuple[str, ...]

    @classmethod
    def build(
        cls,
        dataset_id: str,
        approvals: list[ApprovedCase],
        targets: list[BenchmarkTargetCandidate],
    ) -> PublicationPlan:
        by_id = {item.target_id: item for item in targets}
        active: dict[str, list[str]] = defaultdict(list)
        for approved in approvals:
            target = by_id.get(approved.candidate.target_id)
            if target and _exclusion(target) is None:
                active[target.target_id].append(approved.case_id)
        members = tuple(_member(approved, by_id, active) for approved in approvals)
        digest = canonical_digest(
            {
                "dataset": dataset_id,
                "approved": [item.model_dump(mode="json") for item in approvals],
                "targets": [
                    by_id[identifier].model_dump(mode="json")
                    for identifier in sorted({member.target_id for member in members})
                    if identifier in by_id
                ],
                "members": [item.model_dump(mode="json") for item in members],
            }
        )
        return cls(
            selection_digest=digest,
            members=members,
            eligible_case_ids=tuple(item.case_id for item in members if item.eligible),
        )

    def select(self, digest: str | None, case_ids: list[str] | None) -> tuple[str, ...]:
        if not self.members:
            raise ValueError(
                "at least one approved question is required before publication"
            )
        if digest is None and case_ids is None:
            # A correction must never silently reduce an implicitly selected set.
            selected = [item.case_id for item in self.members]
        elif digest != self.selection_digest or not case_ids:
            raise LedgerConflictError(
                "refresh the publication plan and confirm a non-empty selection"
            )
        else:
            selected = case_ids
        if len(set(selected)) != len(selected):
            raise LedgerConflictError("publication selection contains duplicate Cases")
        reasons = {item.case_id: item.reason for item in self.members}
        for case_id in selected:
            if reason := reasons.get(case_id, "not_approved"):
                raise LedgerConflictError(
                    f"Case {case_id} cannot be published ({reason})"
                )
        return tuple(sorted(selected))


def _member(
    approved: ApprovedCase,
    targets: dict[str, BenchmarkTargetCandidate],
    active: dict[str, list[str]],
) -> PublicationMember:
    candidate = approved.candidate
    target = targets.get(candidate.target_id)
    reason = _exclusion(target)
    successor = target.superseded_by_target_id if target else None
    latest = successor
    seen = {candidate.target_id}
    while latest and latest in targets:
        if latest in seen:
            raise LedgerConflictError("cycle in the target revision chain")
        seen.add(latest)
        following = targets[latest].superseded_by_target_id
        if not following:
            break
        latest = following
    return PublicationMember(
        case_id=approved.case_id,
        candidate_id=candidate.candidate_id,
        question=candidate.question,
        target_id=candidate.target_id,
        eligible=reason is None,
        reason=reason,
        successor_target_id=successor,
        replacement_case_ids=tuple(active.get(latest, ())) if latest else (),
    )
