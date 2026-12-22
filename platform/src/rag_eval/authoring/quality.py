"""Typed Dataset Generator admission and semantic-quality contracts.

Assessments are immutable observations.  Workflow state is deliberately
derived from the latest applicable assessment so callers cannot persist
contradictory combinations such as ``PASS`` plus ``REJECTED``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

AUTHORING_QUALITY_POLICY_VERSION = "authoring-quality-gate/1.1"
P0_REGRESSION_FIXTURES = {
    "HRQ-P0-01": (
        "case-a3c206fcba4140e9b51b8ed4152dd4f9: header-only Gold cannot "
        "support the question predicate"
    ),
    "HRQ-P0-02": (
        "case-1a91abee7ca046daaccc6ee1d638f1f8: an omitted independent "
        "paragraph must enter alternative-evidence review"
    ),
    "HRQ-P0-03": (
        "candidate-7a0f13c385c04be2b1e8318d724d9fcb: a positive target cannot "
        "resolve to abstention"
    ),
    "HRQ-P0-04": (
        "candidate-a31f8ea7c8ec421e90ac55a3d9cef30d: a caption cannot replace "
        "the adjacent table content"
    ),
}


class QualityModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AuditMethod(StrEnum):
    AUTOMATED_STRUCTURAL = "AUTOMATED_STRUCTURAL"
    LLM_ASSISTED_SEMANTIC = "LLM_ASSISTED_SEMANTIC"
    HUMAN_VERIFIED = "HUMAN_VERIFIED"


class AssessmentResult(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    REVIEW = "REVIEW"


class AdmissionState(StrEnum):
    PENDING = "PENDING"
    ADMITTED = "ADMITTED"
    REJECTED = "REJECTED"


class SuccessorPilotSelection(QualityModel):
    policy_version: str = AUTHORING_QUALITY_POLICY_VERSION
    requested_prose: int = Field(default=12, ge=1)
    requested_table: int = Field(default=12, ge=1)
    admitted_prose_census: int = Field(ge=0)
    admitted_table_census: int = Field(ge=0)
    prose_target_ids: tuple[str, ...] = ()
    table_target_ids: tuple[str, ...] = ()

    @property
    def target_ids(self) -> tuple[str, ...]:
        return self.prose_target_ids + self.table_target_ids

    def api_view(self) -> dict[str, object]:
        return {
            **self.model_dump(mode="json"),
            "target_ids": list(self.target_ids),
            "selected_count": len(self.target_ids),
            "shortfall": {
                "prose": max(0, self.requested_prose - len(self.prose_target_ids)),
                "table": max(0, self.requested_table - len(self.table_target_ids)),
            },
        }


class AssessmentConfidence(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class GoldCompletenessStatus(StrEnum):
    CONFIRMED_INCOMPLETE = "CONFIRMED_INCOMPLETE"
    LIKELY_INCOMPLETE = "LIKELY_INCOMPLETE"
    NO_ALTERNATIVE_FOUND = "NO_ALTERNATIVE_FOUND"
    HUMAN_REVIEW_REQUIRED = "HUMAN_REVIEW_REQUIRED"


class QualityDimension(StrEnum):
    QUESTION_NATURALNESS = "question_naturalness"
    QUESTION_AMBIGUITY_SCOPE = "question_ambiguity_scope"
    QUESTION_EVIDENCE_DEPENDENCY = "question_evidence_dependency"
    CAPABILITY_QUESTION_TYPE = "capability_question_type"
    ANSWER_CORRECTNESS = "answer_correctness"
    ANSWER_GRANULARITY = "answer_granularity"
    EVIDENCE_SUPPORT = "evidence_support"
    EVIDENCE_GRANULARITY = "evidence_granularity"
    GOLD_COMPLETENESS = "gold_completeness"
    EVIDENCE_LOGIC_REPRESENTABILITY = "evidence_logic_representability"
    DUPLICATE_STATUS = "duplicate_status"


REQUIRED_QUALITY_DIMENSIONS = tuple(QualityDimension)


def canonical_digest(value: object) -> str:
    """Hash JSON-compatible policy input using one stable representation."""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class QualityFinding(QualityModel):
    dimension: QualityDimension
    judgment: AssessmentResult
    reason: str = Field(min_length=1)
    confidence: AssessmentConfidence
    needs_human_review: bool
    audit_method: AuditMethod


class TargetAdmissionAssessment(QualityModel):
    assessment_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    target_revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessment_result: AssessmentResult
    reason_codes: tuple[str, ...] = ()
    reason: str = Field(min_length=1)
    confidence: AssessmentConfidence
    needs_human_review: bool
    audit_method: AuditMethod
    policy_version: str = AUTHORING_QUALITY_POLICY_VERSION
    assessor_identity: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    model_identity: str | None = None
    prompt_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _method_constraints(self) -> TargetAdmissionAssessment:
        if (
            self.audit_method == AuditMethod.LLM_ASSISTED_SEMANTIC
            and not self.needs_human_review
        ):
            raise ValueError("LLM-assisted target assessments must require human review")
        if self.assessment_result in {AssessmentResult.WARN, AssessmentResult.REVIEW} and not self.needs_human_review:
            raise ValueError("WARN/REVIEW target assessments must require human review")
        if tuple(sorted(set(self.reason_codes))) != self.reason_codes:
            raise ValueError("target admission reason codes must be ordered and unique")
        return self


def target_admission_state(
    assessments: tuple[TargetAdmissionAssessment, ...],
) -> AdmissionState:
    """Derive target workflow state; rejected revisions are terminal."""

    if not assessments:
        return AdmissionState.PENDING
    if any(item.assessment_result == AssessmentResult.FAIL for item in assessments):
        return AdmissionState.REJECTED
    latest = assessments[-1]
    if latest.policy_version != AUTHORING_QUALITY_POLICY_VERSION:
        return AdmissionState.PENDING
    if latest.assessment_result != AssessmentResult.PASS:
        return AdmissionState.PENDING
    if latest.audit_method in {
        AuditMethod.AUTOMATED_STRUCTURAL,
        AuditMethod.HUMAN_VERIFIED,
    }:
        return AdmissionState.ADMITTED
    return AdmissionState.PENDING


class AlternativeEvidenceCandidate(QualityModel):
    alternative_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    canonical_object_id: str = Field(min_length=1)
    discovery_methods: tuple[str, ...] = Field(min_length=1)
    score: float = Field(ge=0.0, le=1.0)
    rationale: str = Field(min_length=1)
    exact_normalized_witness: bool = False


class AlternativeEvidenceReview(QualityModel):
    alternative_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    decision: str = Field(pattern=r"^(equivalent|not_equivalent|supporting_only)$")
    reason: str = Field(min_length=1)


class AlternativeEvidenceScreening(QualityModel):
    """Conservative LLM triage; it is never an evidence-completeness decision."""

    alternative_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    judgment: Literal["POSSIBLY_SUPPORTS", "UNCERTAIN"]
    reason: str = Field(min_length=1)
    confidence: AssessmentConfidence
    needs_human_review: Literal[True] = True
    audit_method: Literal[AuditMethod.LLM_ASSISTED_SEMANTIC] = (
        AuditMethod.LLM_ASSISTED_SEMANTIC
    )


class DeterministicIncompleteProof(QualityModel):
    """Machine-checkable authority required for an automated CONFIRMED result."""

    verified_support_assessment_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    omitted_alternative_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    matching_normalized_witness_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    independent_provenance_path: Literal[True] = True
    fact_bearing_object_role: Literal[True] = True


class QualityInputBinding(QualityModel):
    case_revision_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    gold_revision_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    question_revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    answer_revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    gold_semantics_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    canonical_document_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_version: str = AUTHORING_QUALITY_POLICY_VERSION
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def build(
        cls,
        *,
        case_revision_id: str,
        gold_revision_id: str,
        question: object,
        answer: object,
        gold_semantics: object,
        target_revision_digest: str,
        canonical_document_digest: str,
        policy_version: str = AUTHORING_QUALITY_POLICY_VERSION,
    ) -> QualityInputBinding:
        components: dict[str, Any] = {
            "case_revision_id": case_revision_id,
            "gold_revision_id": gold_revision_id,
            "question_revision_digest": canonical_digest(question),
            "answer_revision_digest": canonical_digest(answer),
            "gold_semantics_digest": canonical_digest(gold_semantics),
            "target_revision_digest": target_revision_digest,
            "canonical_document_digest": canonical_document_digest,
            "policy_version": policy_version,
        }
        return cls(**components, input_digest=canonical_digest(components))


class CandidateQualityAssessment(QualityModel):
    quality_schema_version: Literal["1.0", "1.1"] = "1.0"
    assessment_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    candidate_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    candidate_version: int = Field(ge=1)
    question_type: str = Field(min_length=1)
    difficulty: str = Field(default="NOT_APPLICABLE_NO_LABEL", pattern=r"^NOT_APPLICABLE_NO_LABEL$")
    binding: QualityInputBinding
    assessment_result: AssessmentResult
    overall_reason: str = Field(min_length=1)
    confidence: AssessmentConfidence
    needs_human_review: bool
    findings: tuple[QualityFinding, ...] = Field(min_length=len(REQUIRED_QUALITY_DIMENSIONS))
    gold_completeness: GoldCompletenessStatus
    alternative_candidates: tuple[AlternativeEvidenceCandidate, ...] = ()
    alternative_screenings: tuple[AlternativeEvidenceScreening, ...] = ()
    alternative_reviews: tuple[AlternativeEvidenceReview, ...] = ()
    deterministic_incomplete_proof: DeterministicIncompleteProof | None = None
    evidence_complete: bool | None = None
    completeness_reason: str | None = None
    audit_method: AuditMethod
    assessor_identity: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    model_identity: str | None = None
    prompt_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _quality_contract(self) -> CandidateQualityAssessment:
        dimensions = [item.dimension for item in self.findings]
        if set(dimensions) != set(REQUIRED_QUALITY_DIMENSIONS) or len(dimensions) != len(set(dimensions)):
            raise ValueError("candidate quality assessment must contain every required dimension exactly once")
        if any(item.audit_method != self.audit_method for item in self.findings):
            raise ValueError("quality finding audit methods must match their assessment")
        screening_ids = [item.alternative_id for item in self.alternative_screenings]
        known_alternatives = {item.alternative_id for item in self.alternative_candidates}
        if len(screening_ids) != len(set(screening_ids)) or not set(
            screening_ids
        ).issubset(known_alternatives):
            raise ValueError("alternative evidence screenings must be unique and reference known candidates")
        if self.audit_method == AuditMethod.LLM_ASSISTED_SEMANTIC:
            if not self.needs_human_review:
                raise ValueError("LLM-assisted assessment must require human review")
            if self.gold_completeness == GoldCompletenessStatus.CONFIRMED_INCOMPLETE:
                raise ValueError("LLM assistance cannot confirm Gold incompleteness")
            if self.evidence_complete is not None:
                raise ValueError("LLM assistance cannot decide Gold completeness")
            if any(not item.needs_human_review for item in self.findings):
                raise ValueError("LLM-assisted findings must remain pending human review")
            if self.quality_schema_version == "1.1":
                if self.gold_completeness not in {
                    GoldCompletenessStatus.LIKELY_INCOMPLETE,
                    GoldCompletenessStatus.HUMAN_REVIEW_REQUIRED,
                }:
                    raise ValueError(
                        "LLM assistance may only propose likely incomplete or human review required"
                    )
                if set(screening_ids) != known_alternatives:
                    raise ValueError(
                        "LLM assistance must screen every discovered alternative evidence candidate"
                    )
        if self.gold_completeness == GoldCompletenessStatus.CONFIRMED_INCOMPLETE:
            if self.audit_method == AuditMethod.AUTOMATED_STRUCTURAL:
                proof = self.deterministic_incomplete_proof
                alternatives = {
                    item.alternative_id: item for item in self.alternative_candidates
                }
                if (
                    proof is None
                    or proof.omitted_alternative_id not in alternatives
                    or not alternatives[proof.omitted_alternative_id].exact_normalized_witness
                    or self.evidence_complete is not False
                ):
                    raise ValueError(
                        "automated confirmed incompleteness requires an exact deterministic proof"
                    )
            elif self.deterministic_incomplete_proof is not None:
                raise ValueError(
                    "only automated structural assessment may attach a deterministic proof"
                )
        elif self.deterministic_incomplete_proof is not None:
            raise ValueError(
                "deterministic incomplete proof is valid only for confirmed incompleteness"
            )
        if self.audit_method != AuditMethod.HUMAN_VERIFIED and self.evidence_complete is True:
            raise ValueError("only a human-verified assessment can confirm complete evidence")
        if self.assessment_result in {AssessmentResult.WARN, AssessmentResult.REVIEW} and not self.needs_human_review:
            raise ValueError("WARN/REVIEW candidate assessments must require human review")
        if self.audit_method == AuditMethod.HUMAN_VERIFIED:
            if self.evidence_complete is None or not (self.completeness_reason or "").strip():
                raise ValueError("human quality assessment must decide and explain evidence completeness")
            reviewed = {item.alternative_id for item in self.alternative_reviews}
            known = {item.alternative_id for item in self.alternative_candidates}
            if reviewed != known:
                raise ValueError("human assessment must review every discovered alternative evidence candidate")
            if self.evidence_complete and any(
                item.decision == "equivalent" for item in self.alternative_reviews
            ):
                raise ValueError("Gold cannot be complete while an omitted equivalent evidence candidate remains")
        if self.assessment_result == AssessmentResult.PASS:
            if any(item.judgment != AssessmentResult.PASS for item in self.findings):
                raise ValueError("PASS assessment requires every quality dimension to pass")
            if self.audit_method == AuditMethod.HUMAN_VERIFIED and self.evidence_complete is not True:
                raise ValueError("human PASS requires confirmed complete evidence")
            if self.audit_method == AuditMethod.HUMAN_VERIFIED and self.gold_completeness != GoldCompletenessStatus.NO_ALTERNATIVE_FOUND:
                raise ValueError("human PASS requires every alternative candidate to be resolved")
        return self

    @property
    def human_release_eligible(self) -> bool:
        return (
            self.quality_schema_version == "1.1"
            and self.audit_method == AuditMethod.HUMAN_VERIFIED
            and self.assessment_result == AssessmentResult.PASS
            and self.evidence_complete is True
            and all(item.judgment == AssessmentResult.PASS for item in self.findings)
        )


class HumanQualityDecisionInput(QualityModel):
    findings: tuple[QualityFinding, ...] = Field(min_length=len(REQUIRED_QUALITY_DIMENSIONS))
    gold_completeness: GoldCompletenessStatus
    alternative_reviews: tuple[AlternativeEvidenceReview, ...] = ()
    evidence_complete: bool
    completeness_reason: str = Field(min_length=1)
    overall_reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _human_only(self) -> HumanQualityDecisionInput:
        if any(item.audit_method != AuditMethod.HUMAN_VERIFIED for item in self.findings):
            raise ValueError("human quality input must use HUMAN_VERIFIED findings")
        return self

    @classmethod
    def pass_all(
        cls,
        *,
        reason: str,
        alternative_reviews: tuple[AlternativeEvidenceReview, ...] = (),
        confidence: AssessmentConfidence = AssessmentConfidence.HIGH,
    ) -> HumanQualityDecisionInput:
        findings = tuple(
            QualityFinding(
                dimension=dimension,
                judgment=AssessmentResult.PASS,
                reason=reason,
                confidence=confidence,
                needs_human_review=False,
                audit_method=AuditMethod.HUMAN_VERIFIED,
            )
            for dimension in REQUIRED_QUALITY_DIMENSIONS
        )
        return cls(
            findings=findings,
            gold_completeness=GoldCompletenessStatus.NO_ALTERNATIVE_FOUND,
            alternative_reviews=alternative_reviews,
            evidence_complete=True,
            completeness_reason=reason,
            overall_reason=reason,
        )
