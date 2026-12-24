"""Append-only product-layer adjudications for completed evaluation cases.

Run artifacts are research records and therefore immutable.  A reviewer (or a
configured semantic-review assistant) writes a separate, revisioned decision
stream here.  Every overlay is bound to the exact Artifact 2.0 case digest and
never rewrites the persisted evaluation case.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypedDict, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from rag_eval._review_batches import (
    ModelResponseError,
    ReviewBatchStore,
    ReviewConflict,
    SemanticReviewCoordinator,
    SemanticReviewError,
    SemanticReviewRunState,
    SemanticReviewRunStatus,
    review_lock,
)
from rag_eval.contracts.benchmark import BenchmarkAnswerKindV2
from rag_eval.evaluation.unified.answer_observation import has_visible_text
from rag_eval.review_policy import (
    SupportUnavailable,
    can_review_answer,
    support_summary,
    support_unavailable_reason,
)
from rag_eval.runs.models import ArtifactAnswerStatus, RunArtifactCaseV2
from rag_eval.storage.atomic import atomic_write_bytes, atomic_write_json
from rag_eval.storage.ids import safe_id

if TYPE_CHECKING:
    from rag_eval.authoring.providers import StructuredProposalProvider
    from rag_eval.llm import LLMConfigurationService


__all__ = [
    "ANSWER_SUPPORT_REVIEWER_DIGEST",
    "AnswerSupportReviewDecision",
    "AnswerSupportReviewRecord",
    "AnswerSupportReviewStore",
    "AnswerSupportVerdict",
    "CaseReviewDecision",
    "CaseReviewRecord",
    "CaseReviewSource",
    "CaseReviewStore",
    "CaseReviewVerdict",
    "ReviewConflict",
    "SemanticAnswerReviewer",
    "SemanticAnswerSupportReviewer",
    "SemanticReviewCoordinator",
    "SemanticReviewError",
    "SemanticReviewRunState",
    "SemanticReviewRunStatus",
    "answer_support_reviewer_digest",
    "can_review_answer",
    "case_review_overlay_api_view",
    "run_review_summary_api_view",
]


class ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaseReviewVerdict(StrEnum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    NEEDS_REVIEW = "needs_review"


class CaseReviewSource(StrEnum):
    HUMAN = "human"
    LLM = "llm"


class CaseReviewDecision(ReviewModel):
    revision: int = Field(ge=1)
    verdict: CaseReviewVerdict
    source: CaseReviewSource
    reviewer: str = Field(min_length=1, max_length=160)
    note: str = Field(default="", max_length=4000)
    created_at: datetime
    # Model/prompt identities are only set for an LLM assist.  They make the
    # non-human proposal traceable without storing provider credentials.
    model: str | None = Field(default=None, max_length=240)
    prompt_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class CaseReviewRecord(ReviewModel):
    schema_version: int = 1
    run_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    repetition: int = Field(ge=1)
    artifact_case_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    decisions: list[CaseReviewDecision] = Field(default_factory=list)

    @property
    def latest(self) -> CaseReviewDecision | None:
        return self.decisions[-1] if self.decisions else None

    @property
    def latest_human(self) -> CaseReviewDecision | None:
        """Return the final human adjudication, if one has been recorded.

        A human decision is intentionally terminal for the product verdict.
        The append-only history is retained in full, but a later automated
        retry must never silently replace a reviewer decision.
        """

        return next(
            (
                decision
                for decision in reversed(self.decisions)
                if decision.source == CaseReviewSource.HUMAN
            ),
            None,
        )

    def api_view(self) -> dict[str, object]:
        latest = self.latest
        return {
            "run_id": self.run_id,
            "case_id": self.case_id,
            "repetition": self.repetition,
            "artifact_case_digest": self.artifact_case_digest,
            "latest": latest.model_dump(mode="json") if latest is not None else None,
            "history": [item.model_dump(mode="json") for item in self.decisions],
        }


class AnswerSupportVerdict(StrEnum):
    """Whether the generated answer is supported by its final RAG context.

    The captured context can lack Gold evidence even when its observation is
    complete. A correct answer can equally be unsupported by that context.
    """

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    NEEDS_REVIEW = "needs_review"


class AnswerSupportReviewDecision(ReviewModel):
    revision: int = Field(ge=1)
    verdict: AnswerSupportVerdict
    source: CaseReviewSource
    reviewer: str = Field(min_length=1, max_length=160)
    note: str = Field(default="", max_length=4000)
    created_at: datetime
    model: str | None = Field(default=None, max_length=240)
    prompt_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AnswerSupportReviewRecord(ReviewModel):
    """A separate append-only review history for support/hallucination."""

    schema_version: int = 1
    run_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    repetition: int = Field(ge=1)
    artifact_case_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    decisions: list[AnswerSupportReviewDecision] = Field(default_factory=list)

    @property
    def latest(self) -> AnswerSupportReviewDecision | None:
        return self.decisions[-1] if self.decisions else None

    @property
    def latest_human(self) -> AnswerSupportReviewDecision | None:
        return next(
            (
                decision
                for decision in reversed(self.decisions)
                if decision.source == CaseReviewSource.HUMAN
            ),
            None,
        )

    def api_view(self) -> dict[str, object]:
        latest = self.latest
        return {
            "axis": "answer_support",
            "run_id": self.run_id,
            "case_id": self.case_id,
            "repetition": self.repetition,
            "artifact_case_digest": self.artifact_case_digest,
            "latest": latest.model_dump(mode="json") if latest is not None else None,
            "history": [item.model_dump(mode="json") for item in self.decisions],
        }


_Record = TypeVar("_Record", CaseReviewRecord, AnswerSupportReviewRecord)
_Verdict = TypeVar("_Verdict", CaseReviewVerdict, AnswerSupportVerdict)


class _ReviewStore(ReviewBatchStore, Generic[_Record, _Verdict]):
    """One revision stream per axis, run, case and repetition."""

    record_type: type[_Record]
    decision_type: type[CaseReviewDecision | AnswerSupportReviewDecision]
    human_label: str

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def ledger_revision(self, run_id: str) -> tuple[int | None, str | None]:
        """Cheap change hint for every repetition, never a source of decisions."""
        directory = self.root / safe_id(run_id)
        try:
            changed = directory.stat().st_mtime_ns
        except FileNotFoundError:
            return None, None
        try:
            with (directory / ".revision").open("rb") as stream:
                return changed, stream.read(16).hex()
        except FileNotFoundError:
            return changed, None

    def get(
        self,
        run_id: str,
        case_id: str,
        repetition: int,
        *,
        artifact_case_digest: str,
    ) -> _Record:
        path = self._path(run_id, case_id, repetition)
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            return self.record_type(
                run_id=run_id,
                case_id=case_id,
                repetition=repetition,
                artifact_case_digest=artifact_case_digest,
            )
        record = self.record_type.model_validate_json(content)
        if (
            record.artifact_case_digest != artifact_case_digest
            or (record.run_id, record.case_id, record.repetition)
            != (run_id, case_id, repetition)
        ):
            raise ReviewConflict("review overlay is bound to another Artifact case")
        if any(item.revision != i for i, item in enumerate(record.decisions, 1)):
            raise ReviewConflict("invalid review history")
        return record

    def append(
        self,
        *,
        run_id: str,
        case_id: str,
        repetition: int,
        artifact_case_digest: str,
        verdict: _Verdict,
        source: CaseReviewSource,
        reviewer: str,
        note: str = "",
        model: str | None = None,
        prompt_digest: str | None = None,
    ) -> _Record:
        path = self._path(run_id, case_id, repetition)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Provider calls happen before this short cross-process critical section.
        with review_lock(path):
            record = self.get(
                run_id, case_id, repetition, artifact_case_digest=artifact_case_digest
            )
            if source == CaseReviewSource.LLM:
                if record.latest_human is not None:
                    raise ReviewConflict(
                        f"a human {self.human_label} already exists"
                    )
                if record.latest is not None:
                    # Two proposals may have been computed concurrently.
                    return record
            decision = self.decision_type(
                revision=len(record.decisions) + 1,
                verdict=verdict,
                source=source,
                reviewer=reviewer.strip() or "local-reviewer",
                note=note.strip(),
                created_at=datetime.now(UTC),
                model=model,
                prompt_digest=prompt_digest,
            )
            updated = record.model_copy(update={"decisions": [*record.decisions, decision]})
            atomic_write_json(path, updated.model_dump(mode="json"))
            # Directory timestamps alone can coincide on fast writes. Each
            # publisher replaces a tiny hint without locking other repetitions.
            try:
                atomic_write_bytes(path.parent / ".revision", uuid4().bytes)
            except OSError:
                # The decision is durable. Keep the timestamp as a fallback.
                logging.getLogger(__name__).warning("review progress hint unavailable")
            return updated


class CaseReviewStore(_ReviewStore[CaseReviewRecord, CaseReviewVerdict]):
    """Small append-only review ledger separate from immutable run files."""

    record_type = CaseReviewRecord
    decision_type = CaseReviewDecision
    human_label = "adjudication"


class AnswerSupportReviewStore(_ReviewStore[AnswerSupportReviewRecord, AnswerSupportVerdict]):
    """Append-only support-review ledger kept apart from answer correctness."""

    record_type = AnswerSupportReviewRecord
    decision_type = AnswerSupportReviewDecision
    human_label = "support adjudication"


def _can_request_semantic_review(case: RunArtifactCaseV2, *, support: bool) -> bool:
    """Share model eligibility between the batch queue and the review UI."""
    if support:
        return support_unavailable_reason(case) is None
    if not can_review_answer(case):
        return False
    return (
        case.gold_answer.kind in {BenchmarkAnswerKindV2.TEXT, BenchmarkAnswerKindV2.FORMULA}
        and case.answer_judgment.status == ArtifactAnswerStatus.NEEDS_REVIEW
    )


class _Outcome(TypedDict):
    reviewable: bool
    unavailable_reason: SupportUnavailable | None
    semantic_reviewable: bool
    effective_verdict: str
    effective_source: str
    review_revision: int | None


def _outcome(
    case: RunArtifactCaseV2,
    record: CaseReviewRecord | AnswerSupportReviewRecord,
) -> _Outcome:
    correctness = isinstance(record, CaseReviewRecord)
    reason: SupportUnavailable | None
    if correctness:
        reason = None if can_review_answer(case) else "answer_unavailable"
    else:
        reason = support_unavailable_reason(case)
    reviewable = reason is None
    decision = (record.latest_human or record.latest) if reviewable else None
    if decision:
        return _Outcome(
            reviewable=True,
            unavailable_reason=None,
            semantic_reviewable=False,
            effective_verdict=decision.verdict.value,
            effective_source=decision.source.value,
            review_revision=decision.revision,
        )
    verdict = "not_reviewed"
    if correctness:
        verdict = (
            case.answer_judgment.value or case.answer_judgment.status.value
            if reviewable else "unavailable"
        )
    return _Outcome(
        reviewable=reviewable,
        unavailable_reason=reason,
        semantic_reviewable=reviewable and (
            not correctness or _can_request_semantic_review(case, support=False)
        ),
        effective_verdict=verdict,
        effective_source="rule" if correctness else "none",
        review_revision=None,
    )


def case_review_overlay_api_view(
    *,
    run_id: str,
    case: RunArtifactCaseV2,
    case_reviews: CaseReviewStore,
    answer_support_reviews: AnswerSupportReviewStore,
) -> dict[str, object]:
    """Project mutable review ledgers beside one immutable Artifact Case.

    The digest-bound stores remain the authority for post-run decisions.  This
    function only reads them and deliberately keeps the overlay outside the
    Artifact presentation contract, so retrieving a review can never rewrite
    or reinterpret the persisted evaluation result.
    """

    # Terminal progress is committed after the last decision. Reading
    # progress first prevents a stale ledger from appearing beside it.
    correctness_status = case_reviews.review_run_status(run_id)
    support_status = answer_support_reviews.review_run_status(run_id)
    correctness_review = case_reviews.get(
        run_id,
        case.case_id,
        case.repetition,
        artifact_case_digest=case.case_digest,
    )
    support_review = answer_support_reviews.get(
        run_id,
        case.case_id,
        case.repetition,
        artifact_case_digest=case.case_digest,
    )
    return {
        "schema_version": "case-review-overlay/3",
        "run_id": run_id,
        "case_id": case.case_id,
        "repetition": case.repetition,
        "artifact_case_digest": case.case_digest,
        "answer_correctness": {
            **_outcome(case, correctness_review),
            "rule_judgment": case.answer_judgment.model_dump(mode="json"),
            "review": correctness_review.api_view(),
            "batch_status": correctness_status.api_view(),
        },
        "answer_support": {
            **_outcome(case, support_review),
            "review": support_review.api_view(),
            "batch_status": support_status.api_view(),
        },
    }


def run_review_summary_api_view(
    *,
    run_id: str,
    cases: list[RunArtifactCaseV2],
    case_reviews: CaseReviewStore,
    answer_support_reviews: AnswerSupportReviewStore,
) -> dict[str, object]:
    """Derive effective review outcomes without mutating research artifacts.

    Correctness precedence is human, then LLM, then the persisted rule result.
    Support remains a separate axis and has no invented rule fallback.
    Loading each ledger with the Artifact Case digest also makes stale overlays
    fail closed instead of being projected onto different evidence.
    """

    # Do not label a snapshot completed if a worker finished mid-scan.
    correctness_status = case_reviews.review_run_status(run_id)
    support_status = answer_support_reviews.review_run_status(run_id)
    correctness_cases: list[dict[str, object]] = []
    support_cases: list[dict[str, object]] = []
    correctness_counts: dict[str, int] = {
        "correct": 0,
        "incorrect": 0,
        "needs_review": 0,
        "unavailable": 0,
    }

    for case in sorted(cases, key=lambda item: (item.repetition, item.case_id)):
        correctness = case_reviews.get(
            run_id,
            case.case_id,
            case.repetition,
            artifact_case_digest=case.case_digest,
        )
        support = answer_support_reviews.get(
            run_id, case.case_id, case.repetition, artifact_case_digest=case.case_digest
        )
        identity = {
            "case_id": case.case_id,
            "repetition": case.repetition,
            "artifact_case_digest": case.case_digest,
        }
        answer = _outcome(case, correctness)
        grounding = _outcome(case, support)
        correctness_counts[answer["effective_verdict"]] += 1
        correctness_cases.append({
            **identity, **answer,
            "rule_judgment": case.answer_judgment.model_dump(mode="json"),
        })
        support_cases.append({**identity, **grounding})

    return {
        "schema_version": "run-review-summary/3",
        "run_id": run_id,
        "raw_artifact_metrics_immutable": True,
        "correctness": {
            "counts": correctness_counts,
            "cases": correctness_cases,
            "batch_status": correctness_status.api_view(),
        },
        "answer_support": {
            **support_summary(
                (row["effective_verdict"], row["unavailable_reason"]) for row in support_cases
            ),
            "cases": support_cases,
            "batch_status": support_status.api_view(),
        },
    }


def _request_proposal(
    provider: StructuredProposalProvider,
    *,
    task: str,
    source: list[dict],
    prompt: str,
    verdicts: dict[str, _Verdict],
) -> tuple[_Verdict, str]:
    """Validate a bounded, structured response before appending either decision."""
    try:
        value = provider.propose(task=task, source=source, prompt=prompt, seed=0)
    except Exception as exc:
        # Provider messages can include credentials or text from the prompt.
        raise ModelResponseError("the semantic-review model did not complete") from exc
    if not isinstance(value, dict):
        raise ModelResponseError("semantic-review model returned an invalid response")
    proposed = value.get("verdict")
    if not isinstance(proposed, str) or proposed not in verdicts:
        raise ModelResponseError("semantic-review model returned an invalid verdict")
    reason = value.get("reason")
    if (
        not isinstance(reason, str)
        or len(reason) > 4000
        or not has_visible_text(reason)
        or any(0xD800 <= ord(char) <= 0xDFFF for char in reason)
    ):
        raise ModelResponseError("semantic-review model returned an invalid reason")
    return verdicts[proposed], reason.strip()


def answer_support_reviewer_digest() -> str:
    """Fingerprint the support-review implementation used by product views."""

    try:
        source = Path(__file__).read_bytes()
    except OSError:  # pragma: no cover - package source is present in production
        source = b"<source-unavailable>"
    return "sha256:" + hashlib.sha256(source).hexdigest()


ANSWER_SUPPORT_REVIEWER_DIGEST = answer_support_reviewer_digest()


class SemanticAnswerReviewer:
    """Configured LLM second-pass for non-deterministic text answers.

    It never replaces numeric, set, abstention, or deterministic-pass rules.
    The response is a proposal recorded in the same append-only ledger; an
    ``uncertain`` proposal keeps the Case in human-review state.
    """

    def __init__(
        self,
        store: CaseReviewStore,
        llm: LLMConfigurationService | None,
        *,
        timeout_seconds: float = 120.0,
    ) -> None:
        if (
            not isfinite(timeout_seconds)
            or timeout_seconds <= 0
            or timeout_seconds > 3600
        ):
            raise ValueError("semantic-review timeout must be between 0 and 3600 seconds")
        self.store = store
        self.llm = llm
        self.timeout_seconds = timeout_seconds

    def automatically_available(self) -> tuple[bool, str]:
        """Whether this host can safely start local automatic review.

        Remote providers remain an explicit per-user action because their use
        requires consent. Local requests are still bounded by the configured
        semantic-review timeout so cancellation and shutdown cannot wait on an
        unbounded provider call.
        """

        if self.llm is None:
            return False, "LLM review configuration is unavailable"
        try:
            from rag_eval.llm import LLMProviderKind, LLMStage

            provider, binding = self.llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
        except (OSError, ValueError):
            return False, "LLM review configuration is invalid"
        if not provider.enabled or not binding.enabled:
            return False, "the semantic-review model binding is disabled"
        if provider.kind != LLMProviderKind.OLLAMA:
            return False, "automatic semantic review uses only a local Ollama binding"
        if not (binding.model or provider.model).strip():
            return False, "the semantic-review model is not selected"
        return True, "local semantic review is available"

    def eligible(self, run_id: str, case: RunArtifactCaseV2) -> bool:
        """Return whether one Case still needs a first semantic proposal."""

        if not _can_request_semantic_review(case, support=False):
            return False
        record = self.store.get(
            run_id,
            case.case_id,
            case.repetition,
            artifact_case_digest=case.case_digest,
        )
        return not record.decisions

    def review(
        self,
        run_id: str,
        case: RunArtifactCaseV2,
        *,
        remote_consent: bool = False,
        batch_id: int | None = None,
    ) -> CaseReviewRecord:
        if not can_review_answer(case):
            raise SemanticReviewError("semantic review requires a complete, observed answer")
        if case.gold_answer.kind not in {
            BenchmarkAnswerKindV2.TEXT,
            BenchmarkAnswerKindV2.FORMULA,
        }:
            raise SemanticReviewError("semantic review is limited to text and formula answers")
        with self.store.reserve_proposal(run_id, case, batch_id=batch_id):
            return self._propose(run_id, case, remote_consent=remote_consent)

    def _propose(
        self, run_id: str, case: RunArtifactCaseV2, *, remote_consent: bool
    ) -> CaseReviewRecord:
        existing = self.store.get(
            run_id,
            case.case_id,
            case.repetition,
            artifact_case_digest=case.case_digest,
        )
        if existing.latest_human is not None:
            raise SemanticReviewError(
                "a human adjudication already exists; it remains the final verdict"
            )
        # The semantic second pass is idempotent.  A recorded LLM proposal is
        # auditable and should be reviewed by a human rather than silently
        # replaced by a second nondeterministic call.
        if any(decision.source == CaseReviewSource.LLM for decision in existing.decisions):
            return existing

        if case.answer_judgment.status != ArtifactAnswerStatus.NEEDS_REVIEW:
            raise SemanticReviewError(
                "the persisted Artifact already contains a final answer verdict"
            )
        if self.llm is None:
            raise SemanticReviewError("LLM review configuration is unavailable")

        from rag_eval.authoring.providers import (
            ConfiguredRemoteProvider,
            LocalOllamaProvider,
        )
        from rag_eval.llm import LLMProviderKind, LLMStage, _ollama_generate_endpoint

        provider_config, binding = self.llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
        if not provider_config.enabled or not binding.enabled:
            raise SemanticReviewError("the semantic-review model binding is disabled")
        model = (binding.model or provider_config.model).strip()
        if not model:
            raise SemanticReviewError("the semantic-review model is not selected")
        if provider_config.kind == LLMProviderKind.OLLAMA:
            provider = LocalOllamaProvider(
                endpoint=_ollama_generate_endpoint(provider_config.endpoint),
                model=model,
                provider_id=provider_config.provider_id,
                timeout_seconds=self.timeout_seconds,
            )
        elif provider_config.kind == LLMProviderKind.OPENAI_COMPATIBLE:
            if not remote_consent:
                raise SemanticReviewError("remote semantic review requires explicit consent")
            authorization = None
            if provider_config.api_key_ref is not None:
                # The secret itself remains server-side and is never returned.
                raise SemanticReviewError("remote semantic review is not enabled in this local product build")
            provider = ConfiguredRemoteProvider(
                endpoint=provider_config.endpoint,
                model=model,
                authorization=authorization,
                provider_id=provider_config.provider_id,
                timeout_seconds=self.timeout_seconds,
            )
        else:  # pragma: no cover - exhaustiveness guard for future providers
            raise SemanticReviewError("unsupported semantic-review provider")

        prompt = (
            "You are a strict answer-equivalence adjudicator. Return only one JSON object "
            "with keys verdict and reason. verdict must be exactly equivalent, "
            "not_equivalent, or uncertain. Decide whether the generated answer answers "
            "the question with the same meaning as the Gold answer. Do not infer missing "
            "facts and do not accept contradictory values. If wording, scope, negation, "
            "or formula equivalence is uncertain, return uncertain."
        )
        source = [
            {
                "question": case.question,
                "gold_answer": case.gold_answer.canonical,
                "accepted_answers": case.gold_answer.accepted_values,
                "answer_kind": case.gold_answer.kind.value,
                "generated_answer": (
                    case.adapter_result.trace.answer.content
                    if case.adapter_result is not None
                    else None
                ),
                "deterministic_reason": case.answer_judgment.reason,
            }
        ]
        verdict, reason = _request_proposal(
            provider,
            task="semantic_answer_adjudication",
            source=source,
            prompt=prompt,
            verdicts={
                "equivalent": CaseReviewVerdict.CORRECT,
                "not_equivalent": CaseReviewVerdict.INCORRECT,
                "uncertain": CaseReviewVerdict.NEEDS_REVIEW,
            },
        )
        digest_source = json.dumps(
            {"prompt": prompt, "source": source},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return self.store.append(
            run_id=run_id,
            case_id=case.case_id,
            repetition=case.repetition,
            artifact_case_digest=case.case_digest,
            verdict=verdict,
            source=CaseReviewSource.LLM,
            reviewer=provider_config.provider_id,
            note=reason,
            model=model,
            prompt_digest=hashlib.sha256(digest_source.encode("utf-8")).hexdigest(),
        )


class SemanticAnswerSupportReviewer:
    """LLM proposal for whether an answer is supported by final RAG context.

    This reviewer intentionally receives no Gold answer.  It judges only the
    relationship between the generated answer and the evidence actually given
    to the generator, which keeps correctness and hallucination independent.
    Human support decisions remain terminal in their own append-only ledger.
    """

    def __init__(
        self,
        store: AnswerSupportReviewStore,
        llm: LLMConfigurationService | None,
        *,
        timeout_seconds: float = 120.0,
    ) -> None:
        if (
            not isfinite(timeout_seconds)
            or timeout_seconds <= 0
            or timeout_seconds > 3600
        ):
            raise ValueError("semantic-review timeout must be between 0 and 3600 seconds")
        self.store = store
        self.llm = llm
        self.timeout_seconds = timeout_seconds

    def automatically_available(self) -> tuple[bool, str]:
        if self.llm is None:
            return False, "LLM review configuration is unavailable"
        try:
            from rag_eval.llm import LLMProviderKind, LLMStage

            provider, binding = self.llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
        except (OSError, ValueError):
            return False, "LLM review configuration is invalid"
        if not provider.enabled or not binding.enabled:
            return False, "the semantic-review model binding is disabled"
        if provider.kind != LLMProviderKind.OLLAMA:
            return False, "automatic semantic review uses only a local Ollama binding"
        if not (binding.model or provider.model).strip():
            return False, "the semantic-review model is not selected"
        return True, "local semantic review is available"

    def eligible(self, run_id: str, case: RunArtifactCaseV2) -> bool:
        if not _can_request_semantic_review(case, support=True):
            return False
        record = self.store.get(
            run_id,
            case.case_id,
            case.repetition,
            artifact_case_digest=case.case_digest,
        )
        return not record.decisions

    def review(
        self,
        run_id: str,
        case: RunArtifactCaseV2,
        *,
        remote_consent: bool = False,
        batch_id: int | None = None,
    ) -> AnswerSupportReviewRecord:
        if reason := support_unavailable_reason(case):
            raise SemanticReviewError(f"support review unavailable ({reason})")
        with self.store.reserve_proposal(run_id, case, batch_id=batch_id):
            return self._propose(run_id, case, remote_consent=remote_consent)

    def _propose(
        self, run_id: str, case: RunArtifactCaseV2, *, remote_consent: bool
    ) -> AnswerSupportReviewRecord:
        existing = self.store.get(
            run_id,
            case.case_id,
            case.repetition,
            artifact_case_digest=case.case_digest,
        )
        if existing.latest_human is not None:
            raise SemanticReviewError(
                "a human support adjudication already exists; it remains the final verdict"
            )
        if any(decision.source == CaseReviewSource.LLM for decision in existing.decisions):
            return existing
        if self.llm is None:
            raise SemanticReviewError("LLM review configuration is unavailable")

        from rag_eval.authoring.providers import (
            ConfiguredRemoteProvider,
            LocalOllamaProvider,
        )
        from rag_eval.llm import LLMProviderKind, LLMStage, _ollama_generate_endpoint

        provider_config, binding = self.llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
        if not provider_config.enabled or not binding.enabled:
            raise SemanticReviewError("the semantic-review model binding is disabled")
        model = (binding.model or provider_config.model).strip()
        if not model:
            raise SemanticReviewError("the semantic-review model is not selected")
        if provider_config.kind == LLMProviderKind.OLLAMA:
            provider = LocalOllamaProvider(
                endpoint=_ollama_generate_endpoint(provider_config.endpoint),
                model=model,
                provider_id=provider_config.provider_id,
                timeout_seconds=self.timeout_seconds,
            )
        elif provider_config.kind == LLMProviderKind.OPENAI_COMPATIBLE:
            if not remote_consent:
                raise SemanticReviewError("remote semantic review requires explicit consent")
            if provider_config.api_key_ref is not None:
                raise SemanticReviewError("remote semantic review is not enabled in this local product build")
            provider = ConfiguredRemoteProvider(
                endpoint=provider_config.endpoint,
                model=model,
                authorization=None,
                provider_id=provider_config.provider_id,
                timeout_seconds=self.timeout_seconds,
            )
        else:  # pragma: no cover - exhaustiveness guard for future providers
            raise SemanticReviewError("unsupported semantic-review provider")

        prompt = (
            "You are a strict evidence-support adjudicator. Return only one JSON object "
            "with keys verdict and reason. verdict must be exactly supported, unsupported, "
            "or uncertain. Judge whether every material factual claim in the generated answer "
            "is directly supported by the final retrieval context supplied to the generator. "
            "Do not use external knowledge or any Gold answer. A response may be incorrect "
            "relative to Gold yet supported by incomplete context; missing Gold evidence alone "
            "is not proof of hallucination. A refusal or statement of insufficient information "
            "is supported only when it faithfully describes the supplied context. Use uncertain "
            "when the context cannot establish the claim relationship."
        )
        source = [
            {
                "question": case.question,
                "generated_answer": case.adapter_result.trace.answer.content,
                "final_context": [
                    {
                        "rank": item.native_rank,
                        "native_chunk_id": item.native_chunk_id,
                        "content": item.content,
                    }
                    for item in sorted(
                        case.adapter_result.trace.final_context.items,
                        key=lambda item: item.native_rank,
                    )
                ],
            }
        ]
        verdict, reason = _request_proposal(
            provider,
            task="semantic_answer_support_adjudication",
            source=source,
            prompt=prompt,
            verdicts={
                "supported": AnswerSupportVerdict.SUPPORTED,
                "unsupported": AnswerSupportVerdict.UNSUPPORTED,
                "uncertain": AnswerSupportVerdict.NEEDS_REVIEW,
            },
        )
        digest_source = json.dumps(
            {"prompt": prompt, "source": source},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return self.store.append(
            run_id=run_id,
            case_id=case.case_id,
            repetition=case.repetition,
            artifact_case_digest=case.case_digest,
            verdict=verdict,
            source=CaseReviewSource.LLM,
            reviewer=provider_config.provider_id,
            note=reason,
            model=model,
            prompt_digest=hashlib.sha256(digest_source.encode("utf-8")).hexdigest(),
        )
