"""Structure-first targets, reviewable candidates, and formal release gates."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, RLock
from types import MappingProxyType
from typing import Any

from rag_eval.authoring.disclosure import disclosed_answers
from rag_eval.authoring.ledger import (
    ActorRole,
    AuthoringLedger,
    CaseRevision,
    GoldAnswer,
    GoldRevision,
    LifecycleState,
    ReviewDecision,
    TargetKind,
)
from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    ApprovedCase,
    AuthoringDataset,
    AuthoringDiscoveryJob,
    AuthoringGenerationJob,
    AuthoringQualityAssessmentJob,
    AuthoringState,
    BenchmarkTargetCandidate,
    CandidateEvidence,
    CandidateState,
    DiscoveryJobPhase,
    DiscoveryJobStatus,
    DiscoveryMethod,
    EvidenceRepresentabilityProfile,
    EvidenceRepresentabilityStatus,
    GateStatus,
    GenerationJobItem,
    GenerationJobItemState,
    GenerationJobStatus,
    QualityAssessmentJobItem,
    QualityGateResult,
    QuestionCandidate,
    ReviewRecord,
    RuntimeEvidenceCoverage,
)
from rag_eval.authoring.providers import (
    ConfiguredRemoteProvider,
    LocalOllamaProvider,
    ProposalProviderError,
    StructuredProposalProvider,
    provider_metadata,
)
from rag_eval.authoring.publication import PublicationPlan
from rag_eval.authoring.quality import (
    AUTHORING_QUALITY_POLICY_VERSION,
    REQUIRED_QUALITY_DIMENSIONS,
    AdmissionState,
    AlternativeEvidenceCandidate,
    AlternativeEvidenceScreening,
    AssessmentConfidence,
    AssessmentResult,
    AuditMethod,
    CandidateQualityAssessment,
    GoldCompletenessStatus,
    HumanQualityDecisionInput,
    QualityDimension,
    QualityFinding,
    QualityInputBinding,
    SuccessorPilotSelection,
    TargetAdmissionAssessment,
    canonical_digest,
)
from rag_eval.authoring.quality_batch import (
    EvidenceRelations,
    QualityBatch,
    QualityIndex,
    QualityInputVersions,
)
from rag_eval.authoring.storage import AuthoringWorkspaceStore
from rag_eval.llm import LLMConfigurationService, LLMStage
from rag_eval.storage.atomic import atomic_write_json


class AuthoringWorkflowError(ValueError):
    pass


class CandidateConflictError(AuthoringWorkflowError):
    """A caller attempted to mutate a candidate snapshot it did not read."""


class QualityInputsChanged(CandidateConflictError):
    """The subject or a comparison input changed during semantic review."""


class AuthoringJobConflictError(AuthoringWorkflowError):
    """A second request conflicts with one active durable authoring job."""


def _json_digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _stable_id(prefix: str, payload: object) -> str:
    return f"{prefix}-{_json_digest(payload)[:20]}"


def _matches_case(candidate: QuestionCandidate, case: CaseRevision) -> bool:
    """Only the matching prompt and scope may be used for model assessment."""
    draft = case.draft
    return (
        draft.question == candidate.question
        and draft.target_id == candidate.target_id
        and draft.language == candidate.language
        and draft.source_object_ids == tuple(candidate.source_object_ids)
    )


def _alternative_id(
    candidate: QuestionCandidate, binding: QualityInputBinding, object_id: str
) -> str:
    # Approval appends lifecycle revisions, so pin the reviewed content here.
    return _stable_id(
        "alternative",
        {
            "candidate_id": candidate.candidate_id,
            "candidate_version": candidate.version,
            "canonical_object_id": object_id,
            "question": binding.question_revision_digest,
            "answer": binding.answer_revision_digest,
            "semantics": binding.gold_semantics_digest,
        },
    )


def _json_lines(items: Iterable[dict[str, Any]]) -> str:
    return "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for item in items
    )


def _normalize(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold()


def _normalize_answer_value(value: str) -> str:
    """Match the deterministic answer scorer's text normalization."""

    return re.sub(
        r"\s+", " ", unicodedata.normalize("NFKC", value).strip().casefold()
    )


def _has_strong_normalized_answer_containment(
    normalized_record: str, normalized_answers: set[str]
) -> bool:
    """Reject incidental short fragments while retaining whole-answer witnesses."""

    return any(
        answer
        and (
            answer in normalized_record
            or (
                normalized_record in answer
                and len(normalized_record) >= 4
                and len(normalized_record) / len(answer) >= 0.85
            )
        )
        for answer in normalized_answers
    )


def _clean_accepted_values(
    canonical_answer: object, accepted_values: list[object]
) -> list[object]:
    """Keep only distinct, non-empty answer variants.

    Non-string provider values are deliberately retained so Pydantic can reject
    the malformed contract instead of silently coercing semantic content.
    """

    canonical_values = (
        canonical_answer if isinstance(canonical_answer, list) else [canonical_answer]
    )
    canonical_keys = {
        _normalize_answer_value(value)
        for value in canonical_values
        if isinstance(value, str) and _normalize_answer_value(value)
    }
    seen = set(canonical_keys)
    cleaned: list[object] = []
    for raw_value in accepted_values:
        if not isinstance(raw_value, str):
            cleaned.append(raw_value)
            continue
        value = raw_value.strip()
        key = _normalize_answer_value(value)
        if not key or key in seen:
            continue
        seen.add(key)
        cleaned.append(value)
    return cleaned


def _tokens(value: str) -> set[str]:
    return {
        item.casefold()
        for item in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{1,}|\d+(?:\.\d+)?|[\u4e00-\u9fff]{2,8}", value)
    }


def _semantic_terms(value: str) -> tuple[str, ...]:
    """Deterministic terms for lexical/BM25 candidate discovery.

    Chinese bigrams make matching less dependent on the regex chunk boundary;
    these are candidate-recall signals only and never prove evidence.
    """

    normalized = unicodedata.normalize("NFKC", value).casefold()
    terms = re.findall(r"[a-z][a-z0-9_.-]*|\d+(?:\.\d+)?", normalized)
    for sequence in re.findall(r"[\u4e00-\u9fff]+", normalized):
        if len(sequence) <= 12:
            terms.append(sequence)
        terms.extend(
            sequence[index : index + 2]
            for index in range(max(0, len(sequence) - 1))
        )
    return tuple(term for term in terms if term)


def _bm25_scores(
    query_terms: tuple[str, ...], documents: dict[str, tuple[str, ...]]
) -> dict[str, float]:
    """Return stable, max-normalized BM25 scores for candidate ranking."""

    if not query_terms or not documents:
        return {}
    document_count = len(documents)
    average_length = sum(len(terms) for terms in documents.values()) / max(
        1, document_count
    )
    document_frequency: Counter[str] = Counter()
    for terms in documents.values():
        document_frequency.update(set(terms))
    query = set(query_terms)
    raw_scores: dict[str, float] = {}
    k1 = 1.2
    b = 0.75
    for object_id, terms in documents.items():
        frequencies = Counter(terms)
        length_normalizer = k1 * (
            1 - b + b * len(terms) / max(1.0, average_length)
        )
        score = 0.0
        for term in query:
            frequency = frequencies.get(term, 0)
            if not frequency:
                continue
            frequency_in_documents = document_frequency[term]
            inverse_frequency = math.log(
                1
                + (document_count - frequency_in_documents + 0.5)
                / (frequency_in_documents + 0.5)
            )
            score += inverse_frequency * (
                frequency * (k1 + 1) / (frequency + length_normalizer)
            )
        if score > 0:
            raw_scores[object_id] = score
    maximum = max(raw_scores.values(), default=0.0)
    if maximum <= 0:
        return {}
    return {
        object_id: score / maximum
        for object_id, score in raw_scores.items()
    }


def _normalize_duplicate_question(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = normalized.translate(
        str.maketrans({"？": "?", "！": "!", "：": ":", "，": ",", "。": "."})
    )
    return re.sub(r"\s+", "", normalized)


_RULE_TARGET_BODY_KINDS = frozenset({"paragraph", "list_item"})
_TOC_ENTRY_PATTERN = re.compile(
    r"^\s*(?:\d+(?:\.\d+){0,5}|附录\s*[A-ZＡ-Ｚ](?:\.\d+)*)\s+.{1,100}\s+(?:\d+|[IVXLCDM]+)\s*$",
    re.IGNORECASE,
)
_VERSION_AUTHORITY_PATTERN = re.compile(
    r"(?:版本|version)\s*[:：]?\s*[vV]?\d+(?:\.\d+)+|"
    r"(?:批准|发布|编制|作者|author)\s*(?:人|机构|单位|日期)?\s*[:：]\s*[^，。；;]{2,40}",
    re.I,
)
_PLACEHOLDER_VALUES = frozenset(
    {"-", "--", "—", "/", "n/a", "na", "null", "none", "无", "暂无", "待定", "同上", "见上"}
)
_MAX_HUMAN_ALTERNATIVE_CANDIDATES = 8
_SELF_REFERENCE_ONLY_PATTERN = re.compile(
    r"^(?:详?见|参见|请见)\s*(?:图|表|章节?|附录)\s*[A-Za-z0-9一二三四五六七八九十.-]+\s*[。.]?$",
    re.IGNORECASE,
)


def _eligible_rule_body_block(record: dict[str, Any]) -> bool:
    """Keep deterministic questions on prose, not headings, captions, or TOC rows."""

    if record.get("object_type") != "block":
        return False
    if record.get("block_kind") not in _RULE_TARGET_BODY_KINDS:
        return False
    text = str(record.get("canonical_value") or "").strip()
    return bool(text) and not _TOC_ENTRY_PATTERN.fullmatch(text)


@dataclass(frozen=True)
class _QualityInput:
    """One pair of ledger revisions for a single assessment."""

    case: CaseRevision
    gold: GoldRevision
    capability: str
    binding: QualityInputBinding
    failed_gates: frozenset[str]


class AuthoringWorkflow:
    """Mutable authoring state machine.  Gold appears only after a review record."""

    def __init__(
        self,
        store: AuthoringWorkspaceStore,
        *,
        llm_configuration: LLMConfigurationService | None = None,
        secret_store: Any | None = None,
    ) -> None:
        self.store = store
        self.ledger = AuthoringLedger(store)
        self.llm_configuration = llm_configuration
        self.secret_store = secret_store
        self._generation_job_locks_guard = Lock()
        self._generation_job_locks: dict[str, RLock] = {}

    def _generation_job_lock(self, job_id: str) -> RLock:
        """Serialize duplicate worker dispatches for one durable job only."""

        with self._generation_job_locks_guard:
            return self._generation_job_locks.setdefault(job_id, RLock())

    @staticmethod
    def _require_expected_candidate_version(
        candidate: QuestionCandidate, expected_candidate_version: int | None
    ) -> None:
        # Direct in-process integrations predating the HTTP CAS contract may
        # omit the value.  Public mutation requests always require it at the
        # request-model boundary; when supplied, the domain check is atomic
        # with the subsequent write under the dataset writer reservation.
        if expected_candidate_version is None:
            return
        if candidate.version != expected_candidate_version:
            raise CandidateConflictError(
                "candidate changed since it was loaded "
                f"(expected version {expected_candidate_version}, current version {candidate.version})"
            )

    def discover_targets(
        self,
        dataset: AuthoringDataset,
        *,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        seed: int = 0,
        remote_consent: bool = False,
        timeout_seconds: float = 60.0,
    ) -> list[BenchmarkTargetCandidate]:
        """Discover targets synchronously for the legacy API surface.

        New product clients use a persisted discovery job instead.  Retaining
        this method keeps existing integrations compatible and preserves the
        normal provider timeout for a direct HTTP request.
        """

        if timeout_seconds <= 0 or timeout_seconds > 3600:
            raise AuthoringWorkflowError(
                "target discovery timeout must be between 0 and 3600 seconds"
            )
        return self._discover_targets(
            dataset,
            provider=provider,
            seed=seed,
            remote_consent=remote_consent,
            ollama_timeout_seconds=timeout_seconds,
        )

    def _discover_targets(
        self,
        dataset: AuthoringDataset,
        *,
        provider: DiscoveryMethod,
        seed: int,
        remote_consent: bool,
        ollama_timeout_seconds: float,
        on_progress: Callable[[DiscoveryJobPhase, str, dict[str, int]], None] | None = None,
    ) -> list[BenchmarkTargetCandidate]:
        self._require_analyzed(dataset)
        records = self._records(dataset.authoring_dataset_id)
        if on_progress is not None:
            on_progress(
                DiscoveryJobPhase.BUILDING_RULE_TARGETS,
                "正在根据文档结构识别可出题位置。",
                {"total_source_records": len(records)},
            )
        targets = self._rule_targets(dataset, records)
        rule_target_count = len({target.target_id for target in targets})
        provider_flags: list[str] = []
        if provider == DiscoveryMethod.OLLAMA:
            # Rules inspect the entire canonical document and do not depend on
            # the optional model call. Commit that complete deterministic
            # result before waiting for Ollama so authors can begin from it
            # instead of being blocked by a slow advisory suggestion.
            rule_unique = {target.target_id: target for target in targets}
            rule_targets = self._assess_target_snapshot(
                dataset,
                sorted(rule_unique.values(), key=lambda item: item.target_id),
                records,
            )
            self._commit_targets(dataset, rule_targets)
            model_source_records = min(
                28, sum(record.get("status") == "supported" for record in records)
            )
            if on_progress is not None:
                on_progress(
                    DiscoveryJobPhase.AWAITING_MODEL,
                    "规则目标已生成，正在等待本地模型补充结构化建议。",
                    {
                        "total_source_records": len(records),
                        "model_source_records": model_source_records,
                        "rule_target_count": rule_target_count,
                    },
                )
            try:
                targets.extend(
                    self._ollama_targets(
                        dataset,
                        records,
                        seed=seed,
                        timeout_seconds=ollama_timeout_seconds,
                    )
                )
            except ProposalProviderError as exc:
                if not exc.allows_local_fallback:
                    raise
                provider_flags.extend(["local_model_unavailable_rule_fallback", exc.code])
            except AuthoringWorkflowError as exc:
                # Target discovery is proposal-only. A malformed model target
                # list must not make an otherwise usable DOCX workspace fail;
                # preserve the deterministic targets and limit automatic
                # generation to the safe direct-evidence subset instead.
                if not str(exc).startswith("target proposal"):
                    raise
                provider_flags.append("invalid_local_model_target_contract")
            except Exception as exc:
                # Discovery is advisory.  A local model integration can also
                # fail outside its provider wrapper (for example while
                # normalizing a malformed streamed response).  The document
                # already has deterministic, source-grounded rule targets, so
                # never turn that recoverable proposal failure into a 500 or
                # leave the authoring screen disconnected.  Keep an explicit
                # flag on the resulting targets for operational diagnosis.
                provider_flags.append(
                    f"local_model_discovery_failed_rule_fallback:{exc.__class__.__name__}"
                )
        elif provider == DiscoveryMethod.REMOTE:
            if not remote_consent:
                raise AuthoringWorkflowError("remote generation requires explicit UI consent")
            targets.extend(
                self._remote_targets(
                    dataset,
                    records,
                    seed=seed,
                    timeout_seconds=ollama_timeout_seconds,
                )
            )
        elif provider not in {DiscoveryMethod.RULE, DiscoveryMethod.MANUAL}:
            raise AuthoringWorkflowError(f"unsupported discovery provider: {provider}")
        unique = {target.target_id: target for target in targets}
        normalized = [
            target.model_copy(update={"flags": sorted(set(target.flags + provider_flags))})
            for target in sorted(unique.values(), key=lambda item: item.target_id)
        ]
        normalized = self._assess_target_snapshot(dataset, normalized, records)
        if on_progress is not None:
            on_progress(
                DiscoveryJobPhase.SAVING_RESULTS,
                "模型响应已收到，正在保存全部题目目标。",
                {
                    "total_source_records": len(records),
                    "rule_target_count": rule_target_count,
                    "target_count": len(normalized),
                },
            )
        return self._commit_targets(dataset, normalized)

    @contextmanager
    def _editing(self, dataset: AuthoringDataset) -> Iterator[AuthoringDataset]:
        """Recheck the current document inside its writer reservation."""
        with self.store.mutation(dataset.authoring_dataset_id):
            current = self.store.get(dataset.authoring_dataset_id)
            self._require_editable(current)
            self._require_analyzed(current)
            if (current.source.sha256, current.canonical_digest) != (
                dataset.source.sha256, dataset.canonical_digest
            ):
                raise CandidateConflictError("the analyzed source has changed")
            yield current

    def _commit_targets(
        self, dataset: AuthoringDataset, incoming: list[BenchmarkTargetCandidate]
    ) -> list[BenchmarkTargetCandidate]:
        with self._editing(dataset) as current:
            merged = self._merge_discovered_targets(current, incoming)
            self._save_target_snapshot(current, merged)
            return merged

    def _merge_discovered_targets(
        self,
        dataset: AuthoringDataset,
        discovered: list[BenchmarkTargetCandidate],
    ) -> list[BenchmarkTargetCandidate]:
        """Preserve proposal provenance and append-only assessments across discovery runs."""

        current = self.list_targets(dataset)
        merged = {item.target_id: item for item in current}
        if len(merged) != len(current):
            raise CandidateConflictError("the target snapshot contains duplicate IDs")
        for target in discovered:
            previous = merged.get(target.target_id)
            if previous is None:
                merged[target.target_id] = target
                continue
            if previous.target_revision_digest != target.target_revision_digest:
                raise CandidateConflictError(f"target revision conflict for {target.target_id}")
            merged[target.target_id] = previous.model_copy(
                update={
                    "flags": sorted(set(previous.flags + target.flags)),
                    "admission_assessments": previous.admission_assessments
                    or target.admission_assessments,
                }
            )
        return [merged[key] for key in sorted(merged)]

    def _save_target_snapshot(
        self, dataset: AuthoringDataset, targets: list[BenchmarkTargetCandidate]
    ) -> None:
        """Atomically expose a source-consistent target snapshot to the UI."""

        atomic_write_json(
            self.store.target_path(dataset.authoring_dataset_id),
            {
                "source_sha256": dataset.source.sha256,
                "canonical_digest": dataset.canonical_digest,
                "targets": [item.model_dump(mode="json") for item in targets],
            },
        )
        self._advance_state(dataset, AuthoringState.TARGETS_READY)

    def list_targets(self, dataset: AuthoringDataset) -> list[BenchmarkTargetCandidate]:
        path = self.store.target_path(dataset.authoring_dataset_id)
        if not path.is_file():
            return []
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("source_sha256") != dataset.source.sha256 or payload.get("canonical_digest") != dataset.canonical_digest:
            raise AuthoringWorkflowError("target discovery was created against a different frozen source")
        return [BenchmarkTargetCandidate.model_validate(value) for value in payload.get("targets", [])]

    def migrate_and_reassess_targets(
        self, dataset: AuthoringDataset
    ) -> tuple[list[BenchmarkTargetCandidate], dict[str, int]]:
        """Explicitly upgrade legacy target snapshots and assess them atomically.

        Historical snapshots predate primary/context roles and therefore have
        neither a revision digest nor an admission assessment.  Generation
        must not guess past that boundary.  This operation derives the
        narrowest deterministic roles it can, validates and assesses the full
        snapshot in memory, and performs one atomic replacement only after
        every target validates.
        """

        self._require_analyzed(dataset)
        original = self.list_targets(dataset)
        identifiers = [item.target_id for item in original]
        if len(identifiers) != len(set(identifiers)):
            raise AuthoringWorkflowError(
                "target snapshot contains duplicate IDs and cannot be reassessed safely"
            )
        records = self._records(dataset.authoring_dataset_id)
        known = {str(item["object_id"]): item for item in records}
        prepared: list[BenchmarkTargetCandidate] = []
        migrated_count = 0
        reassessed_count = 0
        for target in original:
            if (
                target.source_sha256 != dataset.source.sha256
                or target.canonical_digest != dataset.canonical_digest
            ):
                raise AuthoringWorkflowError(
                    f"target {target.target_id} belongs to a different frozen source"
                )
            current = target
            if target.target_revision_digest is None:
                primary, context = self._legacy_target_roles(target, known)
                revision_payload = {
                    "target_id": target.target_id,
                    "source_sha256": target.source_sha256,
                    "canonical_digest": target.canonical_digest,
                    "capability": target.capability,
                    "primary_object_ids": sorted(set(primary)),
                    "context_object_ids": sorted(set(context)),
                    "retrieval_route": target.retrieval_route,
                    "discovery_method": target.discovery_method.value,
                    "policy_version": AUTHORING_QUALITY_POLICY_VERSION,
                }
                current = BenchmarkTargetCandidate(
                    **target.model_dump(
                        exclude={
                            "primary_object_ids",
                            "context_object_ids",
                            "source_object_ids",
                            "flags",
                            "target_revision_digest",
                            "admission_assessments",
                        },
                        mode="python",
                    ),
                    source_object_ids=sorted(set(primary + context)),
                    primary_object_ids=sorted(set(primary)),
                    context_object_ids=sorted(set(context)),
                    target_revision_digest=canonical_digest(revision_payload),
                    admission_assessments=[],
                    flags=sorted(
                        set(target.flags + ["legacy_admission_metadata_migrated"])
                    ),
                )
                migrated_count += 1
            if not current.admission_assessments:
                reassessed_count += 1
            prepared.append(current)

        assessed = self._assess_target_snapshot(dataset, prepared, records)
        # A final round trip proves the entire replacement is schema-valid
        # before the authoritative file is touched.
        validated = [
            BenchmarkTargetCandidate.model_validate(item.model_dump(mode="json"))
            for item in assessed
        ]
        if migrated_count or reassessed_count:
            with self._editing(dataset) as current:
                if self.list_targets(current) != original:
                    raise CandidateConflictError("target snapshot changed during reassessment")
                self._save_target_snapshot(current, validated)
        counts = Counter(item.admission_state.value for item in validated)
        return validated, {
            "target_count": len(validated),
            "migrated_count": migrated_count,
            "reassessed_count": reassessed_count,
            "admitted_count": counts[AdmissionState.ADMITTED.value],
            "pending_count": counts[AdmissionState.PENDING.value],
            "rejected_count": counts[AdmissionState.REJECTED.value],
        }

    def _legacy_target_roles(
        self,
        target: BenchmarkTargetCandidate,
        records: dict[str, dict[str, Any]],
    ) -> tuple[list[str], list[str]]:
        """Infer only unambiguous legacy table roles; leave ambiguity to policy."""

        source_ids = sorted(set(target.source_object_ids))
        if target.capability != "table_lookup" or len(source_ids) == 1:
            return source_ids, []
        source_cells = [
            records[item]
            for item in source_ids
            if item in records and records[item].get("object_type") == "logical_cell"
        ]
        table_cells: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records.values():
            if record.get("object_type") == "logical_cell" and record.get("table_id"):
                table_cells[str(record["table_id"])].append(record)
        data_cells: list[dict[str, Any]] = []
        for cell in source_cells:
            siblings = table_cells.get(str(cell.get("table_id") or ""), [])
            if not siblings:
                continue
            min_row = min(self._cell_position(item)[0] for item in siblings)
            min_column = min(self._cell_position(item)[1] for item in siblings)
            max_column = max(self._cell_position(item)[1] for item in siblings)
            row, column = self._cell_position(cell)
            if row > min_row and (max_column == min_column or column > min_column):
                data_cells.append(cell)
        if len(data_cells) == 1:
            primary = [str(data_cells[0]["object_id"])]
            return primary, [item for item in source_ids if item not in primary]
        # Ambiguous legacy evidence is deliberately not guessed.  Treating all
        # cited objects as primary makes the structural policy reject or flag
        # it, after which an author can create a corrected target revision.
        return source_ids, []

    def target_preview(self, dataset: AuthoringDataset, target_id: str) -> dict[str, Any]:
        """Return a small, user-facing projection of a frozen authoring target.

        Target artifacts intentionally contain canonical IDs and discovery metadata.
        Those are useful to the workflow, but do not tell an author what source
        material a proposed question would use.  This projection exposes only the
        text and human-readable table context required for review; it never
        modifies the target or canonical record.
        """

        self._require_analyzed(dataset)
        target = self._target(dataset, target_id)
        records = {
            str(record["object_id"]): record
            for record in self._records(dataset.authoring_dataset_id)
        }

        def preview(object_ids: list[str]) -> list[dict[str, Any]]:
            values: list[dict[str, Any]] = []
            for object_id in object_ids:
                record = records.get(object_id)
                if record is None:
                    # A stale target must not be silently shown as a valid
                    # proposal against a different canonical document.
                    raise AuthoringWorkflowError("target cites an unknown canonical object")
                logical_record = records.get(str(record.get("logical_cell_id") or "")) or {}
                attributes = record.get("attributes") or {}
                logical_attributes = logical_record.get("attributes") or {}
                header_path = (
                    record.get("effective_header_path")
                    or attributes.get("effective_header_path")
                    or logical_record.get("effective_header_path")
                    or logical_attributes.get("effective_header_path")
                    or []
                )
                table: dict[str, Any] | None = None
                if record.get("object_type") in {"cell", "logical_cell"}:
                    row, column = self._cell_position(record)
                    table = {
                        "row": row,
                        "column": column,
                        "header_path": [str(item) for item in header_path if str(item).strip()],
                    }
                values.append(
                    {
                        "object_type": str(record.get("object_type", "source")),
                        "text": str(record.get("canonical_value") or record.get("witness") or ""),
                        "table": table,
                    }
                )
            return values

        primary_ids = target.primary_object_ids or target.source_object_ids
        context_ids = target.context_object_ids or self._table_context_ids(
            records, primary_ids
        )
        return {
            "target_id": target.target_id,
            "source": preview(primary_ids),
            "context": preview(context_ids),
            "distractors": preview(target.distractor_object_ids),
        }

    def create_target(
        self,
        dataset: AuthoringDataset,
        *,
        capability: str,
        source_object_ids: list[str],
        retrieval_route: list[str],
        primary_object_ids: list[str] | None = None,
        context_object_ids: list[str] | None = None,
        distractor_object_ids: list[str] | None = None,
        rationale: str = "manual reviewer target",
    ) -> BenchmarkTargetCandidate:
        """Add one reviewer-authored, source-frozen target without inventing truth."""

        self._require_analyzed(dataset)
        if not capability.strip() or not source_object_ids or not retrieval_route:
            raise AuthoringWorkflowError(
                "manual target requires capability, source objects, and retrieval route"
            )
        primary = primary_object_ids if primary_object_ids is not None else source_object_ids
        context = context_object_ids or []
        if not primary:
            raise AuthoringWorkflowError("manual target requires at least one primary object")
        if sorted(set(primary + context)) != sorted(set(source_object_ids)):
            raise AuthoringWorkflowError(
                "manual target source objects must equal primary/context union"
            )
        records = {
            str(record["object_id"]): record
            for record in self._records(dataset.authoring_dataset_id)
        }
        cited = set(source_object_ids) | set(distractor_object_ids or [])
        unknown = sorted(cited.difference(records))
        if unknown:
            raise AuthoringWorkflowError("manual target cites an unknown canonical object")
        target = self._target_value(
            dataset,
            digest=self._canonical_digest(dataset),
            capability=capability.strip(),
            source_ids=source_object_ids,
            route=retrieval_route,
            distractors=distractor_object_ids,
            confidence=1.0,
            rationale=rationale.strip(),
            method=DiscoveryMethod.MANUAL,
            primary_ids=primary,
            context_ids=context,
        )
        target = self._assess_target_snapshot(dataset, [target], list(records.values()))[0]
        snapshot = self._commit_targets(dataset, [target])
        return next(item for item in snapshot if item.target_id == target.target_id)

    def create_question(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        question: str,
        editor: str,
        language: str = "zh-CN",
        method: DiscoveryMethod = DiscoveryMethod.MANUAL,
        provider_metadata_value: dict[str, Any] | None = None,
        candidate_id: str | None = None,
        citations: list[str] | None = None,
    ) -> QuestionCandidate:
        """Commit the cited question and its first Case revision together."""
        with self._editing(dataset) as current, self.store.decision(dataset.authoring_dataset_id):
            target = self._require_generation_eligible_target(current, target_id)
            if not question.strip():
                raise AuthoringWorkflowError("question cannot be empty")
            candidate_identifier = candidate_id or f"candidate-{uuid.uuid4().hex}"
            candidate_path = self.store.candidate_path(
                current.authoring_dataset_id, candidate_identifier
            )
            if candidate_path.is_file():
                existing = self.get_candidate(current, candidate_identifier)
                if existing.target_id != target.target_id:
                    raise AuthoringWorkflowError(
                        "deterministic candidate ID belongs to a different target"
                    )
                self._check_candidate_revisions(current, existing)
                return existing
            primary = target.primary_object_ids or target.source_object_ids
            references = primary if citations is None else citations
            if not references or not set(references).issubset(primary):
                raise AuthoringWorkflowError("question must cite its current target")
            candidate = QuestionCandidate(
                candidate_id=candidate_identifier,
                target_id=target.target_id,
                question=question.strip(),
                language=language,
                source_sha256=current.source.sha256,
                canonical_digest=self._canonical_digest(current),
                source_object_ids=references,
                generation_method=method,
                provider_metadata=provider_metadata_value or {},
            )
            self._save_candidate(current, candidate)
            self._create_ledger_case(current, candidate, editor.strip())
            self._advance_state(current, AuthoringState.CANDIDATES_READY)
            return candidate

    def generate_question(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        seed: int = 0,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        remote_consent: bool = False,
        timeout_seconds: float = 60.0,
        candidate_id: str | None = None,
    ) -> QuestionCandidate:
        """Generate one structured question only after canonical source freeze.

        This is deliberately independent from answer/evidence resolution.  If
        the local proposal model is unavailable, a limited source-grounded
        rule fallback can still create a clearly reviewable draft for simple
        direct-evidence targets.  It never approves or freezes the result.
        """

        with self._editing(dataset) as current:
            target = self._require_generation_eligible_target(current, target_id)
        records = {
            str(record["object_id"]): record
            for record in self._records(dataset.authoring_dataset_id)
        }
        primary_ids = target.primary_object_ids or target.source_object_ids
        source_ids = list(
            dict.fromkeys(
                primary_ids
                + target.context_object_ids
                + self._table_context_ids(records, primary_ids)
            )
        )
        source = self._source_subset(dataset, source_ids)
        prompt = (
            "Create exactly one Chinese RAG benchmark question grounded only in the supplied source objects. "
            "Return JSON {question, source_object_ids}. Do not include object IDs, file names, titles as cues, "
            "or an answer. The question must require retrieval; do not use a fixed template. "
            "For tables, SOURCE may include visible header context. Cite only one or more of these target "
            f"source IDs: {json.dumps(primary_ids, ensure_ascii=False)}."
        )
        try:
            value, metadata, method = self._proposal(
                task="question_generation",
                source=source,
                prompt=prompt,
                seed=seed,
                provider=provider,
                remote_consent=remote_consent,
                timeout_seconds=timeout_seconds,
            )
            citations = value.get("source_object_ids")
            question = value.get("question")
            if not isinstance(question, str) or not question.strip():
                raise AuthoringWorkflowError("question proposal is missing a question")
            if (
                not isinstance(citations, list)
                or not citations
                or not all(isinstance(item, str) for item in citations)
            ):
                raise AuthoringWorkflowError("question proposal must cite canonical object IDs")
            if not set(citations).issubset(set(primary_ids)):
                raise AuthoringWorkflowError("question proposal cites objects outside its frozen target")
        except ProposalProviderError as exc:
            if provider != DiscoveryMethod.OLLAMA or not exc.allows_local_fallback:
                raise
            question, citations = self._rule_question_proposal(target, records)
            metadata = {
                "provider": "canonical-rule-fallback",
                "reason": "local_model_unavailable",
                "task": "question_generation",
                **exc.diagnostics(),
            }
            method = DiscoveryMethod.RULE
        except AuthoringWorkflowError as exc:
            # A local model may answer but still violate the small proposal
            # contract (for example omit citations).  For a direct, already
            # eligible target we can safely discard that output and use the
            # deterministic source-grounded draft instead.  Do not apply this
            # recovery to other providers or to semantic/gate failures.
            if provider != DiscoveryMethod.OLLAMA or not str(exc).startswith("question proposal"):
                raise
            question, citations = self._rule_question_proposal(target, records)
            metadata = {
                "provider": "canonical-rule-fallback",
                "reason": "invalid_local_model_question_contract",
                "task": "question_generation",
            }
            method = DiscoveryMethod.RULE
        return self.create_question(
            dataset,
            target_id=target_id,
            question=question,
            editor=f"generator:{method.value}",
            method=method,
            provider_metadata_value=metadata,
            candidate_id=candidate_id,
            citations=citations,
        )

    def generate_question_and_answer(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        seed: int = 0,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        remote_consent: bool = False,
        timeout_seconds: float = 60.0,
        candidate_id: str | None = None,
    ) -> QuestionCandidate:
        """Create one reviewable question, answer, and evidence proposal.

        The browser receives one complete proposal.  Internally the question
        and answer are generated in two constrained passes: the question pass
        cannot see an answer, and the answer pass sees only the frozen source
        and that resulting question.  This preserves the no-answer-leakage
        check while removing an unnecessary user-facing two-step workflow.
        Neither pass approves Gold; ``resolve_answer_evidence`` still runs the
        validation gates and leaves the candidate pending human review.
        """

        candidate = self.generate_question(
            dataset,
            target_id=target_id,
            seed=seed,
            provider=provider,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
            candidate_id=candidate_id,
        )
        return self.generate_answer_evidence(
            dataset,
            candidate_id=candidate.candidate_id,
            seed=seed,
            provider=provider,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
        )

    def resolve_answer_evidence(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        resolution: AnswerEvidenceCandidate,
        editor: str,
        expected_candidate_version: int | None = None,
    ) -> QuestionCandidate:
        """CAS-update one candidate with a source-grounded answer/evidence proposal."""

        with self.store.decision(dataset.authoring_dataset_id):
            return self._resolve_answer_evidence_locked(
                dataset,
                editor=editor.strip(),
                candidate_id=candidate_id,
                resolution=resolution,
                expected_candidate_version=expected_candidate_version,
            )

    def _resolve_answer_evidence_locked(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        resolution: AnswerEvidenceCandidate,
        editor: str,
        expected_candidate_version: int | None,
    ) -> QuestionCandidate:
        """Attach a separately supplied/manual source-grounded answer/evidence pass."""

        dataset = self.store.get(dataset.authoring_dataset_id)
        self._require_editable(dataset)
        candidate = self.get_candidate(dataset, candidate_id)
        self._require_expected_candidate_version(candidate, expected_candidate_version)
        self._require_generation_eligible_target(dataset, candidate.target_id)
        self._check_candidate_revisions(dataset, candidate)
        if candidate.state in {CandidateState.APPROVED, CandidateState.REJECTED}:
            raise AuthoringWorkflowError("reviewed candidates cannot be re-resolved")
        cleaned_values = _clean_accepted_values(
            resolution.canonical_answer, list(resolution.accepted_values)
        )
        if cleaned_values != resolution.accepted_values:
            resolution = resolution.model_copy(
                update={"accepted_values": cleaned_values}
            )
        self._validate_resolution(dataset, resolution)
        prior = candidate.answer_evidence
        if (
            prior is not None
            and self.ledger.gold_payload_from_candidate(resolution)
            == self.ledger.gold_payload_from_candidate(prior)
        ):
            # Repeating the same answer does not transfer authorship or provenance.
            resolution = prior
        resolved = candidate.model_copy(
            update={
                "version": candidate.version + 1,
                "answer_evidence": resolution,
                "state": CandidateState.ANSWER_RESOLVED,
                "gates": [],
            }
        )
        gates = self._run_gates(dataset, resolved)
        new_state = CandidateState.BLOCKED if any(gate.status == GateStatus.FAIL for gate in gates) else CandidateState.REVIEW_REQUIRED
        resolved = resolved.model_copy(update={"state": new_state, "gates": gates})
        # The append-only ledger is the formal authority.  Validate/commit its
        # transition before replacing the mutable candidate projection so a
        # rejected ledger transition cannot resurrect candidate content.
        self._record_ledger_resolution(dataset, resolved, editor)
        self._save_candidate(dataset, resolved)
        self.assess_candidate_structurally(
            dataset, candidate_id=resolved.candidate_id
        )
        self._advance_state(dataset, AuthoringState.REVIEW_REQUIRED if new_state == CandidateState.REVIEW_REQUIRED else AuthoringState.BLOCKED)
        return resolved

    def generate_answer_evidence(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        seed: int = 0,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        remote_consent: bool = False,
        timeout_seconds: float = 60.0,
        expected_candidate_version: int | None = None,
    ) -> QuestionCandidate:
        """Run the answer/evidence proposal independently from question generation.

        The prompt gets only the frozen canonical source subset and the already
        stored question.  It receives neither a scenario answer nor any output
        from a question generator beyond the question itself.
        """

        with self._editing(dataset) as current:
            candidate = self.get_candidate(current, candidate_id)
            self._require_expected_candidate_version(candidate, expected_candidate_version)
            if candidate.state in {CandidateState.APPROVED, CandidateState.REJECTED}:
                raise CandidateConflictError("reviewed candidates cannot be re-resolved")
            target = self._require_generation_eligible_target(current, candidate.target_id)
        source_ids = sorted(set(target.source_object_ids + target.distractor_object_ids))
        source = self._source_subset(dataset, source_ids)
        prompt = (
            "Resolve the following RAG question using only SOURCE JSON. Return JSON "
            "{answer_kind,canonical_answer,accepted_values,evidence:[{source_object_id,required_group,near_miss_object_ids}],dependency_graph}. "
            "accepted_values may contain only genuine answer variants: omit empty values, "
            "do not repeat canonical_answer after Unicode/case/whitespace normalization, "
            "and do not repeat equivalent accepted values. Collect every eligible source "
            "object present in SOURCE JSON that independently supports the same answer as an "
            "MSES alternative by "
            "emitting one evidence entry per object with the same required_group (objects in "
            "one required_group are OR alternatives; different required_group values are AND "
            "requirements). Include only semantically equivalent supporting sources as positive "
            "evidence; put approximate or near-miss objects in near_miss_object_ids and never "
            "treat conflicting evidence as positive. "
            "Cite actual source_object_id values. If the source cannot answer, use answer_kind=abstain with "
            "negative_scope_object_ids and negative_rationale. Do not invent facts.\nQUESTION:\n"
            + candidate.question
        )
        try:
            value, metadata, method = self._proposal(
                task="answer_evidence_resolution",
                source=source,
                prompt=prompt,
                seed=seed,
                provider=provider,
                remote_consent=remote_consent,
                timeout_seconds=timeout_seconds,
            )
            try:
                value, normalizations = self._normalize_answer_evidence_proposal(value)
                if normalizations:
                    metadata = {
                        **metadata,
                        "contract_normalizations": normalizations,
                    }
                resolution = AnswerEvidenceCandidate.model_validate(
                    value | {"resolution_method": method, "provider_metadata": metadata}
                )
            except ValueError as exc:
                raise AuthoringWorkflowError(f"answer/evidence proposal has invalid schema: {exc}") from exc
        except ProposalProviderError as exc:
            if provider != DiscoveryMethod.OLLAMA or not exc.allows_local_fallback:
                raise
            resolution = self._rule_answer_evidence_proposal(dataset, candidate, target, failure=exc)
        except AuthoringWorkflowError as exc:
            # Provider-shaped output is never treated as Gold merely because
            # it was syntactically close.  For a simple direct target, discard
            # the malformed local response and rebuild from the frozen
            # Canonical value.  Complex target types still fail closed in the
            # rule helper below.
            if provider != DiscoveryMethod.OLLAMA or not str(exc).startswith(
                "answer/evidence proposal has invalid schema"
            ):
                raise
            resolution = self._rule_answer_evidence_proposal(
                dataset,
                candidate,
                target,
                fallback_reason="invalid_local_model_answer_contract",
            )
        return self.resolve_answer_evidence(
            dataset,
            editor=f"generator:{resolution.resolution_method.value}",
            candidate_id=candidate_id,
            resolution=resolution,
            expected_candidate_version=(
                candidate.version
                if expected_candidate_version is None
                else expected_candidate_version
            ),
        )

    @staticmethod
    def _normalize_answer_evidence_proposal(
        value: dict[str, Any],
    ) -> tuple[dict[str, Any], list[str]]:
        """Convert known provider spelling variants into the formal contract.

        Providers are allowed to help propose content, but they do not define
        the Authoring schema.  In particular, some models use ``canonical``
        to mean a free-text answer and emit a dependency adjacency map rather
        than the contract's ordered list.  These shape-only conversions retain
        every model value; semantic checks (known evidence, negative scope,
        Gold eligibility, and gates) still fail closed below.
        """

        normalized = dict(value)
        changes: list[str] = []

        raw_kind = normalized.get("answer_kind")
        if isinstance(raw_kind, str):
            key = raw_kind.strip().casefold().replace("-", "_").replace(" ", "_")
            aliases = {
                "canonical": "text",
                "string": "text",
                "free_text": "text",
                "plain_text": "text",
                "number": "numeric",
                "decimal": "numeric",
                "list": "set",
                "array": "set",
            }
            answer_kind = aliases.get(key, key)
            if answer_kind != raw_kind:
                normalized["answer_kind"] = answer_kind
                changes.append(f"answer_kind:{raw_kind}->{answer_kind}")

        accepted_values = normalized.get("accepted_values")
        if accepted_values is None:
            normalized["accepted_values"] = []
            changes.append("accepted_values:null->[]")
        elif isinstance(accepted_values, str):
            normalized["accepted_values"] = [accepted_values]
            changes.append("accepted_values:string->list")

        accepted_values = normalized.get("accepted_values")
        if isinstance(accepted_values, list):
            cleaned_values = _clean_accepted_values(
                normalized.get("canonical_answer"), accepted_values
            )
            if cleaned_values != accepted_values:
                normalized["accepted_values"] = cleaned_values
                changes.append("accepted_values:removed-empty-or-normalized-duplicate")

        evidence = normalized.get("evidence")
        if isinstance(evidence, dict):
            normalized["evidence"] = [evidence]
            changes.append("evidence:object->list")

        graph = normalized.get("dependency_graph")
        if graph is None:
            normalized["dependency_graph"] = []
            changes.append("dependency_graph:null->[]")
        elif isinstance(graph, dict):
            if isinstance(graph.get("edges"), list):
                normalized["dependency_graph"] = graph["edges"]
                changes.append("dependency_graph:edges-object->list")
            elif {"from", "to"}.issubset(graph) or "depends_on" in graph:
                normalized["dependency_graph"] = [graph]
                changes.append("dependency_graph:edge-object->list")
            else:
                rows: list[dict[str, Any]] = []
                for node_id, raw_node in sorted(graph.items(), key=lambda item: str(item[0])):
                    if isinstance(raw_node, dict):
                        rows.append({"node_id": str(node_id), **raw_node})
                    else:
                        rows.append({"node_id": str(node_id), "description": str(raw_node)})
                normalized["dependency_graph"] = rows
                changes.append("dependency_graph:adjacency-object->list")

        return normalized, changes

    def get_candidate(self, dataset: AuthoringDataset, candidate_id: str) -> QuestionCandidate:
        candidate = self.store.load_model(self.store.candidate_path(dataset.authoring_dataset_id, candidate_id), QuestionCandidate)
        self._validate_candidate_source(dataset, candidate)
        return candidate

    def list_candidates(self, dataset: AuthoringDataset) -> list[QuestionCandidate]:
        root = self.store.workspace(dataset.authoring_dataset_id) / "candidates"
        values = [self.store.load_model(path, QuestionCandidate) for path in sorted(root.glob("*.json"))]
        for value in values:
            self._validate_candidate_source(dataset, value)
        return values

    def select_successor_pilot_targets(
        self,
        dataset: AuthoringDataset,
        *,
        prose_quota: int = 12,
        table_quota: int = 12,
    ) -> SuccessorPilotSelection:
        """Select a reproducible 12/12 pilot without manufacturing quota fill."""

        if prose_quota < 1 or table_quota < 1:
            raise AuthoringWorkflowError("pilot quotas must be positive")
        admitted = [item for item in self.list_targets(dataset) if item.generation_eligible]

        def stable(values: list[BenchmarkTargetCandidate]) -> list[BenchmarkTargetCandidate]:
            return sorted(
                values,
                key=lambda item: (
                    hashlib.sha256(
                        f"{item.target_id}\0{AUTHORING_QUALITY_POLICY_VERSION}".encode()
                    ).hexdigest(),
                    item.target_id,
                ),
            )

        table = stable([item for item in admitted if item.capability == "table_lookup"])
        prose = stable([item for item in admitted if item.capability != "table_lookup"])
        return SuccessorPilotSelection(
            requested_prose=prose_quota,
            requested_table=table_quota,
            admitted_prose_census=len(prose),
            admitted_table_census=len(table),
            prose_target_ids=tuple(item.target_id for item in prose[:prose_quota]),
            table_target_ids=tuple(item.target_id for item in table[:table_quota]),
        )

    def list_quality_assessments(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str | None = None,
    ) -> list[CandidateQualityAssessment]:
        values = [
            self.store.load_model(path, CandidateQualityAssessment)
            for path in sorted(
                self.store.quality_assessments_root(dataset.authoring_dataset_id).glob("*.json")
            )
        ]
        filtered = [
            item
            for item in values
            if candidate_id is None or item.candidate_id == candidate_id
        ]
        return sorted(filtered, key=lambda item: (item.created_at, item.assessment_id))

    def quality_job_results(
        self, dataset: AuthoringDataset, job_id: str
    ) -> list[tuple[CandidateQualityAssessment, bool]]:
        """Read the exact successful receipts with one current revision index."""
        dataset_id = dataset.authoring_dataset_id
        with self.store.mutation(dataset_id):
            dataset = self.store.get(dataset_id)
            job = self.get_quality_assessment_job(dataset, job_id=job_id)
            results = []
            for item in job.items:
                if item.state != GenerationJobItemState.SUCCEEDED:
                    continue
                if not item.assessment_id:
                    raise AuthoringWorkflowError("successful item is missing its assessment")
                record = self.store.load_model(
                    self.store.quality_assessment_path(dataset_id, item.assessment_id),
                    CandidateQualityAssessment,
                )
                if (
                    record.assessment_id != item.assessment_id
                    or record.candidate_id != item.candidate_id
                ):
                    raise AuthoringWorkflowError("assessment does not match its job item")
                results.append(record)
            if not results:
                return []
            index = self._quality_index(
                dataset,
                [self.get_candidate(dataset, row.candidate_id) for row in results],
            )
            return [
                (row, self.quality_assessment_is_stale(dataset, row, index=index))
                for row in results
            ]

    def quality_assessment_is_stale(
        self,
        dataset: AuthoringDataset,
        assessment: CandidateQualityAssessment,
        *,
        index: QualityIndex | None = None,
    ) -> bool:
        """Derive staleness without mutating append-only assessment history."""

        try:
            candidate = (
                self.get_candidate(dataset, assessment.candidate_id)
                if index is None else index.candidates[assessment.candidate_id]
            )
            if candidate.version != assessment.candidate_version:
                return True
            current = self._quality_input(
                dataset, candidate,
                human_review=assessment.audit_method == AuditMethod.HUMAN_VERIFIED,
                index=index,
            )
        except (FileNotFoundError, AuthoringWorkflowError):
            return True
        return (
            current.binding != assessment.binding
            or (assessment.assessment_result != AssessmentResult.FAIL and bool(current.failed_gates))
            or any(
                item.alternative_id
                != _alternative_id(candidate, current.binding, item.canonical_object_id)
                for item in assessment.alternative_candidates
            )
        )

    def _save_quality_assessment(
        self, dataset: AuthoringDataset, assessment: CandidateQualityAssessment
    ) -> CandidateQualityAssessment:
        path = self.store.quality_assessment_path(
            dataset.authoring_dataset_id, assessment.assessment_id
        )
        if path.is_file():
            existing = self.store.load_model(path, CandidateQualityAssessment)
            if existing != assessment:
                raise AuthoringWorkflowError("quality assessment ID collision")
            return existing
        self.store.save_model(path, assessment)
        return assessment

    def _quality_input(
        self,
        dataset: AuthoringDataset,
        candidate: QuestionCandidate,
        *,
        human_review: bool = False,
        index: QualityIndex | None = None,
    ) -> _QualityInput:
        self._validate_candidate_source(dataset, candidate)
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        if index is None:
            case = self.ledger.current_case(dataset.authoring_dataset_id, case_id)
            gold = self.ledger.current_gold_for_case(dataset.authoring_dataset_id, case_id)
        else:
            case = index.cases[case_id]
            gold = index.gold.for_case(case_id)
        # An independent revision can be confirmed only by a human after
        # approval. Its immutable proposal is then just the origin of the Case.
        formal = human_review and candidate.state == CandidateState.APPROVED
        if formal:
            if (
                case.lifecycle not in {LifecycleState.APPROVED, LifecycleState.FROZEN}
                or gold.lifecycle != LifecycleState.APPROVED
                or gold.case_revision_id != case.case_revision_id
            ):
                raise CandidateConflictError("current Case or Gold is not an approved pair")
            target = self._require_generation_eligible_target(dataset, case.draft.target_id)
        else:
            if (
                candidate.answer_evidence is None
                or not _matches_case(candidate, case)
                or gold.payload != self.ledger.gold_payload_from_candidate(candidate.answer_evidence)
            ):
                raise CandidateConflictError(
                    "candidate differs from the current Case or Gold. Edit and review again"
                )
            if index is None:
                target = self._require_generation_eligible_target(dataset, candidate.target_id)
            elif candidate.target_id in index.targets:
                target = self._eligible_target(index.targets[candidate.target_id])
            else:
                raise AuthoringWorkflowError("unknown target ID")
        if target.target_revision_digest is None:
            raise AuthoringWorkflowError("legacy target has no quality-bound revision")
        question = {
            "question": case.draft.question,
            "language": case.draft.language,
            "capability": target.capability,
            "target_id": case.draft.target_id,
            "source_object_ids": list(case.draft.source_object_ids),
        }
        answer = gold.payload.answer.model_dump(mode="json")
        semantics = gold.payload.model_dump(mode="json")
        semantics.pop("answer", None)
        binding = QualityInputBinding.build(
            case_revision_id=case.case_revision_id,
            gold_revision_id=gold.gold_revision_id,
            question=question,
            answer=answer,
            gold_semantics=semantics,
            target_revision_digest=target.target_revision_digest,
            canonical_document_digest=(
                dataset.canonical_contract_digest or self._canonical_digest(dataset)
            ),
        )
        return _QualityInput(
            case=case,
            gold=gold,
            capability=target.capability,
            binding=binding,
            failed_gates=self._failed_gate_ids(
                case.draft.question, gold.payload.answer, () if formal else candidate.gates
            ),
        )

    @staticmethod
    def _quality_result(findings: tuple[QualityFinding, ...]) -> AssessmentResult:
        judgments = {item.judgment for item in findings}
        if AssessmentResult.FAIL in judgments:
            return AssessmentResult.FAIL
        if AssessmentResult.REVIEW in judgments:
            return AssessmentResult.REVIEW
        if AssessmentResult.WARN in judgments:
            return AssessmentResult.WARN
        return AssessmentResult.PASS

    @staticmethod
    def _quality_confidence(
        findings: tuple[QualityFinding, ...],
    ) -> AssessmentConfidence:
        if any(item.confidence == AssessmentConfidence.LOW for item in findings):
            return AssessmentConfidence.LOW
        if any(item.confidence == AssessmentConfidence.MEDIUM for item in findings):
            return AssessmentConfidence.MEDIUM
        return AssessmentConfidence.HIGH

    def _deterministic_duplicate_status(
        self,
        dataset: AuthoringDataset,
        candidate: QuestionCandidate,
    ) -> tuple[AssessmentResult, str]:
        all_peers = [
            item
            for item in self.list_candidates(dataset)
            if item.candidate_id != candidate.candidate_id
        ]
        # A blocked/rejected attempt may be regenerated for the same frozen
        # target.  Across different targets, however, the same question with a
        # different answer is precisely the ambiguity the duplicate gate must
        # prevent, so terminal peers remain authoritative duplicate evidence.
        duplicate_peers = [
            item
            for item in all_peers
            if item.target_id != candidate.target_id
            or item.state not in {CandidateState.REJECTED, CandidateState.BLOCKED}
        ]
        exact = [
            item.candidate_id
            for item in duplicate_peers
            if item.question == candidate.question
        ]
        if exact:
            return (
                AssessmentResult.FAIL,
                "EXACT_DUPLICATE with active candidate(s): " + ", ".join(sorted(exact)),
            )
        normalized_question = _normalize_duplicate_question(candidate.question)
        normalized = [
            item.candidate_id
            for item in duplicate_peers
            if _normalize_duplicate_question(item.question) == normalized_question
        ]
        if normalized:
            return (
                AssessmentResult.FAIL,
                "NORMALIZED_DUPLICATE with active candidate(s): "
                + ", ".join(sorted(normalized)),
            )
        return (
            AssessmentResult.REVIEW,
            "no exact or normalized duplicate; SEMANTIC_DUPLICATE requires intent + expected answer + evidence capability review",
        )

    def discover_alternative_evidence(
        self, dataset: AuthoringDataset, *, candidate_id: str
    ) -> tuple[AlternativeEvidenceCandidate, ...]:
        """Find recall-oriented review candidates without claiming completeness.

        Text similarity and Canonical structure only nominate objects for human
        review.  None of these signals, including exact witness equality, is a
        semantic completeness decision by itself.
        """

        candidate = self.get_candidate(dataset, candidate_id)
        current = self._quality_input(dataset, candidate, human_review=True)
        return self._alternative_evidence(dataset, candidate, current)

    def _alternative_evidence(
        self,
        dataset: AuthoringDataset,
        candidate: QuestionCandidate,
        current: _QualityInput,
        *,
        batch: QualityBatch | None = None,
    ) -> tuple[AlternativeEvidenceCandidate, ...]:
        gold = current.gold
        answer = gold.payload.answer
        if answer.kind == "abstain" or answer.canonical in (None, "", ()):
            return ()
        answers = (
            answer.canonical
            if isinstance(answer.canonical, tuple)
            else [answer.canonical]
        )
        normalized_answers = {
            _normalize(str(item)) for item in answers if str(item).strip()
        }
        answer_semantic_terms = set().union(
            *(_semantic_terms(str(item)) for item in answers)
        )
        semantic_query = " ".join(
            [current.case.draft.question, *(str(item) for item in answers)]
        )
        answer_tokens = set().union(*(_tokens(str(item)) for item in answers))
        registered = {
            item.canonical_object_id for item in gold.payload.evidence
        }
        records = (
            self._records(dataset.authoring_dataset_id) if batch is None else batch.records.values()
        )
        registered_records = {
            str(item["object_id"]): item
            for item in records
            if str(item["object_id"]) in registered
        }
        registered_normalized_witnesses = {
            _normalize(
                str(item.get("canonical_value") or item.get("witness") or "")
            )
            for item in registered_records.values()
            if str(item.get("canonical_value") or item.get("witness") or "").strip()
        }
        registered_sections = {
            str((item.get("structural_locator") or {}).get("section_id") or "")
            for item in registered_records.values()
        }
        registered_tables = {
            str(item.get("table_id") or "") for item in registered_records.values()
        }
        registered_blocks = {
            (
                str((item.get("structural_locator") or {}).get("section_id") or ""),
                int((item.get("structural_locator") or {}).get("body_ordinal")),
            )
            for item in registered_records.values()
            if item.get("object_type") == "block"
            and isinstance(
                (item.get("structural_locator") or {}).get("body_ordinal"), int
            )
        }

        def cell_interval(
            record: dict[str, Any], axis: str
        ) -> tuple[int, int] | None:
            locator = record.get("structural_locator") or {}
            start = record.get(f"logical_{axis}_start", locator.get(axis))
            end = record.get(f"logical_{axis}_end", start)
            if not isinstance(start, int) or not isinstance(end, int):
                return None
            return (min(start, end), max(start, end))

        def intervals_overlap(
            first: tuple[int, int] | None,
            second: tuple[int, int] | None,
        ) -> bool:
            return bool(
                first is not None
                and second is not None
                and first[0] <= second[1]
                and second[0] <= first[1]
            )

        eligible_records = [
            record
            for record in records
            if str(record["object_id"]) not in registered
            and record.get("status") == "supported"
            and record.get("gold_evidence_eligible") is not False
            and not (
                record.get("object_type") == "block"
                and not _eligible_rule_body_block(record)
            )
            and str(
                record.get("canonical_value") or record.get("witness") or ""
            ).strip()
            and _normalize(
                str(record.get("canonical_value") or record.get("witness") or "")
            )
            not in _PLACEHOLDER_VALUES
        ]
        terms_by_object = {
            str(record["object_id"]): _semantic_terms(
                str(record.get("canonical_value") or record.get("witness") or "")
            )
            for record in eligible_records
        }
        bm25 = _bm25_scores(_semantic_terms(semantic_query), terms_by_object)
        relations = self._canonical_relations(dataset) if batch is None else batch.relations
        relation_neighbours = relations.neighbours(registered)

        registered_cells = [
            record
            for record in registered_records.values()
            if record.get("object_type") == "logical_cell"
        ]
        alternatives: list[AlternativeEvidenceCandidate] = []
        for record in eligible_records:
            object_id = str(record["object_id"])
            text = str(record.get("canonical_value") or record.get("witness") or "").strip()
            normalized = _normalize(text)
            exact = normalized in registered_normalized_witnesses
            methods: set[str] = set()
            score = 0.0
            semantic_match = False
            if exact:
                methods.add("normalized_witness_exact")
                score = 1.0
                semantic_match = True
            elif _has_strong_normalized_answer_containment(
                normalized, normalized_answers
            ):
                methods.add("normalized_answer_containment")
                score = max(score, 0.86)
                semantic_match = True
            tokens = _tokens(text)
            overlap = len(tokens & answer_tokens) / len(tokens | answer_tokens) if tokens and answer_tokens else 0.0
            if overlap >= 0.5:
                methods.add("lexical_overlap")
                score = max(score, min(0.85, overlap))
                semantic_match = True
            bm25_score = bm25.get(object_id, 0.0)
            candidate_semantic_terms = set(terms_by_object.get(object_id, ()))
            answer_term_recall = (
                len(candidate_semantic_terms & answer_semantic_terms)
                / len(answer_semantic_terms)
                if answer_semantic_terms
                else 0.0
            )
            # BM25 is normalized against the entire document, so a high score
            # alone often means only "best of many weak matches".  Require
            # meaningful answer-term recall before asking a human to review it.
            if bm25_score >= 0.55 and answer_term_recall >= 0.35:
                methods.add("bm25")
                score = max(score, 0.5 + 0.25 * bm25_score)
                semantic_match = True

            section = str((record.get("structural_locator") or {}).get("section_id") or "")
            table = str(record.get("table_id") or "")
            body_ordinal = (record.get("structural_locator") or {}).get(
                "body_ordinal"
            )
            if (
                record.get("object_type") == "block"
                and isinstance(body_ordinal, int)
                and any(
                    section == registered_section
                    and abs(body_ordinal - registered_ordinal) == 1
                    for registered_section, registered_ordinal in registered_blocks
                )
            ):
                methods.add("adjacent_paragraph")
                score = max(score, 0.65)

            for relation_type in sorted(relation_neighbours.get(object_id, ())):
                methods.add(f"canonical_relation:{relation_type}")
                score = max(score, 0.62)

            if record.get("object_type") == "logical_cell" and table:
                candidate_row = cell_interval(record, "row")
                candidate_column = cell_interval(record, "column")
                candidate_headers = set(record.get("effective_header_ids") or ())
                for registered_cell in registered_cells:
                    if str(registered_cell.get("table_id") or "") != table:
                        continue
                    if intervals_overlap(
                        candidate_row, cell_interval(registered_cell, "row")
                    ):
                        methods.add("same_table_row")
                        score = max(score, 0.64)
                    if intervals_overlap(
                        candidate_column,
                        cell_interval(registered_cell, "column"),
                    ):
                        methods.add("same_table_column")
                        score = max(score, 0.58)
                    registered_headers = set(
                        registered_cell.get("effective_header_ids") or ()
                    )
                    if (
                        object_id in registered_headers
                        or str(registered_cell["object_id"]) in candidate_headers
                        or candidate_headers.intersection(registered_headers)
                    ):
                        methods.add("effective_header_context")
                        score = max(score, 0.6)
            if section and section in registered_sections and methods:
                methods.add("same_section")
                score = min(1.0, score + 0.03)
            if table and table in registered_tables and methods:
                methods.add("same_table")
                score = min(1.0, score + 0.05)
            # Structural proximity explains and ranks a semantically plausible
            # witness; it must not nominate every neighbouring table cell as an
            # independently reviewable answer source.
            if not semantic_match or score < 0.5:
                continue
            alternatives.append(
                AlternativeEvidenceCandidate(
                    alternative_id=_alternative_id(candidate, current.binding, object_id),
                    canonical_object_id=object_id,
                    discovery_methods=tuple(sorted(methods)),
                    score=score,
                    rationale="candidate discovered from " + ", ".join(sorted(methods)),
                    exact_normalized_witness=exact,
                )
            )
        return tuple(
            sorted(
                alternatives,
                key=lambda item: (-item.score, item.canonical_object_id),
            )[:_MAX_HUMAN_ALTERNATIVE_CANDIDATES]
        )

    def assess_candidate_structurally(
        self, dataset: AuthoringDataset, *, candidate_id: str
    ) -> CandidateQualityAssessment:
        candidate = self.get_candidate(dataset, candidate_id)
        if candidate.answer_evidence is None:
            raise AuthoringWorkflowError("candidate has no answer/evidence resolution")
        current = self._quality_input(dataset, candidate)
        alternatives = self._alternative_evidence(dataset, candidate, current)
        failed_gates = current.failed_gates
        duplicate_result, duplicate_reason = self._deterministic_duplicate_status(
            dataset, candidate
        )
        representability = next(
            (item for item in candidate.gates if item.gate_id == "export_representability"),
            None,
        )
        failed_gate_dimensions: dict[QualityDimension, set[str]] = {
            QualityDimension.QUESTION_EVIDENCE_DEPENDENCY: {
                "source_evidence_digest_match",
                "title_file_object_id_leakage",
                "answer_leakage",
                "single_block_shortcut",
            },
            QualityDimension.CAPABILITY_QUESTION_TYPE: {
                "negative_absence",
                "single_block_shortcut",
                "multi_hop_removal",
            },
            QualityDimension.ANSWER_CORRECTNESS: {"negative_absence"},
            QualityDimension.EVIDENCE_SUPPORT: {
                "source_evidence_digest_match",
                "locator_witness_round_trip",
                "target_primary_evidence_alignment",
            },
            QualityDimension.EVIDENCE_LOGIC_REPRESENTABILITY: {
                "export_representability",
            },
        }
        mapped_failed_gates = set().union(*failed_gate_dimensions.values())
        unmapped_failed_gates = failed_gates.difference(mapped_failed_gates)
        if unmapped_failed_gates:
            failed_gate_dimensions[
                QualityDimension.EVIDENCE_LOGIC_REPRESENTABILITY
            ].update(unmapped_failed_gates)
        findings: list[QualityFinding] = []
        for dimension in REQUIRED_QUALITY_DIMENSIONS:
            judgment = AssessmentResult.REVIEW
            reason = "semantic quality requires independent human verification"
            confidence = AssessmentConfidence.MEDIUM
            dimension_failures = failed_gates.intersection(
                failed_gate_dimensions.get(dimension, set())
            )
            if dimension == QualityDimension.DUPLICATE_STATUS:
                judgment = duplicate_result
                reason = duplicate_reason
                confidence = AssessmentConfidence.HIGH
            elif dimension_failures:
                judgment = AssessmentResult.FAIL
                reason = "candidate failed structural gates: " + ", ".join(
                    sorted(dimension_failures)
                )
                confidence = AssessmentConfidence.HIGH
            elif dimension == QualityDimension.EVIDENCE_LOGIC_REPRESENTABILITY and representability is not None:
                judgment = (
                    AssessmentResult.PASS
                    if representability.status == GateStatus.PASS
                    else AssessmentResult.FAIL
                )
                reason = representability.message
                confidence = AssessmentConfidence.HIGH
            elif dimension == QualityDimension.GOLD_COMPLETENESS:
                judgment = AssessmentResult.REVIEW
                reason = (
                    f"{len(alternatives)} alternative evidence candidate(s) require review"
                    if alternatives
                    else "no alternative evidence was found; this does not prove completeness"
                )
            findings.append(
                QualityFinding(
                    dimension=dimension,
                    judgment=judgment,
                    reason=reason,
                    confidence=confidence,
                    needs_human_review=judgment in {AssessmentResult.WARN, AssessmentResult.REVIEW},
                    audit_method=AuditMethod.AUTOMATED_STRUCTURAL,
                )
            )
        findings_tuple = tuple(findings)
        assessment_result = self._quality_result(findings_tuple)
        assessment = CandidateQualityAssessment(
            quality_schema_version="1.1",
            assessment_id=f"quality-assessment-{uuid.uuid4().hex}",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            question_type=current.capability,
            binding=current.binding,
            assessment_result=assessment_result,
            overall_reason="deterministic structure is necessary but semantic admission remains human-owned",
            confidence=self._quality_confidence(findings_tuple),
            needs_human_review=assessment_result in {
                AssessmentResult.WARN,
                AssessmentResult.REVIEW,
            },
            findings=findings_tuple,
            gold_completeness=(
                GoldCompletenessStatus.LIKELY_INCOMPLETE
                if alternatives
                else GoldCompletenessStatus.NO_ALTERNATIVE_FOUND
            ),
            alternative_candidates=alternatives,
            audit_method=AuditMethod.AUTOMATED_STRUCTURAL,
            assessor_identity="candidate-quality-policy",
        )
        return self._save_quality_assessment(dataset, assessment)

    def refresh_structural_quality_assessment(
        self, dataset: AuthoringDataset, *, candidate_id: str
    ) -> CandidateQualityAssessment:
        """Materialize the current structural policy result without using an LLM.

        Assessment history is append-only, so policy changes leave older results
        available but stale.  Returning an already-current structural assessment
        makes repeated UI actions idempotent and avoids duplicate history rows.
        """

        with self.store.mutation(dataset.authoring_dataset_id):
            dataset = self.store.get(dataset.authoring_dataset_id)
            self._require_editable(dataset)
            candidate = self.get_candidate(dataset, candidate_id)
            current = [
                item
                for item in self.list_quality_assessments(
                    dataset, candidate_id=candidate.candidate_id
                )
                if item.audit_method == AuditMethod.AUTOMATED_STRUCTURAL
                and not self.quality_assessment_is_stale(dataset, item)
            ]
            if current:
                return current[-1]
            return self.assess_candidate_structurally(
                dataset, candidate_id=candidate.candidate_id
            )

    def record_human_quality_assessment(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        reviewer: str,
        decision: HumanQualityDecisionInput,
    ) -> CandidateQualityAssessment:
        if not reviewer.strip():
            raise AuthoringWorkflowError("quality reviewer is required")
        candidate = self.get_candidate(dataset, candidate_id)
        current = self._quality_input(dataset, candidate, human_review=True)
        if reviewer.strip() in {current.case.actor, current.gold.actor}:
            raise AuthoringWorkflowError("author cannot approve their own Case or Gold")
        alternatives = self._alternative_evidence(dataset, candidate, current)
        known = {item.alternative_id for item in alternatives}
        reviewed = {item.alternative_id for item in decision.alternative_reviews}
        if known != reviewed:
            raise AuthoringWorkflowError(
                "human quality decision must review the exact current alternative evidence set"
            )
        result = self._quality_result(decision.findings)
        assessment = CandidateQualityAssessment(
            quality_schema_version="1.1",
            assessment_id=f"quality-assessment-{uuid.uuid4().hex}",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            question_type=current.capability,
            binding=current.binding,
            assessment_result=result,
            overall_reason=decision.overall_reason,
            confidence=self._quality_confidence(decision.findings),
            needs_human_review=result in {
                AssessmentResult.WARN,
                AssessmentResult.REVIEW,
            },
            findings=decision.findings,
            gold_completeness=decision.gold_completeness,
            alternative_candidates=alternatives,
            alternative_reviews=decision.alternative_reviews,
            evidence_complete=decision.evidence_complete,
            completeness_reason=decision.completeness_reason,
            audit_method=AuditMethod.HUMAN_VERIFIED,
            assessor_identity=reviewer.strip(),
        )
        if assessment.human_release_eligible and current.failed_gates:
            raise AuthoringWorkflowError(
                f"failed quality gates: {', '.join(sorted(current.failed_gates))}. "
                "Edit the candidate and submit for review again"
            )
        return self._save_quality_assessment(dataset, assessment)

    def _quality_index(
        self, dataset: AuthoringDataset, rows: list[QuestionCandidate]
    ) -> QualityIndex:
        dataset_id = dataset.authoring_dataset_id
        referenced = {row.target_id for row in rows}
        targets = {
            row.target_id: row for row in self.list_targets(dataset)
            if row.target_id in referenced
        }
        cases = {}
        for candidate in rows:
            if candidate.answer_evidence is not None:
                case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
                cases[case_id] = self.ledger.current_case(dataset_id, case_id)
        return QualityIndex(
            candidates=MappingProxyType({row.candidate_id: row for row in rows}),
            cases=MappingProxyType(cases),
            gold=self.ledger.current_gold_index(dataset_id),
            targets=MappingProxyType(targets),
        )

    def _prepare_quality_batch(self, dataset: AuthoringDataset) -> QualityBatch:
        with self._editing(dataset) as current:
            dataset_id = current.authoring_dataset_id
            versions = QualityInputVersions.capture(self.store.workspace(dataset_id))
            index = self._quality_index(current, self.list_candidates(current))
            peers = []
            for peer in index.candidates.values():
                if peer.answer_evidence is None:
                    continue
                case_id = self.ledger.case_id_for_candidate(peer.candidate_id)
                case = index.cases[case_id]
                if peer.state in {CandidateState.REJECTED, CandidateState.BLOCKED}:
                    continue
                if not _matches_case(peer, case) or not index.targets[peer.target_id].generation_eligible:
                    continue
                answer = index.gold.for_case(case_id).payload.answer
                if (
                    answer != self.ledger.gold_answer_from_candidate(peer.answer_evidence)
                    or self._failed_gate_ids(peer.question, answer, peer.gates)
                ):
                    continue
                peers.append(
                    {
                        "candidate_id": peer.candidate_id,
                        "question": peer.question,
                        "expected_answer": answer.model_dump(mode="json"),
                        "required_evidence_capability": index.targets[peer.target_id].capability,
                    }
                )
            return QualityBatch(
                dataset=current,
                versions=versions,
                index=index,
                records=MappingProxyType({
                    str(row["object_id"]): row for row in self._records(dataset_id)
                }),
                relations=self._canonical_relations(current),
                peers=tuple(peers),
            )

    def assess_candidate_semantically(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        seed: int = 0,
        remote_consent: bool = False,
        timeout_seconds: float = 60.0,
    ) -> CandidateQualityAssessment:
        """Persist an LLM proposal that can never become release authority."""

        return self._assess_from_batch(
            self._prepare_quality_batch(dataset),
            candidate_id=candidate_id,
            provider=provider,
            seed=seed,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
        )

    def _assess_from_batch(
        self,
        batch: QualityBatch,
        *,
        candidate_id: str,
        provider: DiscoveryMethod,
        seed: int,
        remote_consent: bool,
        timeout_seconds: float,
    ) -> CandidateQualityAssessment:
        dataset = batch.dataset
        if not batch.versions.current():
            raise QualityInputsChanged("quality inputs changed before semantic review")
        candidate = batch.index.candidates[candidate_id]
        if candidate.answer_evidence is None:
            raise AuthoringWorkflowError("candidate has no answer/evidence resolution")
        current = self._quality_input(dataset, candidate, index=batch.index)
        if current.failed_gates:
            raise AuthoringWorkflowError("structurally blocked candidates are not sent to semantic review")
        alternatives = self._alternative_evidence(dataset, candidate, current, batch=batch)
        gold = current.gold
        proposed_gold_ids = {
            item.canonical_object_id for item in gold.payload.evidence
        }
        records = batch.records
        source_ids = sorted(
            {
                *current.case.draft.source_object_ids,
                *proposed_gold_ids,
                *(item.canonical_object_id for item in alternatives),
            }
        )
        source = [
            {
                "object_id": object_id,
                "object_type": records[object_id].get("object_type"),
                "canonical_value": records[object_id].get("canonical_value"),
                "is_proposed_gold": object_id in proposed_gold_ids,
                "is_alternative_candidate": object_id
                in {item.canonical_object_id for item in alternatives},
            }
            for object_id in source_ids
            if object_id in records
        ]
        duplicate_candidates = [
            row for row in batch.peers if row["candidate_id"] != candidate_id
        ]
        prompt = (
            "Assess one proposed RAG benchmark Case. Return JSON with overall_reason, "
            "gold_completeness, and findings. findings must be a JSON object with exactly "
            "one property for each dimension: "
            + ", ".join(item.value for item in REQUIRED_QUALITY_DIMENSIONS)
            + ". Each property value must contain judgment (PASS|WARN|FAIL|REVIEW), "
            "reason, confidence (HIGH|MEDIUM|LOW), and needs_human_review=true. "
            "Judge question naturalness and scope, answer correctness/granularity, whether "
            "Gold evidence supports and is appropriately scoped, evidence dependence, "
            "capability consistency, duplicates, and whether the current single-path "
            "evidence logic is representable. LLM output is advisory only. "
            "Assess only SOURCE JSON current_candidate. The peer duplicate_candidates are "
            "comparison inputs for duplicate_status only; never substitute a peer question, "
            "answer, or evidence for the current candidate in any other finding. "
            "A SEMANTIC_DUPLICATE exists only when question intent, expected answer, and "
            "required evidence capability are all substantially the same; wording similarity "
            "alone is not sufficient. For Gold completeness you may return only "
            "LIKELY_INCOMPLETE or HUMAN_REVIEW_REQUIRED; never claim COMPLETE, "
            "NO_ALTERNATIVE_FOUND, or CONFIRMED_INCOMPLETE."
            " For every supplied alternative_candidates entry, return one "
            "alternative_screenings property keyed by alternative_id. Its judgment may only "
            "be POSSIBLY_SUPPORTS or UNCERTAIN; every screening remains pending human review."
        )
        selected = self._configured_proposal_provider(
            LLMStage.REVIEW_ASSIST, provider, remote_consent=remote_consent, timeout_seconds=timeout_seconds
        )
        value = selected.propose(
            task="candidate_quality_assessment",
            source=[
                {
                    "current_candidate": {
                        "candidate_id": candidate.candidate_id,
                        "question": current.case.draft.question,
                        "answer_evidence": gold.payload.model_dump(mode="json"),
                        "canonical_sources": source,
                        "target_capability": current.capability,
                    },
                    "duplicate_candidates": duplicate_candidates,
                    "alternative_candidates": [
                        item.model_dump(mode="json") for item in alternatives
                    ],
                }
            ],
            prompt=prompt,
            seed=seed,
        )
        raw_findings = value.get("findings")
        if isinstance(raw_findings, dict):
            raw_findings = [
                {**raw, "dimension": dimension}
                for dimension, raw in raw_findings.items()
                if isinstance(raw, dict)
            ]
        if not isinstance(raw_findings, list):
            raise AuthoringWorkflowError("semantic quality proposal must contain findings")
        by_dimension: dict[QualityDimension, QualityFinding] = {}
        try:
            for raw in raw_findings:
                if not isinstance(raw, dict):
                    continue
                dimension = QualityDimension(str(raw.get("dimension")))
                by_dimension[dimension] = QualityFinding(
                    dimension=dimension,
                    judgment=AssessmentResult(str(raw.get("judgment"))),
                    reason=str(raw.get("reason") or "").strip(),
                    confidence=AssessmentConfidence(str(raw.get("confidence"))),
                    needs_human_review=True,
                    audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
                )
        except (TypeError, ValueError) as exc:
            raise AuthoringWorkflowError(f"semantic quality proposal has invalid findings: {exc}") from exc
        if set(by_dimension) != set(REQUIRED_QUALITY_DIMENSIONS):
            raise AuthoringWorkflowError("semantic quality proposal omitted a required dimension")
        raw_screenings = value.get("alternative_screenings")
        if isinstance(raw_screenings, dict):
            raw_screenings = [
                {**raw, "alternative_id": alternative_id}
                for alternative_id, raw in raw_screenings.items()
                if isinstance(raw, dict)
            ]
        if not isinstance(raw_screenings, list):
            raise AuthoringWorkflowError(
                "semantic quality proposal must screen alternative evidence candidates"
            )
        try:
            screenings = tuple(
                AlternativeEvidenceScreening(
                    alternative_id=str(raw.get("alternative_id")),
                    judgment=str(raw.get("judgment")),
                    reason=str(raw.get("reason") or "").strip(),
                    confidence=AssessmentConfidence(str(raw.get("confidence"))),
                    needs_human_review=True,
                )
                for raw in raw_screenings
                if isinstance(raw, dict)
            )
        except (TypeError, ValueError) as exc:
            raise AuthoringWorkflowError(
                f"semantic quality proposal has invalid alternative screening: {exc}"
            ) from exc
        expected_alternatives = {item.alternative_id for item in alternatives}
        if {item.alternative_id for item in screenings} != expected_alternatives:
            raise AuthoringWorkflowError(
                "semantic quality proposal omitted an alternative evidence screening"
            )
        try:
            completeness = GoldCompletenessStatus(str(value.get("gold_completeness")))
        except ValueError as exc:
            raise AuthoringWorkflowError("semantic quality proposal has invalid Gold completeness") from exc
        if completeness not in {
            GoldCompletenessStatus.LIKELY_INCOMPLETE,
            GoldCompletenessStatus.HUMAN_REVIEW_REQUIRED,
        }:
            completeness = GoldCompletenessStatus.HUMAN_REVIEW_REQUIRED
        if any(item.judgment == "POSSIBLY_SUPPORTS" for item in screenings):
            completeness = GoldCompletenessStatus.LIKELY_INCOMPLETE
        findings = tuple(by_dimension[item] for item in REQUIRED_QUALITY_DIMENSIONS)
        metadata = provider_metadata(selected, prompt=prompt, seed=seed)
        assessment = CandidateQualityAssessment(
            quality_schema_version="1.1",
            assessment_id=f"quality-assessment-{uuid.uuid4().hex}",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            question_type=current.capability,
            binding=current.binding,
            assessment_result=self._quality_result(findings),
            overall_reason=str(value.get("overall_reason") or "").strip()
            or "LLM-assisted semantic assessment requires human verification",
            confidence=self._quality_confidence(findings),
            needs_human_review=True,
            findings=findings,
            gold_completeness=completeness,
            alternative_candidates=alternatives,
            alternative_screenings=screenings,
            audit_method=AuditMethod.LLM_ASSISTED_SEMANTIC,
            assessor_identity=f"{metadata['provider']}:{metadata['model']}",
            model_identity=str(metadata["model"]),
            prompt_digest=str(metadata["prompt_digest"]),
        )
        with self._editing(dataset) as current_dataset:
            if not batch.versions.current():
                raise QualityInputsChanged("quality inputs changed during semantic review")
            return self._save_quality_assessment(current_dataset, assessment)

    def create_quality_assessment_job(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_ids: list[str],
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        seed: int = 0,
        remote_consent: bool = False,
        timeout_seconds: float = 120.0,
    ) -> AuthoringQualityAssessmentJob:
        with self.store.mutation(dataset.authoring_dataset_id):
            return self._create_quality_assessment_job_locked(
                dataset,
                candidate_ids=candidate_ids,
                provider=provider,
                seed=seed,
                remote_consent=remote_consent,
                timeout_seconds=timeout_seconds,
            )

    def _create_quality_assessment_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_ids: list[str],
        provider: DiscoveryMethod,
        seed: int,
        remote_consent: bool,
        timeout_seconds: float,
    ) -> AuthoringQualityAssessmentJob:
        dataset = self.store.get(dataset.authoring_dataset_id)
        self._require_analyzed(dataset)
        unique = list(dict.fromkeys(candidate_ids))
        if not unique:
            raise AuthoringWorkflowError("at least one quality-assessment candidate is required")
        for candidate_id in unique:
            candidate = self.get_candidate(dataset, candidate_id)
            if candidate.answer_evidence is None:
                raise AuthoringWorkflowError(
                    f"candidate {candidate_id} has no answer/evidence resolution"
                )
        active = [
            item
            for item in self.list_quality_assessment_jobs(dataset)
            if item.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}
        ]
        if active:
            raise AuthoringJobConflictError(
                f"quality assessment job {active[-1].job_id} is already running"
            )
        if timeout_seconds <= 0 or timeout_seconds > 3600:
            raise AuthoringWorkflowError(
                "quality assessment timeout must be between 0 and 3600 seconds"
            )
        job = AuthoringQualityAssessmentJob(
            job_id=f"quality-job-{uuid.uuid4().hex}",
            authoring_dataset_id=dataset.authoring_dataset_id,
            provider=provider,
            seed=seed,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
            items=[QualityAssessmentJobItem(candidate_id=item) for item in unique],
            requested_at=datetime.now(UTC),
        )
        return self._save_quality_assessment_job(job)

    def get_quality_assessment_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringQualityAssessmentJob:
        job = self.store.load_model(
            self.store.quality_job_path(dataset.authoring_dataset_id, job_id),
            AuthoringQualityAssessmentJob,
        )
        if job.job_id != job_id or job.authoring_dataset_id != dataset.authoring_dataset_id:
            raise AuthoringWorkflowError("quality assessment job identity mismatch")
        return job

    def list_quality_assessment_jobs(
        self, dataset: AuthoringDataset
    ) -> list[AuthoringQualityAssessmentJob]:
        values = [
            self.store.load_model(path, AuthoringQualityAssessmentJob)
            for path in sorted(
                self.store.quality_jobs_root(dataset.authoring_dataset_id).glob("*.json")
            )
        ]
        return sorted(values, key=lambda item: item.requested_at, reverse=True)

    def _save_quality_assessment_job(
        self, job: AuthoringQualityAssessmentJob
    ) -> AuthoringQualityAssessmentJob:
        self.store.save_model(
            self.store.quality_job_path(job.authoring_dataset_id, job.job_id), job
        )
        return job

    def cancel_quality_assessment_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringQualityAssessmentJob:
        job = self.get_quality_assessment_job(dataset, job_id=job_id)
        if job.state in {
            GenerationJobStatus.COMPLETED,
            GenerationJobStatus.PARTIAL,
            GenerationJobStatus.FAILED,
            GenerationJobStatus.CANCELLED,
        }:
            return job
        if job.state == GenerationJobStatus.QUEUED:
            now = datetime.now(UTC)
            return self._save_quality_assessment_job(
                job.model_copy(
                    update={
                        "state": GenerationJobStatus.CANCELLED,
                        "cancel_requested": True,
                        "completed_at": now,
                        "items": [
                            item.model_copy(
                                update={
                                    "state": GenerationJobItemState.CANCELLED,
                                    "completed_at": now,
                                }
                            )
                            if item.state == GenerationJobItemState.PENDING
                            else item
                            for item in job.items
                        ],
                    }
                )
            )
        return self._save_quality_assessment_job(
            job.model_copy(update={"cancel_requested": True})
        )

    def retry_quality_assessment_job(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        candidate_ids: list[str] | None = None,
        remote_consent: bool = False,
    ) -> AuthoringQualityAssessmentJob:
        lock = self._generation_job_lock(job_id)
        if not lock.acquire(blocking=False):
            raise AuthoringJobConflictError("quality assessment job is already running")
        try:
            return self._retry_quality_assessment_job_locked(
                dataset,
                job_id=job_id,
                candidate_ids=candidate_ids,
                remote_consent=remote_consent,
            )
        finally:
            lock.release()

    def _retry_quality_assessment_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        candidate_ids: list[str] | None,
        remote_consent: bool,
    ) -> AuthoringQualityAssessmentJob:
        job = self.get_quality_assessment_job(dataset, job_id=job_id)
        if job.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}:
            raise AuthoringJobConflictError("quality assessment job is already running")
        if job.provider == DiscoveryMethod.REMOTE and not remote_consent:
            raise AuthoringWorkflowError(
                "remote quality assessment retry requires fresh explicit consent"
            )
        selected = set(candidate_ids or [
            item.candidate_id
            for item in job.items
            if item.state in {GenerationJobItemState.FAILED, GenerationJobItemState.CANCELLED}
        ])
        if not selected:
            raise AuthoringWorkflowError("no failed or cancelled quality items are available")
        known = {item.candidate_id for item in job.items}
        if not selected.issubset(known):
            raise AuthoringWorkflowError("quality retry references an unknown candidate")
        items: list[QualityAssessmentJobItem] = []
        for item in job.items:
            if item.candidate_id not in selected:
                items.append(item)
                continue
            if item.state not in {GenerationJobItemState.FAILED, GenerationJobItemState.CANCELLED}:
                raise AuthoringWorkflowError(
                    f"candidate {item.candidate_id} is not available for retry"
                )
            self.get_candidate(dataset, item.candidate_id)
            items.append(
                item.model_copy(
                    update={
                        "state": GenerationJobItemState.PENDING,
                        "assessment_id": None,
                        "error_code": None,
                        "error_detail": None,
                        "started_at": None,
                        "completed_at": None,
                    }
                )
            )
        return self._save_quality_assessment_job(
            job.model_copy(
                update={
                    "state": GenerationJobStatus.QUEUED,
                    "items": items,
                    "cancel_requested": False,
                    "started_at": None,
                    "completed_at": None,
                    "remote_consent": (
                        remote_consent
                        if job.provider == DiscoveryMethod.REMOTE
                        else job.remote_consent
                    ),
                }
            )
        )

    def run_quality_assessment_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringQualityAssessmentJob:
        with self._generation_job_lock(job_id):
            return self._run_quality_assessment_job_locked(dataset, job_id=job_id)

    def _run_quality_assessment_job_locked(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringQualityAssessmentJob:
        job = self.get_quality_assessment_job(dataset, job_id=job_id)
        if job.state in {
            GenerationJobStatus.COMPLETED,
            GenerationJobStatus.PARTIAL,
            GenerationJobStatus.FAILED,
            GenerationJobStatus.CANCELLED,
        }:
            return job
        now = datetime.now(UTC)
        # A persisted RUNNING item may already have reached the provider even
        # when its result was not durably committed. Never replay such an item
        # during startup recovery; make the uncertainty visible and require an
        # explicit retry. Items still PENDING are known not to have started and
        # may safely continue.
        items = [
            item.model_copy(
                update={
                    "state": GenerationJobItemState.FAILED,
                    "error_code": "quality_assessment_interrupted_unknown_outcome",
                    "error_detail": (
                        "quality assessment was interrupted with an unknown provider outcome; "
                        "explicit retry is required"
                    ),
                    "completed_at": now,
                }
            )
            if item.state == GenerationJobItemState.RUNNING
            else item
            for item in job.items
        ]
        job = self._save_quality_assessment_job(
            job.model_copy(
                update={
                    "state": GenerationJobStatus.RUNNING,
                    "items": items,
                    "started_at": job.started_at or now,
                }
            )
        )
        batch = None
        for index, item in enumerate(job.items):
            job = self.get_quality_assessment_job(dataset, job_id=job_id)
            if job.cancel_requested:
                break
            item = job.items[index]
            if item.state != GenerationJobItemState.PENDING:
                continue
            running = item.model_copy(
                update={
                    "state": GenerationJobItemState.RUNNING,
                    "attempts": item.attempts + 1,
                    "started_at": datetime.now(UTC),
                }
            )
            values = list(job.items)
            values[index] = running
            job = self._save_quality_assessment_job(job.model_copy(update={"items": values}))
            try:
                if batch is None:
                    batch = self._prepare_quality_batch(dataset)
                assessment = self._assess_from_batch(
                    batch,
                    candidate_id=item.candidate_id,
                    provider=job.provider,
                    seed=job.seed,
                    remote_consent=job.remote_consent,
                    timeout_seconds=job.timeout_seconds,
                )
                completed = running.model_copy(
                    update={
                        "state": GenerationJobItemState.SUCCEEDED,
                        "assessment_id": assessment.assessment_id,
                        "completed_at": datetime.now(UTC),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - record each failed assessment and continue the batch
                code, detail = self._generation_failure(exc)
                completed = running.model_copy(
                    update={
                        "state": GenerationJobItemState.FAILED,
                        "error_code": code,
                        "error_detail": detail,
                        "completed_at": datetime.now(UTC),
                    }
                )
            job = self.get_quality_assessment_job(dataset, job_id=job_id)
            values = list(job.items)
            values[index] = completed
            self._save_quality_assessment_job(job.model_copy(update={"items": values}))
        job = self.get_quality_assessment_job(dataset, job_id=job_id)
        now = datetime.now(UTC)
        if job.cancel_requested:
            items = [
                item.model_copy(
                    update={
                        "state": GenerationJobItemState.CANCELLED,
                        "completed_at": now,
                    }
                )
                if item.state == GenerationJobItemState.PENDING
                else item
                for item in job.items
            ]
            state = GenerationJobStatus.CANCELLED
        else:
            items = job.items
            succeeded = sum(item.state == GenerationJobItemState.SUCCEEDED for item in items)
            failed = sum(item.state == GenerationJobItemState.FAILED for item in items)
            state = (
                GenerationJobStatus.COMPLETED
                if succeeded == len(items)
                else GenerationJobStatus.PARTIAL
                if succeeded and failed
                else GenerationJobStatus.FAILED
            )
        return self._save_quality_assessment_job(
            job.model_copy(update={"state": state, "items": items, "completed_at": now})
        )

    def review(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        decision: str,
        reviewer: str,
        note: str = "",
        edited_question: str | None = None,
        edited_resolution: AnswerEvidenceCandidate | None = None,
        quality_decision: HumanQualityDecisionInput | None = None,
        expected_candidate_version: int | None = None,
    ) -> QuestionCandidate:
        """Apply one review decision against an explicitly read candidate version."""

        with self.store.decision(dataset.authoring_dataset_id):
            return self._review_locked(
                dataset,
                candidate_id=candidate_id,
                decision=decision,
                reviewer=reviewer,
                note=note,
                edited_question=edited_question,
                edited_resolution=edited_resolution,
                quality_decision=quality_decision,
                expected_candidate_version=expected_candidate_version,
            )

    def _review_locked(
        self,
        dataset: AuthoringDataset,
        *,
        candidate_id: str,
        decision: str,
        reviewer: str,
        note: str,
        edited_question: str | None,
        edited_resolution: AnswerEvidenceCandidate | None,
        quality_decision: HumanQualityDecisionInput | None,
        expected_candidate_version: int | None,
    ) -> QuestionCandidate:
        dataset = self.store.get(dataset.authoring_dataset_id)
        self._require_editable(dataset)
        candidate = self.get_candidate(dataset, candidate_id)
        self._require_expected_candidate_version(candidate, expected_candidate_version)
        self._check_candidate_revisions(dataset, candidate)
        if decision not in {"accept", "edit", "reject"}:
            raise AuthoringWorkflowError("review decision must be accept, edit, or reject")
        if not reviewer.strip():
            raise AuthoringWorkflowError("reviewer is required")
        reviewer_identity = reviewer.strip()
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        digest = _json_digest({
            "candidate": candidate_id,
            "version": expected_candidate_version,
            "decision": decision,
            "reviewer": reviewer_identity,
            "note": note,
            "question": edited_question,
            "resolution": edited_resolution.model_dump(mode="json") if edited_resolution else None,
            "quality": quality_decision.model_dump(mode="json") if quality_decision else None,
        })
        if candidate.state == CandidateState.APPROVED:
            if self.ledger.matches_approval(
                dataset.authoring_dataset_id, case_id, candidate, digest
            ):
                return candidate
            raise CandidateConflictError(
                "approved candidates are immutable; create a new candidate for a revision"
            )
        if candidate.state == CandidateState.REJECTED:
            raise CandidateConflictError(
                "rejected candidates are immutable; create a new candidate for a revision"
            )
        if decision in {"accept", "edit"}:
            # A terminal target correction supersedes the old target revision.
            # Keep its candidate and review history available, but do not let a
            # descendant of that historical revision advance toward a release.
            self._require_generation_eligible_target(dataset, candidate.target_id)
        if decision == "accept":
            if candidate.state != CandidateState.REVIEW_REQUIRED:
                raise AuthoringWorkflowError("only a gate-reviewed candidate can be accepted")
            if quality_decision is None:
                raise AuthoringWorkflowError(
                    "candidate approval requires an exact-payload HUMAN_VERIFIED quality decision"
                )
            quality_assessment = self._formal_accept(
                dataset,
                candidate,
                reviewer=reviewer_identity,
                note=note,
                quality_decision=quality_decision,
            )
            approved = candidate.model_copy(update={"state": CandidateState.APPROVED})
            self._save_candidate(dataset, approved)
            approved_case = ApprovedCase(
                case_id=case_id,
                candidate_id=approved.candidate_id,
                candidate_version=approved.version,
                approved_at=datetime.now(UTC),
                approved_by=reviewer.strip(),
                candidate=approved,
            )
            self.ledger.record_member(dataset.authoring_dataset_id, approved_case, digest)
            updated = approved
            self._advance_state(dataset, AuthoringState.APPROVED)
            edited_fields: list[str] = []
            quality_assessment_id = quality_assessment.assessment_id
        elif decision == "reject":
            self._formal_reject(dataset, candidate, reviewer=reviewer_identity, note=note)
            updated = candidate.model_copy(update={"state": CandidateState.REJECTED})
            self._save_candidate(dataset, updated)
            edited_fields = []
            quality_assessment_id = None
        else:
            if edited_question is None and edited_resolution is None:
                raise AuthoringWorkflowError("an edit review needs an edited question or answer/evidence")
            if edited_question is not None and not edited_question.strip():
                raise AuthoringWorkflowError("edited question cannot be empty")
            if edited_resolution is not None:
                previous = candidate.answer_evidence
                method = previous.resolution_method if previous else DiscoveryMethod.MANUAL
                metadata = previous.provider_metadata if previous else {}
                if (
                    edited_resolution.resolution_method != method
                    or edited_resolution.provider_metadata != metadata
                ):
                    raise AuthoringWorkflowError("edits cannot change proposal provenance")
                self._validate_resolution(dataset, edited_resolution)
            fields = []
            if edited_question is not None:
                fields.append("question")
            if edited_resolution is not None:
                fields.append("answer_evidence")
            updated = candidate.model_copy(
                update={
                    "version": candidate.version + 1,
                    "question": edited_question.strip() if edited_question is not None else candidate.question,
                    "answer_evidence": edited_resolution if edited_resolution is not None else candidate.answer_evidence,
                    "state": CandidateState.ANSWER_RESOLVED if (edited_resolution or candidate.answer_evidence) else CandidateState.DRAFT,
                    "gates": [],
                }
            )
            if updated.answer_evidence is not None:
                gates = self._run_gates(dataset, updated)
                updated = updated.model_copy(update={"gates": gates, "state": CandidateState.BLOCKED if any(item.status == GateStatus.FAIL for item in gates) else CandidateState.REVIEW_REQUIRED})
            # Commit the formal transition first.  In particular, a ledger
            # lifecycle rejection must leave the candidate projection exactly
            # as the caller read it rather than half-writing a revived edit.
            self._formal_edit(dataset, candidate, updated, reviewer=reviewer_identity, note=note)
            self._save_candidate(dataset, updated)
            edited_fields = fields
            quality_assessment_id = None
        review = ReviewRecord(
            review_id=f"review-{uuid.uuid4().hex}",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            decision=decision,  # type: ignore[arg-type]
            reviewer=reviewer_identity,
            note=note,
            edited_fields=edited_fields,
            quality_assessment_id=quality_assessment_id,
            created_at=datetime.now(UTC),
        )
        self.store.save_model(self.store.review_path(dataset.authoring_dataset_id, review.review_id), review)
        return updated

    def list_reviews(self, dataset: AuthoringDataset) -> list[ReviewRecord]:
        root = self.store.workspace(dataset.authoring_dataset_id) / "reviews"
        return [self.store.load_model(path, ReviewRecord) for path in sorted(root.glob("*.json"))]

    def list_approved(self, dataset: AuthoringDataset) -> list[ApprovedCase]:
        return self.ledger.list_members(dataset.authoring_dataset_id)

    def publication_plan(self, dataset: AuthoringDataset) -> PublicationPlan:
        return PublicationPlan.build(
            dataset.authoring_dataset_id, self.list_approved(dataset), self.list_targets(dataset)
        )

    def create_discovery_job(
        self,
        dataset: AuthoringDataset,
        *,
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        seed: int = 0,
        remote_consent: bool = False,
        timeout_seconds: float = 120.0,
    ) -> AuthoringDiscoveryJob:
        """Persist target discovery before any potentially long model request.

        A document can be large enough for a local model to take minutes to
        evaluate.  This job is deliberately written first, so closing the UI,
        refreshing it, or restarting the API never loses the operation's
        visible state.
        """

        with self.store.mutation(dataset.authoring_dataset_id):
            return self._create_discovery_job_locked(
                dataset,
                provider=provider,
                seed=seed,
                remote_consent=remote_consent,
                timeout_seconds=timeout_seconds,
            )

    def _create_discovery_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        provider: DiscoveryMethod,
        seed: int,
        remote_consent: bool,
        timeout_seconds: float,
    ) -> AuthoringDiscoveryJob:
        dataset = self.store.get(dataset.authoring_dataset_id)
        self._require_analyzed(dataset)
        active = [
            item
            for item in self.list_discovery_jobs(dataset)
            if item.state in {DiscoveryJobStatus.QUEUED, DiscoveryJobStatus.RUNNING}
        ]
        if active:
            raise AuthoringJobConflictError(
                f"target discovery job {active[0].job_id} is already running; reopen it to view progress"
            )
        if timeout_seconds <= 0 or timeout_seconds > 3600:
            raise AuthoringWorkflowError(
                "target discovery timeout must be between 0 and 3600 seconds"
            )
        job = AuthoringDiscoveryJob(
            job_id=f"discovery-{uuid.uuid4().hex}",
            authoring_dataset_id=dataset.authoring_dataset_id,
            provider=provider,
            seed=seed,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
            requested_at=datetime.now(UTC),
        )
        return self._save_discovery_job(job)

    def get_discovery_job(
        self, dataset: AuthoringDataset, job_id: str
    ) -> AuthoringDiscoveryJob:
        path = self.store.discovery_job_path(dataset.authoring_dataset_id, job_id)
        if not path.is_file():
            raise FileNotFoundError(job_id)
        job = self.store.load_model(path, AuthoringDiscoveryJob)
        if job.authoring_dataset_id != dataset.authoring_dataset_id:
            raise AuthoringWorkflowError("target discovery job belongs to a different dataset")
        return job

    def list_discovery_jobs(self, dataset: AuthoringDataset) -> list[AuthoringDiscoveryJob]:
        root = self.store.discovery_jobs_root(dataset.authoring_dataset_id)
        if not root.is_dir():
            return []
        values = [
            self.store.load_model(path, AuthoringDiscoveryJob)
            for path in sorted(root.glob("discovery-*.json"))
        ]
        return sorted(values, key=lambda item: item.requested_at, reverse=True)

    def retry_discovery_job(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        remote_consent: bool = False,
    ) -> AuthoringDiscoveryJob:
        lock = self._generation_job_lock(job_id)
        if not lock.acquire(blocking=False):
            raise AuthoringJobConflictError("target discovery job is already running")
        try:
            return self._retry_discovery_job_locked(
                dataset,
                job_id=job_id,
                remote_consent=remote_consent,
            )
        finally:
            lock.release()

    def _retry_discovery_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        remote_consent: bool,
    ) -> AuthoringDiscoveryJob:
        job = self.get_discovery_job(dataset, job_id)
        if job.state in {DiscoveryJobStatus.QUEUED, DiscoveryJobStatus.RUNNING}:
            raise AuthoringJobConflictError("target discovery job is already running")
        if job.provider == DiscoveryMethod.REMOTE and not remote_consent:
            raise AuthoringWorkflowError(
                "remote target discovery retry requires fresh explicit consent"
            )
        return self._save_discovery_job(
            job.model_copy(
                update={
                    "state": DiscoveryJobStatus.QUEUED,
                    "phase": DiscoveryJobPhase.QUEUED,
                    "phase_detail": "任务已重新排队。",
                    "started_at": None,
                    "completed_at": None,
                    "total_source_records": 0,
                    "model_source_records": 0,
                    "rule_target_count": 0,
                    "target_count": 0,
                    "error_code": None,
                    "error_detail": None,
                    "cancel_requested": False,
                    "remote_consent": (
                        remote_consent
                        if job.provider == DiscoveryMethod.REMOTE
                        else job.remote_consent
                    ),
                }
            )
        )

    def cancel_discovery_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringDiscoveryJob:
        """Request cancellation; an in-flight HTTP call ends at its finite timeout."""

        job = self.get_discovery_job(dataset, job_id)
        if job.state in {
            DiscoveryJobStatus.COMPLETED,
            DiscoveryJobStatus.FAILED,
            DiscoveryJobStatus.CANCELLED,
        }:
            return job
        if job.state == DiscoveryJobStatus.QUEUED:
            now = datetime.now(UTC)
            return self._save_discovery_job(
                job.model_copy(
                    update={
                        "state": DiscoveryJobStatus.CANCELLED,
                        "phase": DiscoveryJobPhase.CANCELLED,
                        "phase_detail": "目标识别已取消。",
                        "completed_at": now,
                        "cancel_requested": True,
                    }
                )
            )
        return self._save_discovery_job(
            job.model_copy(
                update={
                    "cancel_requested": True,
                    "phase_detail": "已请求取消；将在当前模型请求结束后停止。",
                }
            )
        )

    def run_discovery_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringDiscoveryJob:
        with self._generation_job_lock(job_id):
            return self._run_discovery_job_locked(dataset, job_id=job_id)

    def _run_discovery_job_locked(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringDiscoveryJob:
        """Run a persisted target-discovery job for a background worker.

        The model request has a persisted, finite timeout.  Cancellation is
        cooperative while that request is in flight and becomes effective no
        later than the configured timeout.
        """

        job = self.get_discovery_job(dataset, job_id)
        if job.state in {
            DiscoveryJobStatus.COMPLETED,
            DiscoveryJobStatus.FAILED,
            DiscoveryJobStatus.CANCELLED,
        }:
            return job
        # A RUNNING record means the previous process may have crossed the
        # provider-call boundary. Replaying it automatically can duplicate a
        # paid/remote model request and overwrite a completed target snapshot.
        # Require an explicit retry, whose remote path also requires fresh
        # consent.
        if job.state == DiscoveryJobStatus.RUNNING:
            return self._save_discovery_job(
                job.model_copy(
                    update={
                        "state": DiscoveryJobStatus.FAILED,
                        "phase": DiscoveryJobPhase.FAILED,
                        "phase_detail": (
                            "目标识别在模型调用期间中断；为避免重复调用，需要显式重试。"
                        ),
                        "completed_at": datetime.now(UTC),
                        "error_code": "discovery_interrupted_unknown_outcome",
                        "error_detail": (
                            "discovery was interrupted with an unknown provider outcome; "
                            "explicit retry is required"
                        ),
                    }
                )
            )
        if job.cancel_requested:
            return self.cancel_discovery_job(dataset, job_id=job_id)
        job = self._save_discovery_job(
            job.model_copy(
                update={
                    "state": DiscoveryJobStatus.RUNNING,
                    "phase": DiscoveryJobPhase.BUILDING_RULE_TARGETS,
                    "phase_detail": "正在读取已分析的文档结构。",
                    "started_at": job.started_at or datetime.now(UTC),
                    "completed_at": None,
                    "error_code": None,
                    "error_detail": None,
                }
            )
        )

        def report(
            phase: DiscoveryJobPhase, detail: str, counts: dict[str, int]
        ) -> None:
            current = self.get_discovery_job(dataset, job_id)
            if current.cancel_requested:
                raise AuthoringWorkflowError("target discovery was cancelled")
            update: dict[str, Any] = {"phase": phase, "phase_detail": detail}
            update.update(counts)
            self._save_discovery_job(current.model_copy(update=update))

        try:
            targets = self._discover_targets(
                self.store.get(dataset.authoring_dataset_id),
                provider=job.provider,
                seed=job.seed,
                remote_consent=job.remote_consent,
                ollama_timeout_seconds=job.timeout_seconds,
                on_progress=report,
            )
        except Exception as exc:
            current = self.get_discovery_job(dataset, job_id)
            if current.cancel_requested:
                completed_at = datetime.now(UTC)
                return self._save_discovery_job(
                    current.model_copy(
                        update={
                            "state": DiscoveryJobStatus.CANCELLED,
                            "phase": DiscoveryJobPhase.CANCELLED,
                            "phase_detail": "目标识别已取消；规则目标仍可继续使用。",
                            "completed_at": completed_at,
                            "error_code": None,
                            "error_detail": None,
                        }
                    )
                )
            detail = str(exc).strip() or exc.__class__.__name__
            code = (
                exc.code
                if isinstance(exc, ProposalProviderError)
                else "target_discovery_failed"
            )
            failed = self.get_discovery_job(dataset, job_id).model_copy(
                update={
                    "state": DiscoveryJobStatus.FAILED,
                    "phase": DiscoveryJobPhase.FAILED,
                    "phase_detail": "目标识别未完成；可在模型恢复后重试。",
                    "completed_at": datetime.now(UTC),
                    "error_code": code,
                    "error_detail": detail,
                }
            )
            return self._save_discovery_job(failed)

        current = self.get_discovery_job(dataset, job_id)
        if current.cancel_requested:
            completed_at = datetime.now(UTC)
            return self._save_discovery_job(
                current.model_copy(
                    update={
                        "state": DiscoveryJobStatus.CANCELLED,
                        "phase": DiscoveryJobPhase.CANCELLED,
                        "phase_detail": "目标识别已取消；规则目标仍可继续使用。",
                        "completed_at": completed_at,
                    }
                )
            )
        completed = current.model_copy(
            update={
                "state": DiscoveryJobStatus.COMPLETED,
                "phase": DiscoveryJobPhase.COMPLETED,
                "phase_detail": "全部题目目标已保存，可开始生成题目。",
                "target_count": len(targets),
                "completed_at": datetime.now(UTC),
            }
        )
        return self._save_discovery_job(completed)

    def _save_discovery_job(self, job: AuthoringDiscoveryJob) -> AuthoringDiscoveryJob:
        self.store.save_model(
            self.store.discovery_job_path(job.authoring_dataset_id, job.job_id), job
        )
        return job

    def create_generation_job(
        self,
        dataset: AuthoringDataset,
        *,
        target_ids: list[str],
        provider: DiscoveryMethod = DiscoveryMethod.OLLAMA,
        seed: int = 0,
        remote_consent: bool = False,
        timeout_seconds: float = 120.0,
    ) -> AuthoringGenerationJob:
        """Persist a batch request before any model call begins.

        Persisting the work unit makes closing the modal harmless: the client
        can reconnect to the same job and inspect every target's outcome.
        """

        with self.store.mutation(dataset.authoring_dataset_id):
            return self._create_generation_job_locked(
                dataset,
                target_ids=target_ids,
                provider=provider,
                seed=seed,
                remote_consent=remote_consent,
                timeout_seconds=timeout_seconds,
            )

    def _create_generation_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        target_ids: list[str],
        provider: DiscoveryMethod,
        seed: int,
        remote_consent: bool,
        timeout_seconds: float,
    ) -> AuthoringGenerationJob:
        dataset = self.store.get(dataset.authoring_dataset_id)
        self._require_analyzed(dataset)
        unique_target_ids = list(dict.fromkeys(target_ids))
        if not unique_target_ids:
            raise AuthoringWorkflowError("at least one generation target is required")
        ineligible: list[str] = []
        for target_id in unique_target_ids:
            try:
                self._require_generation_eligible_target(dataset, target_id)
            except AuthoringWorkflowError as exc:
                ineligible.append(str(exc))
        if ineligible:
            raise AuthoringWorkflowError(
                "generation request contains non-admitted target(s): " + "; ".join(ineligible)
            )
        active = [
            item
            for item in self.list_generation_jobs(dataset)
            if item.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}
        ]
        if active:
            raise AuthoringJobConflictError(
                f"generation job {active[-1].job_id} is already running; reopen it to view progress"
            )
        if timeout_seconds <= 0 or timeout_seconds > 3600:
            raise AuthoringWorkflowError(
                "generation timeout must be between 0 and 3600 seconds"
            )
        job_id = f"generation-{uuid.uuid4().hex}"
        job = AuthoringGenerationJob(
            job_id=job_id,
            authoring_dataset_id=dataset.authoring_dataset_id,
            provider=provider,
            seed=seed,
            remote_consent=remote_consent,
            timeout_seconds=timeout_seconds,
            requested_at=datetime.now(UTC),
            items=[
                GenerationJobItem(
                    target_id=target_id,
                    candidate_id=_stable_id(
                        "candidate",
                        {
                            "authoring_dataset_id": dataset.authoring_dataset_id,
                            "job_id": job_id,
                            "target_id": target_id,
                        },
                    ),
                )
                for target_id in unique_target_ids
            ],
        )
        return self._save_generation_job(job)

    def get_generation_job(
        self, dataset: AuthoringDataset, job_id: str
    ) -> AuthoringGenerationJob:
        path = self.store.generation_job_path(dataset.authoring_dataset_id, job_id)
        if not path.is_file():
            raise FileNotFoundError(job_id)
        job = self.store.load_model(path, AuthoringGenerationJob)
        if job.authoring_dataset_id != dataset.authoring_dataset_id:
            raise AuthoringWorkflowError("generation job belongs to a different dataset")
        return job

    def list_generation_jobs(self, dataset: AuthoringDataset) -> list[AuthoringGenerationJob]:
        root = self.store.generation_jobs_root(dataset.authoring_dataset_id)
        if not root.is_dir():
            return []
        values = [
            self.store.load_model(path, AuthoringGenerationJob)
            for path in sorted(root.glob("generation-*.json"))
        ]
        return sorted(values, key=lambda item: item.requested_at, reverse=True)

    def cancel_generation_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringGenerationJob:
        job = self.get_generation_job(dataset, job_id)
        if job.state in {
            GenerationJobStatus.COMPLETED,
            GenerationJobStatus.PARTIAL,
            GenerationJobStatus.FAILED,
            GenerationJobStatus.CANCELLED,
        }:
            return job
        if job.state == GenerationJobStatus.QUEUED:
            now = datetime.now(UTC)
            return self._save_generation_job(
                job.model_copy(
                    update={
                        "cancel_requested": True,
                        "state": GenerationJobStatus.CANCELLED,
                        "completed_at": now,
                        "items": [
                            item.model_copy(
                                update={
                                    "state": GenerationJobItemState.CANCELLED,
                                    "completed_at": now,
                                }
                            )
                            if item.state == GenerationJobItemState.PENDING
                            else item
                            for item in job.items
                        ],
                    }
                )
            )
        return self._save_generation_job(job.model_copy(update={"cancel_requested": True}))

    def retry_generation_job(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        target_ids: list[str] | None = None,
        remote_consent: bool = False,
    ) -> AuthoringGenerationJob:
        """Requeue failed/cancelled targets without regenerating successful work."""

        lock = self._generation_job_lock(job_id)
        if not lock.acquire(blocking=False):
            raise AuthoringJobConflictError("generation job is already running")
        try:
            return self._retry_generation_job_locked(
                dataset,
                job_id=job_id,
                target_ids=target_ids,
                remote_consent=remote_consent,
            )
        finally:
            lock.release()

    def _retry_generation_job_locked(
        self,
        dataset: AuthoringDataset,
        *,
        job_id: str,
        target_ids: list[str] | None,
        remote_consent: bool,
    ) -> AuthoringGenerationJob:
        job = self.get_generation_job(dataset, job_id)
        if job.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}:
            raise AuthoringJobConflictError("generation job is already running")
        if job.provider == DiscoveryMethod.REMOTE and not remote_consent:
            raise AuthoringWorkflowError(
                "remote generation retry requires fresh explicit consent"
            )
        selected = set(target_ids or [
            item.target_id
            for item in job.items
            if item.state in {GenerationJobItemState.FAILED, GenerationJobItemState.CANCELLED}
        ])
        if not selected:
            raise AuthoringWorkflowError("no failed or cancelled generation targets are available to retry")
        known = {item.target_id for item in job.items}
        unknown = sorted(selected.difference(known))
        if unknown:
            raise AuthoringWorkflowError(f"generation retry references unknown target(s): {', '.join(unknown)}")
        for target_id in sorted(selected):
            self._require_generation_eligible_target(dataset, target_id)
        retried = False
        items: list[GenerationJobItem] = []
        for item in job.items:
            if item.target_id in selected:
                if item.state not in {GenerationJobItemState.FAILED, GenerationJobItemState.CANCELLED}:
                    raise AuthoringWorkflowError(
                        f"target {item.target_id} is not available for retry"
                    )
                retried = True
                items.append(
                    item.model_copy(
                        update={
                            "state": GenerationJobItemState.PENDING,
                            "error_code": None,
                            "error_detail": None,
                            "started_at": None,
                            "completed_at": None,
                        }
                    )
                )
            else:
                items.append(item)
        if not retried:
            raise AuthoringWorkflowError("no generation target was retried")
        return self._save_generation_job(
            job.model_copy(
                update={
                    "state": GenerationJobStatus.QUEUED,
                    "items": items,
                    "cancel_requested": False,
                    "started_at": None,
                    "completed_at": None,
                    "remote_consent": (
                        remote_consent
                        if job.provider == DiscoveryMethod.REMOTE
                        else job.remote_consent
                    ),
                }
            )
        )

    def run_generation_job(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringGenerationJob:
        with self._generation_job_lock(job_id):
            return self._run_generation_job_locked(dataset, job_id=job_id)

    def _run_generation_job_locked(
        self, dataset: AuthoringDataset, *, job_id: str
    ) -> AuthoringGenerationJob:
        """Run one persisted job synchronously for a background worker.

        State is committed before and after every target, so a client can close
        and reopen the modal at any time.  Cancellation takes effect between
        model calls; an in-flight provider request is never force-killed.
        """

        job = self.get_generation_job(dataset, job_id)
        if job.state in {
            GenerationJobStatus.COMPLETED,
            GenerationJobStatus.PARTIAL,
            GenerationJobStatus.FAILED,
            GenerationJobStatus.CANCELLED,
        }:
            return job
        if job.cancel_requested:
            return self._cancel_remaining_generation_items(job)
        # A restart can leave a provider call with an unknown outcome.  Never
        # replay that call automatically.  Recover a fully persisted candidate
        # as success; otherwise fail the item and require an explicit retry.
        # This is deliberately at-most-once across automatic recovery.
        if any(item.state == GenerationJobItemState.RUNNING for item in job.items):
            recovered_at = datetime.now(UTC)
            recovered_items: list[GenerationJobItem] = []
            for item in job.items:
                if item.state != GenerationJobItemState.RUNNING:
                    recovered_items.append(item)
                    continue
                candidate = self._generation_candidate_if_present(dataset, item)
                if candidate is not None and candidate.answer_evidence is not None:
                    recovered_items.append(
                        item.model_copy(
                            update={
                                "state": GenerationJobItemState.SUCCEEDED,
                                "candidate_id": candidate.candidate_id,
                                "completed_at": recovered_at,
                                "error_code": None,
                                "error_detail": None,
                            }
                        )
                    )
                else:
                    recovered_items.append(
                        item.model_copy(
                            update={
                                "state": GenerationJobItemState.FAILED,
                                "completed_at": recovered_at,
                                "error_code": "generation_interrupted_unknown_outcome",
                                "error_detail": (
                                    "generation was interrupted during a provider call; "
                                    "explicit retry is required to avoid automatic duplicate calls"
                                ),
                            }
                        )
                    )
            job = self._save_generation_job(
                job.model_copy(
                    update={
                        "state": GenerationJobStatus.QUEUED,
                        "items": recovered_items,
                    }
                )
            )
        job = self._save_generation_job(
            job.model_copy(
                update={
                    "state": GenerationJobStatus.RUNNING,
                    "started_at": job.started_at or datetime.now(UTC),
                }
            )
        )
        for index, item in enumerate(job.items):
            job = self.get_generation_job(dataset, job_id)
            if job.cancel_requested:
                return self._cancel_remaining_generation_items(job)
            item = job.items[index]
            if item.state != GenerationJobItemState.PENDING:
                continue
            started_at = datetime.now(UTC)
            candidate_id = item.candidate_id or _stable_id(
                "candidate",
                {
                    "authoring_dataset_id": dataset.authoring_dataset_id,
                    "job_id": job.job_id,
                    "target_id": item.target_id,
                },
            )
            running = item.model_copy(
                update={
                    "state": GenerationJobItemState.RUNNING,
                    "attempts": item.attempts + 1,
                    "candidate_id": candidate_id,
                    "started_at": started_at,
                    "completed_at": None,
                }
            )
            job = self._replace_generation_job_item(job, index, running)
            try:
                self._require_generation_eligible_target(
                    self.store.get(dataset.authoring_dataset_id), running.target_id
                )
                current_dataset = self.store.get(dataset.authoring_dataset_id)
                candidate = self._generation_candidate_if_present(
                    current_dataset, running
                )
                if candidate is None:
                    candidate = self.generate_question_and_answer(
                        current_dataset,
                        target_id=running.target_id,
                        provider=job.provider,
                        seed=job.seed,
                        remote_consent=job.remote_consent,
                        timeout_seconds=job.timeout_seconds,
                        candidate_id=candidate_id,
                    )
                elif candidate.answer_evidence is None:
                    candidate = self.generate_answer_evidence(
                        current_dataset,
                        candidate_id=candidate.candidate_id,
                        provider=job.provider,
                        seed=job.seed,
                        remote_consent=job.remote_consent,
                        timeout_seconds=job.timeout_seconds,
                        expected_candidate_version=candidate.version,
                    )
                completed = running.model_copy(
                    update={
                        "state": GenerationJobItemState.SUCCEEDED,
                        "candidate_id": candidate.candidate_id,
                        "completed_at": datetime.now(UTC),
                    }
                )
            except Exception as exc:  # persisted diagnostics are part of recovery
                code, detail = self._generation_failure(exc)
                completed = running.model_copy(
                    update={
                        "state": GenerationJobItemState.FAILED,
                        "error_code": code,
                        "error_detail": detail,
                        "completed_at": datetime.now(UTC),
                    }
                )
            # Reload after the provider call so a concurrent cancellation
            # request is not overwritten by the stale pre-call job snapshot.
            current = self.get_generation_job(dataset, job_id)
            self._replace_generation_job_item(current, index, completed)
        job = self.get_generation_job(dataset, job_id)
        return self._complete_generation_job(job)

    def _generation_candidate_if_present(
        self, dataset: AuthoringDataset, item: GenerationJobItem
    ) -> QuestionCandidate | None:
        if item.candidate_id is None:
            return None
        path = self.store.candidate_path(
            dataset.authoring_dataset_id, item.candidate_id
        )
        if not path.is_file():
            return None
        candidate = self.get_candidate(dataset, item.candidate_id)
        if candidate.target_id != item.target_id:
            raise AuthoringWorkflowError(
                "generation item candidate belongs to a different target"
            )
        return candidate

    def _save_generation_job(self, job: AuthoringGenerationJob) -> AuthoringGenerationJob:
        self.store.save_model(
            self.store.generation_job_path(job.authoring_dataset_id, job.job_id), job
        )
        return job

    def _replace_generation_job_item(
        self,
        job: AuthoringGenerationJob,
        index: int,
        item: GenerationJobItem,
    ) -> AuthoringGenerationJob:
        values = list(job.items)
        values[index] = item
        return self._save_generation_job(job.model_copy(update={"items": values}))

    def _cancel_remaining_generation_items(
        self, job: AuthoringGenerationJob
    ) -> AuthoringGenerationJob:
        now = datetime.now(UTC)
        return self._save_generation_job(
            job.model_copy(
                update={
                    "state": GenerationJobStatus.CANCELLED,
                    "completed_at": now,
                    "items": [
                        item.model_copy(
                            update={
                                "state": GenerationJobItemState.CANCELLED,
                                "completed_at": now,
                            }
                        )
                        if item.state == GenerationJobItemState.PENDING
                        else item
                        for item in job.items
                    ],
                }
            )
        )

    def _complete_generation_job(self, job: AuthoringGenerationJob) -> AuthoringGenerationJob:
        if job.cancel_requested:
            return self._cancel_remaining_generation_items(job)
        succeeded = sum(item.state == GenerationJobItemState.SUCCEEDED for item in job.items)
        failed = sum(item.state == GenerationJobItemState.FAILED for item in job.items)
        state = (
            GenerationJobStatus.COMPLETED
            if succeeded == len(job.items)
            else GenerationJobStatus.PARTIAL
            if succeeded and failed
            else GenerationJobStatus.FAILED
        )
        return self._save_generation_job(
            job.model_copy(update={"state": state, "completed_at": datetime.now(UTC)})
        )

    @staticmethod
    def _generation_failure(exc: Exception) -> tuple[str, str]:
        detail = str(exc).strip() or exc.__class__.__name__
        if isinstance(exc, QualityInputsChanged):
            return "quality_inputs_changed", detail
        if isinstance(exc, ProposalProviderError):
            return exc.code, detail
        if isinstance(exc, AuthoringWorkflowError):
            if "not generation-eligible" in detail:
                return "target_not_generation_eligible", detail
            if "formal validation" in detail or "gate" in detail:
                return "proposal_validation_failed", detail
            if "target" in detail:
                return "target_unavailable", detail
            return "proposal_contract_failed", detail
        return "unexpected_generation_error", detail

    def register_representability_profile(
        self,
        dataset: AuthoringDataset,
        *,
        profile_id: str,
        system_id: str,
        adapter_id: str,
        execution_profile_digest: str,
        runtime_map: dict[str, Any],
    ) -> EvidenceRepresentabilityProfile:
        """Persist a content-free, Gold-independent canonical/runtime map.

        The input is the public provenance bridge contract, not an Adapter
        implementation type. Authoring retains only identifiers, coverage, and
        spans needed to diagnose whether approved canonical evidence is
        observable under the declared execution profile.
        """

        self._require_analyzed(dataset)
        if runtime_map.get("schema_version") != 1:
            raise AuthoringWorkflowError("unsupported runtime provenance map schema")
        if not dataset.document_id:
            raise AuthoringWorkflowError("analyzed source has no document ID")
        documents = runtime_map.get("documents")
        runtime_chunks = runtime_map.get("runtime_chunks")
        reverse = runtime_map.get("object_to_runtime_chunks")
        if not isinstance(documents, dict) or not isinstance(runtime_chunks, dict) or not isinstance(reverse, dict):
            raise AuthoringWorkflowError("runtime provenance map is incomplete")
        document = documents.get(dataset.document_id)
        if not isinstance(document, dict):
            raise AuthoringWorkflowError("runtime provenance map does not contain the canonical document")
        if document.get("canonical_digest") != self._canonical_digest(dataset):
            raise AuthoringWorkflowError("runtime provenance map canonical digest mismatch")

        normalized: dict[str, list[RuntimeEvidenceCoverage]] = {}
        for object_id, raw_edges in sorted(reverse.items()):
            if not isinstance(object_id, str) or not isinstance(raw_edges, list):
                raise AuthoringWorkflowError("runtime provenance reverse map is invalid")
            edges: list[RuntimeEvidenceCoverage] = []
            for raw_edge in raw_edges:
                if not isinstance(raw_edge, dict):
                    raise AuthoringWorkflowError("runtime provenance edge is invalid")
                try:
                    edge = RuntimeEvidenceCoverage.model_validate(raw_edge)
                except ValueError as exc:
                    raise AuthoringWorkflowError(f"runtime provenance edge is invalid: {exc}") from exc
                raw_chunk = runtime_chunks.get(edge.runtime_chunk_id)
                if not isinstance(raw_chunk, dict):
                    raise AuthoringWorkflowError("runtime provenance edge cites an unknown chunk")
                forward_objects = raw_chunk.get("canonical_objects")
                if not isinstance(forward_objects, list) or not any(
                    isinstance(item, dict)
                    and item.get("object_id") == object_id
                    and item.get("coverage") == edge.coverage
                    and item.get("overlap_span") == edge.overlap_span
                    for item in forward_objects
                ):
                    raise AuthoringWorkflowError("runtime provenance map does not round-trip")
                edges.append(edge)
            normalized[object_id] = sorted(
                edges,
                key=lambda item: (
                    item.runtime_chunk_id,
                    item.coverage,
                    item.overlap_span.get("start", -1),
                    item.overlap_span.get("end", -1),
                ),
            )

        status_counts = Counter(
            str(value.get("provenance_status", "missing"))
            for value in runtime_chunks.values()
            if isinstance(value, dict)
        )
        profile = EvidenceRepresentabilityProfile(
            profile_id=profile_id,
            system_id=system_id,
            adapter_id=adapter_id,
            execution_profile_digest=execution_profile_digest,
            provenance_map_digest=_json_digest(runtime_map),
            canonical_digest=self._canonical_digest(dataset),
            document_id=dataset.document_id,
            runtime_chunk_count=len(runtime_chunks),
            runtime_status_counts=dict(sorted(status_counts.items())),
            object_to_runtime_chunks=normalized,
        )
        self.store.save_model(
            self.store.representability_profile_path(
                dataset.authoring_dataset_id, profile.profile_id
            ),
            profile,
        )
        return profile

    def list_representability_profiles(
        self, dataset: AuthoringDataset
    ) -> list[EvidenceRepresentabilityProfile]:
        root = self.store.workspace(dataset.authoring_dataset_id) / "diagnostics" / "representability"
        if not root.is_dir():
            return []
        profiles = [
            self.store.load_model(path, EvidenceRepresentabilityProfile)
            for path in sorted(root.glob("*.json"))
        ]
        for profile in profiles:
            if (
                profile.canonical_digest != self._canonical_digest(dataset)
                or profile.document_id != dataset.document_id
            ):
                raise AuthoringWorkflowError("representability profile belongs to a different frozen source")
        return profiles

    def _check_candidate_revisions(
        self, dataset: AuthoringDataset, candidate: QuestionCandidate
    ) -> None:
        """A mutable candidate cannot replace missing authoritative revisions."""
        dataset_id = dataset.authoring_dataset_id
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        self.ledger.current_case(dataset_id, case_id)
        if candidate.answer_evidence is not None:
            self.ledger.current_gold(dataset_id, self.ledger.gold_id_for_case(case_id))

    def _create_ledger_case(
        self, dataset: AuthoringDataset, candidate: QuestionCandidate, editor: str
    ) -> None:
        self.ledger.ensure_dataset(dataset)
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        draft = self.ledger.case_draft_from_candidate(
            dataset,
            candidate,
            case_id=case_id,
            origin=self.ledger.proposal_origin(
                dataset, candidate.generation_method, candidate.provider_metadata
            ),
        )
        self.ledger.create_case(
            dataset,
            draft=draft,
            actor=editor,
            reason="create Case draft from DOCX Authoring question",
        )

    def _record_ledger_resolution(
        self,
        dataset: AuthoringDataset,
        resolved: QuestionCandidate,
        editor: str,
    ) -> None:
        """Create/revise independent Gold and propose it only after gates pass."""

        if resolved.answer_evidence is None:
            raise AuthoringWorkflowError("resolved candidate is missing answer/evidence")
        case_id = self.ledger.case_id_for_candidate(resolved.candidate_id)
        case = self.ledger.current_case(dataset.authoring_dataset_id, case_id)
        if resolved.state == CandidateState.REVIEW_REQUIRED and case.lifecycle in {
            LifecycleState.DRAFT,
            LifecycleState.REJECTED,
        }:
            case = self.ledger.propose_case(
                dataset,
                case_id=case_id,
                actor=case.actor,
                reason="propose source-grounded Case after answer/evidence gates",
            )
        gold_id = self.ledger.gold_id_for_case(case_id)
        payload = self.ledger.gold_payload_from_candidate(resolved.answer_evidence)
        origin = self.ledger.proposal_origin(
            dataset,
            resolved.answer_evidence.resolution_method,
            resolved.answer_evidence.provider_metadata,
        )
        if self.ledger.gold_history(dataset.authoring_dataset_id, gold_id):
            gold = self.ledger.revise_gold(
                dataset,
                gold_id=gold_id,
                payload=payload,
                actor=editor,
                proposal_origin=origin,
                reason="create a new Gold revision from answer/evidence resolution",
                case_revision=case,
            )
        else:
            gold = self.ledger.create_gold(
                dataset,
                gold_id=gold_id,
                case_revision=case,
                payload=payload,
                origin=origin,
                actor=editor,
                reason="create independent Gold draft from answer/evidence resolution",
            )
        if resolved.state == CandidateState.REVIEW_REQUIRED and gold.lifecycle == LifecycleState.DRAFT:
            self.ledger.propose_gold(
                dataset,
                gold_id=gold.gold_id,
                actor=gold.actor,
                reason="propose Gold after answer/evidence gates",
            )

    def _formal_accept(
        self,
        dataset: AuthoringDataset,
        candidate: QuestionCandidate,
        *,
        reviewer: str,
        note: str,
        quality_decision: HumanQualityDecisionInput,
    ) -> CandidateQualityAssessment:
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        gold_id = self.ledger.gold_id_for_case(case_id)
        case = self.ledger.current_case(dataset.authoring_dataset_id, case_id)
        gold = self.ledger.current_gold(dataset.authoring_dataset_id, gold_id)
        if reviewer in {case.actor, gold.actor}:
            raise AuthoringWorkflowError("author cannot approve their own Case or Gold")
        quality_assessment = self.record_human_quality_assessment(
            dataset,
            candidate_id=candidate.candidate_id,
            reviewer=reviewer,
            decision=quality_decision,
        )
        if not quality_assessment.human_release_eligible:
            raise AuthoringWorkflowError(
                "candidate cannot be approved without HUMAN_VERIFIED PASS on every quality dimension"
            )
        by_dimension = {item.dimension: item for item in quality_assessment.findings}
        try:
            self.ledger.record_review(
                dataset.authoring_dataset_id,
                target_kind=TargetKind.CASE,
                reviewed_revision_id=case.case_revision_id,
                reviewer=reviewer,
                decision=ReviewDecision.APPROVE,
                checklist={
                    "question_natural": by_dimension[QualityDimension.QUESTION_NATURALNESS].judgment == AssessmentResult.PASS,
                    "ambiguity_checked": by_dimension[QualityDimension.QUESTION_AMBIGUITY_SCOPE].judgment == AssessmentResult.PASS,
                    "evidence_dependency_checked": by_dimension[QualityDimension.QUESTION_EVIDENCE_DEPENDENCY].judgment == AssessmentResult.PASS,
                    "capability_matches_question": by_dimension[QualityDimension.CAPABILITY_QUESTION_TYPE].judgment == AssessmentResult.PASS,
                    "case_ready": True,
                },
                quality_decision=quality_assessment,
                comments="\n".join(item for item in (note, quality_assessment.overall_reason) if item),
            )
            self.ledger.record_review(
                dataset.authoring_dataset_id,
                target_kind=TargetKind.GOLD,
                reviewed_revision_id=gold.gold_revision_id,
                reviewer=reviewer,
                decision=ReviewDecision.APPROVE,
                checklist={
                    "answer_correct": by_dimension[QualityDimension.ANSWER_CORRECTNESS].judgment == AssessmentResult.PASS,
                    "answer_granularity_checked": by_dimension[QualityDimension.ANSWER_GRANULARITY].judgment == AssessmentResult.PASS,
                    "evidence_support_checked": by_dimension[QualityDimension.EVIDENCE_SUPPORT].judgment == AssessmentResult.PASS,
                    "evidence_granularity_checked": by_dimension[QualityDimension.EVIDENCE_GRANULARITY].judgment == AssessmentResult.PASS,
                    "evidence_complete": quality_assessment.evidence_complete is True,
                    "evidence_logic_checked": by_dimension[QualityDimension.EVIDENCE_LOGIC_REPRESENTABILITY].judgment == AssessmentResult.PASS,
                    "mses_checked": True,
                    "answer_grounded": True,
                },
                quality_decision=quality_assessment,
                comments="\n".join(item for item in (note, quality_assessment.overall_reason) if item),
            )
            reviewed_case = self.ledger.mark_reviewed(
                dataset,
                target_kind=TargetKind.CASE,
                revision_id=case.case_revision_id,
                actor=case.actor,
                reason="reviewer accepted Case",
            )
            reviewed_gold = self.ledger.mark_reviewed(
                dataset,
                target_kind=TargetKind.GOLD,
                revision_id=gold.gold_revision_id,
                actor=gold.actor,
                reason="reviewer accepted Gold",
            )
            approved_case = self.ledger.approve(
                dataset,
                target_kind=TargetKind.CASE,
                revision_id=reviewed_case.case_revision_id,  # type: ignore[union-attr]
                approver=reviewer,
                role=ActorRole.REVIEWER,
                reason="reviewer approval after checklist review",
            )
            approved_gold = self.ledger.approve(
                dataset,
                target_kind=TargetKind.GOLD,
                revision_id=reviewed_gold.gold_revision_id,  # type: ignore[union-attr]
                approver=reviewer,
                role=ActorRole.REVIEWER,
                reason="reviewer approval after checklist review",
            )
            # Approval appends lifecycle revisions. Bind the release authority
            # to those exact current revision IDs rather than merely reusing a
            # decision made against the proposed parents.
            quality_assessment = self.record_human_quality_assessment(
                dataset,
                candidate_id=candidate.candidate_id,
                reviewer=reviewer,
                decision=quality_decision,
            )
            self.ledger.record_review(
                dataset.authoring_dataset_id,
                target_kind=TargetKind.CASE,
                reviewed_revision_id=approved_case.case_revision_id,  # type: ignore[union-attr]
                reviewer=reviewer,
                decision=ReviewDecision.APPROVE,
                checklist={
                    "exact_payload_quality_pass": quality_assessment.human_release_eligible,
                    "question_natural": by_dimension[QualityDimension.QUESTION_NATURALNESS].judgment == AssessmentResult.PASS,
                    "ambiguity_checked": by_dimension[QualityDimension.QUESTION_AMBIGUITY_SCOPE].judgment == AssessmentResult.PASS,
                    "evidence_dependency_checked": by_dimension[QualityDimension.QUESTION_EVIDENCE_DEPENDENCY].judgment == AssessmentResult.PASS,
                    "capability_matches_question": by_dimension[QualityDimension.CAPABILITY_QUESTION_TYPE].judgment == AssessmentResult.PASS,
                },
                quality_decision=quality_assessment,
                comments="exact approved Case payload confirmation",
            )
            self.ledger.record_review(
                dataset.authoring_dataset_id,
                target_kind=TargetKind.GOLD,
                reviewed_revision_id=approved_gold.gold_revision_id,  # type: ignore[union-attr]
                reviewer=reviewer,
                decision=ReviewDecision.APPROVE,
                checklist={
                    "exact_payload_quality_pass": quality_assessment.human_release_eligible,
                    "answer_correct": by_dimension[QualityDimension.ANSWER_CORRECTNESS].judgment == AssessmentResult.PASS,
                    "evidence_support_checked": by_dimension[QualityDimension.EVIDENCE_SUPPORT].judgment == AssessmentResult.PASS,
                    "evidence_complete": quality_assessment.evidence_complete is True,
                    "evidence_logic_checked": by_dimension[QualityDimension.EVIDENCE_LOGIC_REPRESENTABILITY].judgment == AssessmentResult.PASS,
                },
                quality_decision=quality_assessment,
                comments="exact approved Gold payload confirmation",
            )
        except ValueError as exc:
            raise AuthoringWorkflowError(f"formal ledger approval failed: {exc}") from exc
        return quality_assessment

    def _formal_reject(self, dataset: AuthoringDataset, candidate: QuestionCandidate, *, reviewer: str, note: str) -> None:
        case_id = self.ledger.case_id_for_candidate(candidate.candidate_id)
        case = self.ledger.current_case(dataset.authoring_dataset_id, case_id)
        try:
            if case.lifecycle == LifecycleState.DRAFT:
                case = self.ledger.propose_case(dataset, case_id=case_id, actor=case.actor, reason="submit Case for rejection review")
            self.ledger.reject(dataset, target_kind=TargetKind.CASE, revision_id=case.case_revision_id, reviewer=reviewer, reason=note or "reviewer rejected Case")
            gold_id = self.ledger.gold_id_for_case(case_id)
            history = self.ledger.gold_history(dataset.authoring_dataset_id, gold_id)
            if history:
                gold = history[-1]
                if gold.lifecycle == LifecycleState.DRAFT:
                    gold = self.ledger.propose_gold(dataset, gold_id=gold.gold_id, actor=gold.actor, reason="submit Gold for rejection review")
                if gold.lifecycle in {LifecycleState.PROPOSED, LifecycleState.REVIEWED}:
                    self.ledger.reject(dataset, target_kind=TargetKind.GOLD, revision_id=gold.gold_revision_id, reviewer=reviewer, reason=note or "reviewer rejected Gold")
        except ValueError as exc:
            raise AuthoringWorkflowError(f"formal ledger rejection failed: {exc}") from exc

    def _record_requested_changes(
        self,
        dataset: AuthoringDataset,
        revision: CaseRevision | GoldRevision,
        reviewer: str,
        note: str,
    ) -> None:
        # An author may continue editing. The revision and edit history record
        # that action, but it cannot count as an independent review.
        if reviewer == revision.actor:
            return
        is_case = isinstance(revision, CaseRevision)
        self.ledger.record_review(
            dataset.authoring_dataset_id,
            target_kind=TargetKind.CASE if is_case else TargetKind.GOLD,
            reviewed_revision_id=revision.case_revision_id
            if is_case
            else revision.gold_revision_id,
            reviewer=reviewer,
            decision=ReviewDecision.REQUEST_CHANGES,
            comments=note,
        )

    def _formal_edit(
        self,
        dataset: AuthoringDataset,
        previous: QuestionCandidate,
        updated: QuestionCandidate,
        *,
        reviewer: str,
        note: str,
    ) -> None:
        case_id = self.ledger.case_id_for_candidate(previous.candidate_id)
        case = self.ledger.current_case(dataset.authoring_dataset_id, case_id)
        try:
            if case.lifecycle == LifecycleState.DRAFT:
                case = self.ledger.propose_case(
                    dataset,
                    case_id=case_id,
                    actor=case.actor,
                    reason="submit Case for requested-change review",
                )
            self._record_requested_changes(dataset, case, reviewer, note)
            draft = self.ledger.case_draft_from_candidate(
                dataset, updated, case_id=case_id, origin=case.draft.origin
            )
            new_case = self.ledger.revise_case(
                dataset,
                case_id=case_id,
                draft=draft,
                actor=reviewer if draft != case.draft else case.actor,
                reason="apply reviewer-requested Case changes",
            )
            gold_id = self.ledger.gold_id_for_case(case_id)
            if updated.answer_evidence is not None:
                payload = self.ledger.gold_payload_from_candidate(
                    updated.answer_evidence
                )
                gold_history = self.ledger.gold_history(
                    dataset.authoring_dataset_id, gold_id
                )
                if gold_history:
                    gold = gold_history[-1]
                    if gold.lifecycle == LifecycleState.DRAFT:
                        gold = self.ledger.propose_gold(
                            dataset,
                            gold_id=gold_id,
                            actor=gold.actor,
                            reason="submit Gold for requested-change review",
                        )
                    self._record_requested_changes(dataset, gold, reviewer, note)
                    gold = self.ledger.revise_gold(
                        dataset,
                        gold_id=gold_id,
                        payload=payload,
                        actor=reviewer,
                        reason="apply reviewer-requested Gold changes",
                        case_revision=new_case,
                    )
                else:
                    gold = self.ledger.create_gold(
                        dataset,
                        gold_id=gold_id,
                        case_revision=new_case,
                        payload=payload,
                        origin=self.ledger.proposal_origin(
                            dataset,
                            updated.answer_evidence.resolution_method,
                            updated.answer_evidence.provider_metadata,
                        ),
                        actor=reviewer,
                        reason="create Gold revision after Case edit",
                    )
                if updated.state == CandidateState.REVIEW_REQUIRED:
                    self.ledger.propose_case(
                        dataset,
                        case_id=case_id,
                        actor=new_case.actor,
                        reason="re-propose edited Case",
                    )
                    if gold.lifecycle == LifecycleState.DRAFT:
                        self.ledger.propose_gold(
                            dataset,
                            gold_id=gold_id,
                            actor=gold.actor,
                            reason="re-propose edited Gold",
                        )
        except ValueError as exc:
            raise AuthoringWorkflowError(f"formal ledger edit failed: {exc}") from exc

    def _rule_targets(self, dataset: AuthoringDataset, records: list[dict[str, Any]]) -> list[BenchmarkTargetCandidate]:
        digest = self._canonical_digest(dataset)
        by_id = {str(record["object_id"]): record for record in records}
        values: list[BenchmarkTargetCandidate] = []
        # Preserve every proposal for diagnosis.  Structural blocks are
        # classified as rejected by Target Admission instead of disappearing
        # before the quality funnel can account for them.
        blocks = [
            record
            for record in records
            if record.get("object_type") == "block"
            and str(record.get("canonical_value") or "").strip()
        ]
        for record in blocks:
            flags: list[str] = [] if record.get("status") == "supported" else ["partial_source_representation"]
            capability = "single_document_retrieval"
            text = str(record["canonical_value"])
            if _VERSION_AUTHORITY_PATTERN.search(text):
                capability = "version_or_authority_relation"
            values.append(self._target_value(dataset, digest=digest, capability=capability, source_ids=[str(record["object_id"])], route=["section", "text"], flags=flags, confidence=0.75, rationale="deterministic body-block discovery"))
        # Logical cells are the Platform's table-evidence atoms. Physical
        # cells remain in the Catalog as merge/topology proof and must not be
        # selected as independent Gold.
        cells = [
            record
            for record in records
            if record.get("object_type") == "logical_cell"
            and str(record.get("canonical_value", "")).strip()
        ]
        cells_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for cell in cells:
            cells_by_table[str(cell["table_id"])].append(cell)
        for table_cells in cells_by_table.values():
            ordered_cells = sorted(table_cells, key=self._cell_position)
            min_row = min(self._cell_position(item)[0] for item in ordered_cells)
            min_column = min(self._cell_position(item)[1] for item in ordered_cells)
            # A raw header such as "value" does not make a useful authoring
            # target by itself.  Prefer a data-row cell and carry its visible
            # column/row context with it so question and answer proposals can
            # be understood without relying on opaque canonical IDs.
            data_cells = [
                item
                for item in ordered_cells
                if self._cell_position(item)[0] > min_row
            ] or ordered_cells
            for cell in data_cells:
                row, column = self._cell_position(cell)
                column_headers = [
                    item for item in ordered_cells
                    if self._cell_position(item)[1] == column
                    and self._cell_position(item)[0] < row
                ]
                row_headers = [
                    item for item in ordered_cells
                    if self._cell_position(item)[0] == row
                    and min_column <= self._cell_position(item)[1] < column
                ]
                # Carry only the nearest visible labels.  They disambiguate
                # the value but are not themselves the answer/Gold atom.
                context_records = column_headers[-2:] + row_headers[:1]
                source_records = context_records + [cell]
                source_ids = list(dict.fromkeys(str(item["object_id"]) for item in source_records))
                flags = []
                if any(item.get("status") != "supported" for item in source_records):
                    flags.append("partial_source_representation")
                elif any(item.get("gold_evidence_eligible") is False for item in source_records):
                    flags.append("gold_evidence_prohibited")
                same_table = [str(other["object_id"]) for other in ordered_cells if str(other["object_id"]) not in source_ids]
                values.append(self._target_value(dataset, digest=digest, capability="table_lookup", source_ids=source_ids, primary_ids=[str(cell["object_id"])], context_ids=[str(item["object_id"]) for item in context_records], route=["table", "row", "cell"], distractors=same_table[:6], flags=flags, confidence=0.85, rationale="deterministic table data-cell discovery with visible header context"))
        token_occurrences: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for block in (item for item in blocks if _eligible_rule_body_block(item)):
            for token in _tokens(str(block["canonical_value"])):
                token_occurrences[token].append(block)
        for occurrences in token_occurrences.values():
            section_ids = {str(item.get("structural_locator", {}).get("section_id", "")) for item in occurrences}
            if len(occurrences) >= 2 and len(section_ids) >= 2:
                source_ids = sorted({str(item["object_id"]) for item in occurrences})[:3]
                values.append(self._target_value(dataset, digest=digest, capability="cross_section_relation", source_ids=source_ids, route=["section", "text", "cross_section"], flags=["requires_question_review"], confidence=0.55, rationale="repeated entity/value across sections"))
        for table_id, table_cells in cells_by_table.items():
            if len(table_cells) >= 2:
                values.append(self._target_value(dataset, digest=digest, capability="negative_candidate", source_ids=[str(table_cells[0]["object_id"])], route=["table", "negative"], distractors=[str(item["object_id"]) for item in table_cells[1:5]], flags=["requires_manual_absence_proof"], confidence=0.4, rationale="plausible near-miss negative from sibling table cells"))
        for record in records:
            if record.get("object_type") in {"equation", "figure", "embedded_object", "note"}:
                values.append(self._target_value(dataset, digest=digest, capability=f"{record['object_type']}_diagnostic", source_ids=[str(record["object_id"])], route=[str(record["object_type"])], flags=["partial_source_representation"] if record.get("status") != "supported" else [], confidence=0.3, rationale="rich-object diagnostic discovery"))
        return values

    def _ollama_targets(
        self,
        dataset: AuthoringDataset,
        records: list[dict[str, Any]],
        *,
        seed: int,
        timeout_seconds: float = 60.0,
    ) -> list[BenchmarkTargetCandidate]:
        # Some DOCX cells and paragraphs are very large. Sending the first
        # 100 raw records can overflow a local model context window, which
        # makes a healthy model look unavailable and leaves a rule-only
        # discovery snapshot behind. Discovery needs source-cited excerpts,
        # not every byte of the document.
        source = self._source_subset(
            dataset,
            [str(record["object_id"]) for record in records if record.get("status") == "supported"],
            max_items=28,
            max_value_chars=600,
            include_witness=False,
        )
        prompt = (
            "Propose structure-grounded RAG benchmark targets. Return JSON {targets:[{capability,source_object_ids,retrieval_route,distractor_object_ids,confidence,rationale}]}. "
            "Every cited object ID must be from SOURCE JSON. Do not include questions or answers. Do not enforce quotas."
        )
        provider = self._configured_proposal_provider(
            LLMStage.TARGET_DISCOVERY, DiscoveryMethod.OLLAMA,
            remote_consent=False, timeout_seconds=timeout_seconds,
        )
        value = provider.propose(task="target_discovery", source=source, prompt=prompt, seed=seed)
        return self._proposal_targets(dataset, value, provider=DiscoveryMethod.OLLAMA)

    def _remote_targets(
        self,
        dataset: AuthoringDataset,
        records: list[dict[str, Any]],
        *,
        seed: int,
        timeout_seconds: float,
    ) -> list[BenchmarkTargetCandidate]:
        source = self._source_subset(dataset, [str(record["object_id"]) for record in records if record.get("status") == "supported"][:100])
        prompt = "Propose only source-cited RAG benchmark targets as JSON {targets:[...]}; do not generate answers."
        provider = self._configured_proposal_provider(
            LLMStage.TARGET_DISCOVERY, DiscoveryMethod.REMOTE,
            remote_consent=True, timeout_seconds=timeout_seconds,
        )
        value = provider.propose(task="target_discovery", source=source, prompt=prompt, seed=seed)
        return self._proposal_targets(dataset, value, provider=DiscoveryMethod.REMOTE)

    def _proposal_targets(
        self, dataset: AuthoringDataset, value: dict[str, Any], *, provider: DiscoveryMethod
    ) -> list[BenchmarkTargetCandidate]:
        raw_targets = value.get("targets")
        if not isinstance(raw_targets, list):
            raise AuthoringWorkflowError("target proposal must contain a targets array")
        records = {str(record["object_id"]): record for record in self._records(dataset.authoring_dataset_id)}
        values: list[BenchmarkTargetCandidate] = []
        for raw in raw_targets:
            if not isinstance(raw, dict):
                continue
            source_ids = raw.get("source_object_ids")
            if not isinstance(source_ids, list) or not source_ids or not all(isinstance(item, str) for item in source_ids):
                continue
            invalid = sorted(set(source_ids).difference(records))
            flags = ["invalid_model_citation"] if invalid else []
            capability = raw.get("capability") if isinstance(raw.get("capability"), str) else "model_proposed"
            route = raw.get("retrieval_route") if isinstance(raw.get("retrieval_route"), list) else ["source"]
            distractors = raw.get("distractor_object_ids") if isinstance(raw.get("distractor_object_ids"), list) else []
            values.append(self._target_value(dataset, digest=self._canonical_digest(dataset), capability=capability, source_ids=source_ids, route=[str(item) for item in route], distractors=[str(item) for item in distractors if str(item) in records], flags=flags, confidence=float(raw.get("confidence", 0.5)) if isinstance(raw.get("confidence", 0.5), (int, float)) else 0.5, rationale=str(raw.get("rationale", "model proposal")), method=provider))
        return values

    def _proposal(
        self,
        *,
        task: str,
        source: list[dict[str, Any]],
        prompt: str,
        seed: int,
        provider: DiscoveryMethod,
        remote_consent: bool,
        timeout_seconds: float = 60.0,
    ) -> tuple[dict[str, Any], dict[str, Any], DiscoveryMethod]:
        stage = {
            "question_generation": LLMStage.QUESTION_GENERATION,
            "answer_evidence_resolution": LLMStage.ANSWER_EVIDENCE,
        }[task]
        selected = self._configured_proposal_provider(
            stage, provider, remote_consent=remote_consent, timeout_seconds=timeout_seconds
        )
        value = selected.propose(task=task, source=source, prompt=prompt, seed=seed)
        return value, provider_metadata(selected, prompt=prompt, seed=seed), provider

    def _configured_proposal_provider(
        self,
        stage: LLMStage,
        method: DiscoveryMethod,
        *,
        remote_consent: bool,
        timeout_seconds: float,
    ) -> StructuredProposalProvider:
        if method not in {DiscoveryMethod.OLLAMA, DiscoveryMethod.REMOTE}:
            raise AuthoringWorkflowError("model proposals require Ollama or a remote provider")
        if method == DiscoveryMethod.REMOTE and remote_consent is not True:
            raise AuthoringWorkflowError("remote generation requires explicit UI consent")
        if self.llm_configuration is not None:
            try:
                bound = self.llm_configuration.build_provider(
                    stage, requested=method.value, remote_consent=remote_consent,
                    timeout_seconds=timeout_seconds, secret_store=self.secret_store,
                )
            except (KeyError, OSError, RuntimeError, StopIteration, ValueError):
                raise ProposalProviderError(
                    "configured proposal provider is unavailable", "provider_configuration"
                ) from None
            if bound is not None:
                return bound
        if method == DiscoveryMethod.OLLAMA:
            return LocalOllamaProvider(timeout_seconds=timeout_seconds)
        return ConfiguredRemoteProvider.from_environment(timeout_seconds=timeout_seconds)

    def _target_value(
        self,
        dataset: AuthoringDataset,
        *,
        digest: str,
        capability: str,
        source_ids: list[str],
        route: list[str],
        distractors: list[str] | None = None,
        flags: list[str] | None = None,
        confidence: float,
        rationale: str,
        method: DiscoveryMethod = DiscoveryMethod.RULE,
        primary_ids: list[str] | None = None,
        context_ids: list[str] | None = None,
    ) -> BenchmarkTargetCandidate:
        primary = sorted(set(primary_ids if primary_ids is not None else source_ids))
        context = sorted(set(context_ids or []).difference(primary))
        source = sorted(set(primary + context))
        identity = {
            "source_sha256": dataset.source.sha256,
            "canonical_digest": digest,
            "capability": capability,
            "primary": primary,
            "context": context,
            "route": route,
            "method": method.value,
            "policy_version": AUTHORING_QUALITY_POLICY_VERSION,
        }
        target_id = _stable_id("target", identity)
        revision_payload = {
            "target_id": target_id,
            "source_sha256": dataset.source.sha256,
            "canonical_digest": digest,
            "capability": capability,
            "primary_object_ids": primary,
            "context_object_ids": context,
            "retrieval_route": route,
            "discovery_method": method.value,
            "policy_version": AUTHORING_QUALITY_POLICY_VERSION,
        }
        return BenchmarkTargetCandidate(
            target_id=target_id,
            source_sha256=dataset.source.sha256,
            canonical_digest=digest,
            capability=capability,
            source_object_ids=source,
            primary_object_ids=primary,
            context_object_ids=context,
            retrieval_route=route,
            distractor_object_ids=sorted(set(distractors or [])),
            confidence=max(0, min(1, confidence)),
            discovery_method=method,
            flags=sorted(set(flags or [])),
            rationale=rationale,
            target_revision_digest=canonical_digest(revision_payload),
        )

    def _assess_target_snapshot(
        self,
        dataset: AuthoringDataset,
        targets: list[BenchmarkTargetCandidate],
        records: list[dict[str, Any]],
    ) -> list[BenchmarkTargetCandidate]:
        known = {str(record["object_id"]): record for record in records}
        table_cells: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            if record.get("object_type") == "logical_cell" and record.get("table_id"):
                table_cells[str(record["table_id"])].append(record)
        table_bounds = {
            table_id: (
                min(self._cell_position(item)[0] for item in values),
                min(self._cell_position(item)[1] for item in values),
                max(self._cell_position(item)[1] for item in values),
            )
            for table_id, values in table_cells.items()
        }
        return [
            self._structural_target_assessment(
                dataset, item, known, table_bounds=table_bounds
            )
            for item in targets
        ]

    def _structural_target_assessment(
        self,
        dataset: AuthoringDataset,
        target: BenchmarkTargetCandidate,
        records: dict[str, dict[str, Any]],
        *,
        table_bounds: dict[str, tuple[int, int, int]],
    ) -> BenchmarkTargetCandidate:
        if target.admission_assessments:
            return target
        if target.target_revision_digest is None:
            return target

        failures: set[str] = set()
        reviews: set[str] = set()
        primary = [records.get(item) for item in target.primary_object_ids]
        context = [records.get(item) for item in target.context_object_ids]
        missing_primary = [
            object_id
            for object_id, record in zip(target.primary_object_ids, primary)
            if record is None
        ]
        if missing_primary or not primary:
            failures.add("primary_object_missing")
        for record in (item for item in primary if item is not None):
            text = str(record.get("canonical_value") or record.get("witness") or "").strip()
            if record.get("status") != "supported":
                failures.add("primary_representation_not_supported")
            if record.get("gold_evidence_eligible") is False:
                failures.add("primary_gold_ineligible")
            if not text:
                failures.add("primary_value_empty")
            if _normalize(text) in _PLACEHOLDER_VALUES:
                failures.add("primary_placeholder")
            if _SELF_REFERENCE_ONLY_PATTERN.fullmatch(text):
                failures.add("primary_self_reference_label")
            if record.get("object_type") == "block" and not _eligible_rule_body_block(record):
                failures.add("primary_structural_block")

        missing_context = any(item is None for item in context)
        if missing_context or any(
            item is not None and item.get("status") != "supported" for item in context
        ):
            reviews.add("context_representation_unverified")

        if target.capability == "table_lookup":
            table_primary = [
                item
                for item in primary
                if item is not None and item.get("object_type") == "logical_cell"
            ]
            if len(table_primary) != 1 or len(primary) != 1:
                failures.add("table_primary_not_single_data_cell")
            elif table_primary:
                cell = table_primary[0]
                table_id = str(cell.get("table_id") or "")
                row, column = self._cell_position(cell)
                bounds = table_bounds.get(table_id)
                if bounds is not None:
                    min_row, min_column, max_column = bounds
                    if row == min_row:
                        failures.add("table_header_as_primary")
                    if column == min_column and max_column > min_column:
                        failures.add("table_row_label_as_primary")
                labels = [
                    str(item.get("canonical_value") or "").strip()
                    for item in context
                    if item is not None
                ]
                if not any(label and _normalize(label) not in _PLACEHOLDER_VALUES for label in labels):
                    reviews.add("table_context_insufficient")
        elif target.capability in {
            "cross_section_relation",
            "negative_candidate",
        } or "multi_hop" in target.capability:
            reviews.add("semantic_relation_requires_human")
        elif target.capability.endswith("_diagnostic"):
            reviews.add("rich_object_requires_human")
        elif target.capability not in {
            "single_document_retrieval",
            "version_or_authority_relation",
        }:
            reviews.add("capability_not_structurally_proven")

        if target.capability == "single_document_retrieval" and primary:
            visible = " ".join(
                str(item.get("canonical_value") or "")
                for item in primary
                if item is not None
            )
            meaningful = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]", "", visible)
            if len(meaningful) < 8:
                reviews.add("standalone_text_too_short")
        if target.capability == "version_or_authority_relation" and primary:
            visible = " ".join(
                str(item.get("canonical_value") or "")
                for item in primary
                if item is not None
            )
            if not _VERSION_AUTHORITY_PATTERN.search(visible):
                reviews.add("version_authority_relation_unproven")

        if failures:
            result = AssessmentResult.FAIL
            codes = tuple(sorted(failures | reviews))
            reason = "target failed deterministic admission: " + ", ".join(codes)
            confidence = AssessmentConfidence.HIGH
        elif reviews:
            result = AssessmentResult.REVIEW
            codes = tuple(sorted(reviews))
            reason = "target needs semantic or human admission: " + ", ".join(codes)
            confidence = AssessmentConfidence.MEDIUM
        else:
            result = AssessmentResult.PASS
            codes = ()
            reason = "target is a complete, Gold-eligible, structurally meaningful evidence atom"
            confidence = AssessmentConfidence.HIGH
        assessment = TargetAdmissionAssessment(
            assessment_id=_stable_id(
                "target-assessment",
                {
                    "target_revision_digest": target.target_revision_digest,
                    "policy_version": AUTHORING_QUALITY_POLICY_VERSION,
                    "result": result.value,
                    "reason_codes": codes,
                },
            ),
            target_revision_digest=target.target_revision_digest,
            assessment_result=result,
            reason_codes=codes,
            reason=reason,
            confidence=confidence,
            needs_human_review=result in {AssessmentResult.WARN, AssessmentResult.REVIEW},
            audit_method=AuditMethod.AUTOMATED_STRUCTURAL,
            assessor_identity="target-admission-policy",
        )
        return target.model_copy(update={"admission_assessments": [assessment]})

    def review_target_admission(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        decision: AssessmentResult,
        reviewer: str,
        reason: str,
    ) -> BenchmarkTargetCandidate:
        """Append an independent human decision for one pending target revision."""

        with self._editing(dataset) as current:
            return self._review_target_admission_locked(
                current,
                target_id=target_id,
                decision=decision,
                reviewer=reviewer,
                reason=reason,
            )

    def _review_target_admission_locked(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        decision: AssessmentResult,
        reviewer: str,
        reason: str,
    ) -> BenchmarkTargetCandidate:
        """Commit one target decision against the latest snapshot atomically."""

        if decision not in {AssessmentResult.PASS, AssessmentResult.FAIL}:
            raise AuthoringWorkflowError("human target decision must be PASS or FAIL")
        if not reviewer.strip() or not reason.strip():
            raise AuthoringWorkflowError("target reviewer and reason are required")
        target = self._target(dataset, target_id)
        self._require_pending_current_target(target)
        assessment = self._human_target_assessment(
            target,
            decision=decision,
            reviewer=reviewer,
            reason=reason,
        )
        updated = target.model_copy(
            update={"admission_assessments": [*target.admission_assessments, assessment]}
        )
        targets = {
            item.target_id: item for item in self.list_targets(dataset)
        }
        targets[target_id] = updated
        self._save_target_snapshot(dataset, [targets[key] for key in sorted(targets)])
        return updated

    def batch_admit_targets(
        self,
        dataset: AuthoringDataset,
        *,
        target_ids: list[str],
        reviewer: str,
        reason: str,
    ) -> list[BenchmarkTargetCandidate]:
        """Atomically append explicit human PASS decisions to pending targets.

        This is the Advanced-mode coverage operation. It does not make pending
        targets generation-eligible by mode alone: every selected revision gets
        its own durable HUMAN_VERIFIED assessment, and the whole batch is
        preflighted before the authoritative snapshot is replaced.
        """

        with self._editing(dataset) as current_dataset:
            normalized = [value.strip() for value in target_ids if value.strip()]
            if not normalized:
                raise AuthoringWorkflowError("at least one target is required")
            if len(normalized) != len(set(normalized)):
                raise AuthoringWorkflowError("target IDs must be unique")
            if len(normalized) > 50:
                raise AuthoringWorkflowError("at most 50 targets can be admitted at once")
            if not reviewer.strip() or not reason.strip():
                raise AuthoringWorkflowError("target reviewer and reason are required")

            targets = {item.target_id: item for item in self.list_targets(current_dataset)}
            selected: list[BenchmarkTargetCandidate] = []
            for target_id in normalized:
                target = targets.get(target_id)
                if target is None:
                    raise AuthoringWorkflowError(f"unknown target ID: {target_id}")
                self._require_pending_current_target(target)
                selected.append(target)

            updated: list[BenchmarkTargetCandidate] = []
            for target in selected:
                assessment = self._human_target_assessment(
                    target,
                    decision=AssessmentResult.PASS,
                    reviewer=reviewer,
                    reason=reason,
                )
                replacement = target.model_copy(
                    update={
                        "admission_assessments": [
                            *target.admission_assessments,
                            assessment,
                        ]
                    }
                )
                targets[target.target_id] = replacement
                updated.append(replacement)
            self._save_target_snapshot(current_dataset, [targets[key] for key in sorted(targets)])
            return updated

    def create_target_revision(
        self,
        dataset: AuthoringDataset,
        *,
        target_id: str,
        reviewer: str,
        reason: str,
    ) -> tuple[BenchmarkTargetCandidate, BenchmarkTargetCandidate]:
        """Create a pending successor without rewriting terminal audit history."""

        with self._editing(dataset) as current_dataset:
            if not reviewer.strip() or not reason.strip():
                raise AuthoringWorkflowError("revision reviewer and reason are required")
            targets = {item.target_id: item for item in self.list_targets(current_dataset)}
            original = targets.get(target_id)
            if original is None:
                raise AuthoringWorkflowError("unknown target ID")
            if original.admission_state not in {
                AdmissionState.ADMITTED,
                AdmissionState.REJECTED,
            }:
                raise CandidateConflictError(
                    "only a terminal target revision can be corrected"
                )
            if original.superseded_by_target_id is not None:
                raise CandidateConflictError(
                    "target revision already has a correction successor"
                )
            if original.target_revision_digest is None:
                raise CandidateConflictError(
                    "legacy target must be migrated before correction"
                )

            successor_id = f"target-revision-{uuid.uuid4().hex}"
            family_id = original.revision_family_id or original.target_id
            revision_number = original.revision_number + 1
            revision_payload = {
                "target_id": successor_id,
                "source_sha256": original.source_sha256,
                "canonical_digest": original.canonical_digest,
                "capability": original.capability,
                "primary_object_ids": sorted(set(original.primary_object_ids)),
                "context_object_ids": sorted(set(original.context_object_ids)),
                "retrieval_route": original.retrieval_route,
                "discovery_method": original.discovery_method.value,
                "policy_version": AUTHORING_QUALITY_POLICY_VERSION,
                "revision_family_id": family_id,
                "revision_number": revision_number,
                "parent_target_id": original.target_id,
            }
            revision_digest = canonical_digest(revision_payload)
            assessment = TargetAdmissionAssessment(
                assessment_id=f"target-assessment-{uuid.uuid4().hex}",
                target_revision_digest=revision_digest,
                assessment_result=AssessmentResult.REVIEW,
                reason_codes=("terminal_target_correction_requires_human_review",),
                reason=(
                    "terminal target correction requires an independent human "
                    "decision on the successor revision"
                ),
                confidence=AssessmentConfidence.HIGH,
                needs_human_review=True,
                audit_method=AuditMethod.AUTOMATED_STRUCTURAL,
                assessor_identity="target-revision-policy",
            )
            now = datetime.now(UTC)
            successor_payload = original.model_dump(mode="python")
            successor_payload.update(
                {
                    "target_id": successor_id,
                    "target_revision_digest": revision_digest,
                    "admission_assessments": [assessment],
                    "revision_family_id": family_id,
                    "revision_number": revision_number,
                    "parent_target_id": original.target_id,
                    "superseded_by_target_id": None,
                    "revision_reason": reason.strip(),
                    "revision_author": reviewer.strip(),
                    "revised_at": now,
                }
            )
            successor = BenchmarkTargetCandidate.model_validate(successor_payload)
            superseded = original.model_copy(
                update={"superseded_by_target_id": successor_id}
            )
            targets[original.target_id] = superseded
            targets[successor_id] = successor
            self._save_target_snapshot(current_dataset, [targets[key] for key in sorted(targets)])
            return superseded, successor

    @staticmethod
    def _require_pending_current_target(target: BenchmarkTargetCandidate) -> None:
        if target.superseded_by_target_id is not None:
            raise CandidateConflictError("a superseded target revision cannot be reviewed")
        if target.admission_state == AdmissionState.REJECTED:
            raise CandidateConflictError(
                "a rejected target revision cannot be reassessed in place"
            )
        if target.admission_state == AdmissionState.ADMITTED:
            raise CandidateConflictError(
                "an admitted target revision does not need another decision"
            )

    @staticmethod
    def _human_target_assessment(
        target: BenchmarkTargetCandidate,
        *,
        decision: AssessmentResult,
        reviewer: str,
        reason: str,
    ) -> TargetAdmissionAssessment:
        assert target.target_revision_digest is not None
        return TargetAdmissionAssessment(
            assessment_id=f"target-assessment-{uuid.uuid4().hex}",
            target_revision_digest=target.target_revision_digest,
            assessment_result=decision,
            reason_codes=(),
            reason=reason.strip(),
            confidence=AssessmentConfidence.HIGH,
            needs_human_review=False,
            audit_method=AuditMethod.HUMAN_VERIFIED,
            assessor_identity=reviewer.strip(),
        )

    @staticmethod
    def _header_path(record: dict[str, Any]) -> list[str]:
        attributes = record.get("attributes") or {}
        values = record.get("effective_header_path") or attributes.get("effective_header_path") or []
        return [str(item).strip() for item in values if str(item).strip()]

    @staticmethod
    def _cell_position(record: dict[str, Any]) -> tuple[int, int]:
        """Return one-based physical or logical coordinates."""

        locator = record.get("structural_locator") or {}
        row = record.get("row") or record.get("logical_row_start") or locator.get("row")
        column = (
            record.get("column")
            or record.get("logical_column_start")
            or locator.get("column")
        )
        return int(row or 0), int(column or 0)

    def _rule_question_proposal(
        self,
        target: BenchmarkTargetCandidate,
        records: dict[str, dict[str, Any]],
    ) -> tuple[str, list[str]]:
        """Return an explicit draft only when a direct source can be read safely.

        This recovery path is deliberately narrow.  It is useful when local
        Ollama is unavailable, but must not invent a multi-hop argument or a
        bounded absence claim that still requires human judgment.
        """

        if target.capability in {"cross_section_relation", "negative_candidate"} or "multi_hop" in target.capability:
            raise AuthoringWorkflowError("this target requires a model or human-authored question")
        citations = target.primary_object_ids or target.source_object_ids
        source = [records[item] for item in citations if item in records]
        if not source:
            raise AuthoringWorkflowError("rule fallback target has no canonical source")
        table_cells = [item for item in source if item.get("object_type") in {"cell", "logical_cell"}]
        if target.capability == "table_lookup" and table_cells:
            value_cell = max(
                table_cells,
                key=self._cell_position,
            )
            header_path = self._header_path(value_cell)
            if header_path:
                label = "”下“".join(header_path[-2:])
                question = f"文档表格中“{label}”对应的内容是什么？"
            else:
                question = "文档表格中该项对应的内容是什么？"
            return question, list(citations)

        primary = next(
            (item for item in source if item.get("object_type") in {"block", "text_span"}),
            source[0],
        )
        text = str(primary.get("canonical_value") or primary.get("witness") or "").strip()
        if not text:
            raise AuthoringWorkflowError("rule fallback source has no visible text")
        topic = re.split(r"[。；;：:，,（(]", text, maxsplit=1)[0].strip()
        topic = re.sub(r"^(?:[一二三四五六七八九十0-9]+[、.．])\s*", "", topic)
        topic = re.sub(r"(?:为|是|有|包括|达到|采用|使用).*$", "", topic).strip()
        topic = topic[:28].strip(" ，,。；;") or "相关事项"
        return f"关于“{topic}”，文档如何说明？", list(citations)

    def _rule_answer_evidence_proposal(
        self,
        dataset: AuthoringDataset,
        candidate: QuestionCandidate,
        target: BenchmarkTargetCandidate,
        *,
        fallback_reason: str = "local_model_unavailable",
        failure: ProposalProviderError | None = None,
    ) -> AnswerEvidenceCandidate:
        """Resolve a direct canonical value as a review-required proposal.

        No automatic fallback is permitted for negative, multi-hop, or
        cross-section targets because their Gold semantics cannot be inferred
        safely from one observable value.
        """

        if target.capability in {"cross_section_relation", "negative_candidate"} or "multi_hop" in target.capability:
            raise AuthoringWorkflowError("this target requires a model or human-authored answer")
        records = {
            str(record["object_id"]): record
            for record in self._records(dataset.authoring_dataset_id)
        }
        source = [records[item] for item in candidate.source_object_ids if item in records]
        if not source:
            raise AuthoringWorkflowError("rule fallback candidate has no canonical source")
        table_cells = [item for item in source if item.get("object_type") in {"cell", "logical_cell"}]
        if target.capability == "table_lookup" and table_cells:
            evidence = max(
                table_cells,
                key=self._cell_position,
            )
        elif len(source) == 1:
            evidence = source[0]
        else:
            raise AuthoringWorkflowError("this target requires a model or human-authored answer")
        if evidence.get("status") != "supported" or evidence.get("gold_evidence_eligible") is False:
            raise AuthoringWorkflowError("rule fallback evidence is not eligible for Gold review")
        answer = str(evidence.get("canonical_value") or evidence.get("witness") or "").strip()
        if not answer:
            raise AuthoringWorkflowError("rule fallback evidence has no visible answer")
        return AnswerEvidenceCandidate(
            answer_kind="text",
            canonical_answer=answer,
            evidence=[CandidateEvidence(source_object_id=str(evidence["object_id"]), required_group="direct-source")],
            locale="zh-CN",
            resolution_method=DiscoveryMethod.RULE,
            provider_metadata={
                "provider": "canonical-rule-fallback",
                "reason": fallback_reason,
                "task": "answer_evidence_resolution",
                **(failure.diagnostics() if failure else {}),
            },
        )

    def _failed_gate_ids(
        self, question: str, answer: GoldAnswer, gates: Iterable[QualityGateResult]
    ) -> frozenset[str]:
        # Existing failures require an edit. Recheck disclosure against today's
        # rules without rerunning peer-dependent gates on a historical proposal.
        failed = {gate.gate_id for gate in gates if gate.status == GateStatus.FAIL}
        leakage = self._answer_leakage_gate(question, answer)
        if leakage.status == GateStatus.FAIL:
            failed.add(leakage.gate_id)
        return frozenset(failed)

    def _answer_leakage_gate(self, question: str, answer: GoldAnswer) -> QualityGateResult:
        leaked_answers = disclosed_answers(
            question, answer.canonical, answer.accepted_values, answer.unit
        )
        return self._gate(
            "answer_leakage",
            GateStatus.FAIL if leaked_answers else GateStatus.PASS,
            "question contains the proposed answer or an accepted alias"
            if leaked_answers else "no direct answer or alias in the question",
            {"matches": leaked_answers},
        )

    def _run_gates(self, dataset: AuthoringDataset, candidate: QuestionCandidate) -> list[QualityGateResult]:
        assert candidate.answer_evidence is not None
        answer = candidate.answer_evidence
        records = {str(record["object_id"]): record for record in self._records(dataset.authoring_dataset_id)}
        gates: list[QualityGateResult] = []
        source_match = candidate.source_sha256 == dataset.source.sha256 and candidate.canonical_digest == self._canonical_digest(dataset)
        gates.append(self._gate("source_evidence_digest_match", GateStatus.PASS if source_match else GateStatus.FAIL, "candidate source and canonical digests match frozen source" if source_match else "candidate was created against a different source"))
        filename = dataset.source.original_filename.casefold()
        question_norm = _normalize(candidate.question)
        cue_values = [filename, Path(filename).stem, candidate.candidate_id.casefold(), dataset.document_id or ""] + candidate.source_object_ids
        leakage = [item for item in cue_values if item and _normalize(item) in question_norm]
        gates.append(self._gate("title_file_object_id_leakage", GateStatus.FAIL if leakage else GateStatus.PASS, "question exposes title/file/object identity" if leakage else "question contains no file or object-ID cue", {"matches": leakage}))
        gates.append(self._answer_leakage_gate(candidate.question, self.ledger.gold_answer_from_candidate(answer)))
        all_questions = [
            item
            for item in self.list_candidates(dataset)
            if item.candidate_id != candidate.candidate_id
        ]
        known_questions = [
            item
            for item in all_questions
            if item.state not in {CandidateState.REJECTED, CandidateState.BLOCKED}
        ]
        duplicate_questions = [
            item
            for item in all_questions
            if item.target_id != candidate.target_id
            or item.state not in {CandidateState.REJECTED, CandidateState.BLOCKED}
        ]
        exact_duplicates = [
            item.candidate_id
            for item in duplicate_questions
            if item.question == candidate.question
        ]
        normalized_duplicates = [
            item.candidate_id
            for item in duplicate_questions
            if item.question != candidate.question
            and _normalize_duplicate_question(item.question)
            == _normalize_duplicate_question(candidate.question)
        ]
        overlap = max((self._question_overlap(candidate.question, item.question) for item in known_questions), default=0.0)
        overlap_status = (
            GateStatus.FAIL
            if exact_duplicates or normalized_duplicates or overlap >= 0.98
            else GateStatus.FLAG
            if overlap >= 0.75
            else GateStatus.PASS
        )
        gates.append(
            self._gate(
                "duplicate_template_overlap",
                overlap_status,
                "question duplicates or overlaps an existing candidate"
                if overlap_status != GateStatus.PASS
                else "no material candidate overlap",
                {
                    "duplicate_type": (
                        "EXACT_DUPLICATE"
                        if exact_duplicates
                        else "NORMALIZED_DUPLICATE"
                        if normalized_duplicates
                        else "SEMANTIC_REVIEW_CANDIDATE"
                        if overlap_status == GateStatus.FLAG
                        else None
                    ),
                    "duplicate_candidate_ids": sorted(
                        set(exact_duplicates + normalized_duplicates)
                    ),
                    "max_overlap": overlap,
                },
            )
        )
        evidence_records = [records.get(item.source_object_id) for item in answer.evidence]
        missing = [item.source_object_id for item, record in zip(answer.evidence, evidence_records) if record is None]
        unsupported = [
            str(record["object_id"])
            for record in evidence_records
            if record is not None
            and (
                record.get("status") != "supported"
                or record.get("gold_evidence_eligible") is False
            )
        ]
        locator_status = GateStatus.FAIL if missing or unsupported else GateStatus.PASS
        gates.append(self._gate("locator_witness_round_trip", locator_status, "evidence has missing or non-observable representations" if locator_status == GateStatus.FAIL else "every evidence item has a supported canonical witness", {"missing": missing, "unsupported_or_partial": unsupported}))
        target = self._target(dataset, candidate.target_id)
        evidence_ids = {item.source_object_id for item in answer.evidence}
        target_primary_ids = set(
            target.primary_object_ids or target.source_object_ids
        )
        primary_evidence_aligned = (
            answer.answer_kind == "abstain"
            or bool(evidence_ids.intersection(target_primary_ids))
        )
        gates.append(
            self._gate(
                "target_primary_evidence_alignment",
                GateStatus.PASS
                if primary_evidence_aligned
                else GateStatus.FAIL,
                "Gold evidence includes the target's primary fact object"
                if primary_evidence_aligned
                else "positive Gold evidence omits every primary target object",
                {
                    "target_primary_object_ids": sorted(target_primary_ids),
                    "evidence_object_ids": sorted(evidence_ids),
                },
            )
        )
        cell_evidence = [record for record in evidence_records if record is not None and record.get("object_type") == "cell"]
        gates.append(self._gate("table_recomputation", GateStatus.FLAG if cell_evidence and answer.answer_kind in {"numeric", "formula"} else GateStatus.PASS, "numeric/formula table answer requires reviewer recomputation" if cell_evidence and answer.answer_kind in {"numeric", "formula"} else "not a table recomputation candidate"))
        if answer.answer_kind == "abstain":
            negative_target = target.capability.startswith("negative")
            negative_ok = bool(
                negative_target
                and answer.negative_scope_object_ids
                and answer.negative_rationale
                and not answer.evidence
            )
            gates.append(
                self._gate(
                    "negative_absence",
                    GateStatus.FLAG if negative_ok else GateStatus.FAIL,
                    "negative scope requires reviewer validation"
                    if negative_ok
                    else "abstention is reviewable only for a negative target with scope/rationale and no positive evidence",
                )
            )
        else:
            gates.append(self._gate("negative_absence", GateStatus.PASS, "positive answer is not an abstention case"))
        if "multi_hop" in target.capability or target.capability == "cross_section_relation":
            multi_source = len(set(candidate.source_object_ids)) >= 2 and len({item.source_object_id for item in answer.evidence}) >= 2
            gates.append(self._gate("single_block_shortcut", GateStatus.FAIL if not multi_source else GateStatus.PASS, "multi-hop claim has a single-block shortcut" if not multi_source else "multi-hop case uses separate source objects"))
            gates.append(self._gate("multi_hop_removal", GateStatus.FLAG if multi_source else GateStatus.FAIL, "removal test requires reviewer/model validation" if multi_source else "cannot run removal test without multi-source evidence"))
        else:
            gates.extend([self._gate("single_block_shortcut", GateStatus.PASS, "target does not claim multi-hop reasoning"), self._gate("multi_hop_removal", GateStatus.PASS, "target does not claim multi-hop reasoning")])
        representable = not missing and not unsupported and (answer.answer_kind == "abstain" or bool(answer.evidence))
        gates.append(self._gate("export_representability", GateStatus.PASS if representable else GateStatus.FAIL, "answer/evidence maps to Bundle 2.0" if representable else "answer/evidence cannot be faithfully exported"))
        gates.append(self._evidence_representability_gate(dataset, answer))
        gates.append(self._gate("alternative_answers", GateStatus.FLAG, "alternative answer audit requires mandatory human review"))
        return gates

    def _evidence_representability_gate(
        self,
        dataset: AuthoringDataset,
        resolution: AnswerEvidenceCandidate,
    ) -> QualityGateResult:
        profiles = self.list_representability_profiles(dataset)
        if not profiles:
            return self._gate(
                "runtime_evidence_representability",
                GateStatus.FLAG,
                "no canonical execution representability profile is configured",
                {"case_status": EvidenceRepresentabilityStatus.NOT_CONFIGURED, "profiles": []},
            )

        grouped: dict[str, list[str]] = defaultdict(list)
        if resolution.answer_kind == "abstain":
            grouped["negative-scope"].extend(resolution.negative_scope_object_ids)
        else:
            for evidence in resolution.evidence:
                grouped[evidence.required_group].append(evidence.source_object_id)

        profile_results: list[dict[str, Any]] = []
        aggregate = EvidenceRepresentabilityStatus.FULL
        for profile in profiles:
            group_results: list[dict[str, Any]] = []
            profile_status = EvidenceRepresentabilityStatus.FULL
            for group_id, object_ids in sorted(grouped.items()):
                evidence_results: list[dict[str, Any]] = []
                has_full = False
                has_partial = False
                for object_id in sorted(set(object_ids)):
                    edges = profile.object_to_runtime_chunks.get(object_id, [])
                    full_chunks = sorted(
                        {edge.runtime_chunk_id for edge in edges if edge.coverage == "full"}
                    )
                    partial_chunks = sorted(
                        {edge.runtime_chunk_id for edge in edges if edge.coverage == "partial"}
                    )
                    has_full = has_full or bool(full_chunks)
                    has_partial = has_partial or bool(partial_chunks)
                    evidence_results.append(
                        {
                            "source_object_id": object_id,
                            "status": (
                                EvidenceRepresentabilityStatus.FULL
                                if full_chunks
                                else EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
                                if partial_chunks
                                else EvidenceRepresentabilityStatus.UNOBSERVABLE
                            ),
                            "full_runtime_chunk_ids": full_chunks,
                            "partial_runtime_chunk_ids": partial_chunks,
                        }
                    )
                group_status = (
                    EvidenceRepresentabilityStatus.FULL
                    if has_full
                    else EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
                    if has_partial
                    else EvidenceRepresentabilityStatus.UNOBSERVABLE
                )
                if group_status == EvidenceRepresentabilityStatus.UNOBSERVABLE:
                    profile_status = EvidenceRepresentabilityStatus.UNOBSERVABLE
                elif (
                    group_status == EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
                    and profile_status == EvidenceRepresentabilityStatus.FULL
                ):
                    profile_status = EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
                group_results.append(
                    {
                        "required_group": group_id,
                        "status": group_status,
                        "evidence": evidence_results,
                    }
                )
            if profile_status == EvidenceRepresentabilityStatus.UNOBSERVABLE:
                aggregate = EvidenceRepresentabilityStatus.UNOBSERVABLE
            elif (
                profile_status == EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
                and aggregate == EvidenceRepresentabilityStatus.FULL
            ):
                aggregate = EvidenceRepresentabilityStatus.PARTIAL_UNOBSERVABLE
            profile_results.append(
                {
                    "profile_id": profile.profile_id,
                    "system_id": profile.system_id,
                    "adapter_id": profile.adapter_id,
                    "execution_profile_digest": profile.execution_profile_digest,
                    "provenance_map_digest": profile.provenance_map_digest,
                    "status": profile_status,
                    "groups": group_results,
                }
            )
        return self._gate(
            "runtime_evidence_representability",
            GateStatus.PASS if aggregate == EvidenceRepresentabilityStatus.FULL else GateStatus.FLAG,
            (
                "every required evidence group has full runtime chunk coverage"
                if aggregate == EvidenceRepresentabilityStatus.FULL
                else "runtime chunk coverage is partial or unobservable; do not classify as an ordinary retrieval miss"
            ),
            {"case_status": aggregate, "profiles": profile_results},
        )

    @staticmethod
    def _gate(gate_id: str, status: GateStatus, message: str, details: dict[str, Any] | None = None) -> QualityGateResult:
        return QualityGateResult(gate_id=gate_id, status=status, message=message, details=details or {})

    @staticmethod
    def _question_overlap(first: str, second: str) -> float:
        left, right = _tokens(first), _tokens(second)
        if not left or not right:
            return 1.0 if _normalize(first) == _normalize(second) else 0.0
        return len(left & right) / len(left | right)

    def _validate_resolution(self, dataset: AuthoringDataset, resolution: AnswerEvidenceCandidate) -> None:
        if resolution.answer_kind == "abstain":
            if resolution.canonical_answer not in (None, "", []):
                raise AuthoringWorkflowError("abstention cannot contain a canonical answer")
        elif resolution.answer_kind == "set":
            if not isinstance(resolution.canonical_answer, list):
                raise AuthoringWorkflowError(
                    "set answer canonical value must be a non-empty list"
                )
            normalized_members = [
                item.strip()
                for item in resolution.canonical_answer
                if isinstance(item, str) and item.strip()
            ]
            if (
                len(normalized_members) != len(resolution.canonical_answer)
                or len(set(normalized_members)) != len(normalized_members)
                or not normalized_members
            ):
                raise AuthoringWorkflowError(
                    "set answer canonical values must be non-empty, unique strings"
                )
        elif not isinstance(resolution.canonical_answer, str) or not resolution.canonical_answer.strip():
            raise AuthoringWorkflowError(
                "text, numeric, and formula answers need a scalar canonical answer"
            )
        if resolution.answer_kind != "numeric" and resolution.tolerance is not None:
            raise AuthoringWorkflowError("tolerance is valid only for numeric answers")
        records = {str(record["object_id"]): record for record in self._records(dataset.authoring_dataset_id)}
        for evidence in resolution.evidence:
            if evidence.source_object_id not in records:
                raise AuthoringWorkflowError("evidence cites an unknown canonical object")
            unknown_near_miss = set(evidence.near_miss_object_ids).difference(records)
            if unknown_near_miss:
                raise AuthoringWorkflowError("near-miss evidence cites unknown canonical object")
        if resolution.answer_kind != "abstain" and not resolution.evidence:
            raise AuthoringWorkflowError("positive answer needs source evidence")

    def _blocked_cases(self, dataset: AuthoringDataset) -> list[dict[str, Any]]:
        blocked: list[dict[str, Any]] = []
        for candidate in self.list_candidates(dataset):
            if candidate.state == CandidateState.APPROVED:
                continue
            if candidate.state == CandidateState.REJECTED:
                continue
            if candidate.answer_evidence is None:
                continue
            failures = [gate.gate_id for gate in candidate.gates if gate.status == GateStatus.FAIL]
            if failures:
                blocked.append({"candidate_id": candidate.candidate_id, "reason": "failed_gates", "gates": failures})
        return blocked

    def _records(self, authoring_dataset_id: str) -> list[dict[str, Any]]:
        workspace = self.store.workspace(authoring_dataset_id)
        path = workspace / "canonical" / "evidence.jsonl"
        if not path.is_file():
            raise AuthoringWorkflowError("canonical evidence view is unavailable")
        with path.open(encoding="utf-8") as stream:
            return [json.loads(line) for line in stream if line.strip()]

    def _canonical_relations(
        self, dataset: AuthoringDataset
    ) -> EvidenceRelations:
        view = dataset.analysis.get("canonical_view")
        relative = (
            view.get("canonical_contract_relations_path")
            if isinstance(view, dict)
            else None
        )
        if not isinstance(relative, str) or not relative:
            return EvidenceRelations()
        workspace = self.store.workspace(dataset.authoring_dataset_id).resolve()
        path = (workspace / relative).resolve()
        if workspace not in path.parents or not path.is_file():
            raise AuthoringWorkflowError(
                "canonical relation snapshot is unavailable or outside the workspace"
            )
        try:
            with path.open(encoding="utf-8") as stream:
                return EvidenceRelations(json.loads(line) for line in stream if line.strip())
        except (OSError, TypeError, ValueError) as exc:
            raise AuthoringWorkflowError(
                f"canonical relation snapshot is invalid: {exc}"
            ) from exc

    def _source_subset(
        self,
        dataset: AuthoringDataset,
        object_ids: list[str],
        *,
        max_items: int | None = None,
        max_value_chars: int | None = None,
        include_witness: bool = True,
    ) -> list[dict[str, Any]]:
        records = {str(record["object_id"]): record for record in self._records(dataset.authoring_dataset_id)}
        result: list[dict[str, Any]] = []
        for item in object_ids:
            if item not in records:
                continue
            if max_items is not None and len(result) >= max_items:
                break
            record = records[item]
            value = str(record["canonical_value"])
            if max_value_chars is not None and len(value) > max_value_chars:
                lead = max(1, max_value_chars * 3 // 4)
                tail = max(1, max_value_chars - lead)
                value = f"{value[:lead]}\n…[已截断]…\n{value[-tail:]}"
            source = {
                "object_id": item,
                "object_type": record["object_type"],
                "canonical_value": value,
            }
            if include_witness:
                source["witness"] = record["witness"]
            result.append(source)
        return result

    @staticmethod
    def _table_context_ids(records: dict[str, dict[str, Any]], object_ids: list[str]) -> list[str]:
        """Find visible table labels around cited cells without widening Gold truth.

        Older target artifacts could cite only a data cell.  Its column header
        and row label are presentation context, not extra candidate evidence,
        but they are necessary for a person (and a question proposal) to read
        that cell naturally.  Candidate citations remain fail-closed against
        the original target source IDs.
        """

        context: list[str] = []
        for object_id in object_ids:
            cell = records.get(object_id)
            if cell is None or cell.get("object_type") not in {"cell", "logical_cell"}:
                continue
            table_id = cell.get("table_id")
            if not table_id:
                continue
            row, column = AuthoringWorkflow._cell_position(cell)
            table_cells = sorted(
                (
                    item
                    for item in records.values()
                    if item.get("table_id") == table_id
                    and item.get("object_type") == cell.get("object_type")
                    and str(item.get("canonical_value") or "").strip()
                ),
                key=AuthoringWorkflow._cell_position,
            )
            min_row = min(
                AuthoringWorkflow._cell_position(item)[0] for item in table_cells
            )
            min_column = min(
                AuthoringWorkflow._cell_position(item)[1] for item in table_cells
            )
            seen_text: set[str] = set()
            for item in table_cells:
                item_id = str(item["object_id"])
                item_row, item_column = AuthoringWorkflow._cell_position(item)
                is_column_context = item_column == column and item_row == min_row
                is_row_context = item_row == row and item_column == min_column
                text = str(item.get("canonical_value") or "").strip()
                if (is_column_context or is_row_context) and item_id not in object_ids and item_id not in context and text not in seen_text:
                    context.append(item_id)
                    seen_text.add(text)
        return context[:8]

    def _target(self, dataset: AuthoringDataset, target_id: str) -> BenchmarkTargetCandidate:
        for target in self.list_targets(dataset):
            if target.target_id == target_id:
                return target
        raise AuthoringWorkflowError("unknown target ID")

    def _require_generation_eligible_target(
        self, dataset: AuthoringDataset, target_id: str
    ) -> BenchmarkTargetCandidate:
        return self._eligible_target(self._target(dataset, target_id))

    @staticmethod
    def _eligible_target(target: BenchmarkTargetCandidate) -> BenchmarkTargetCandidate:
        if target.generation_eligible:
            return target
        latest = target.admission_assessments[-1] if target.admission_assessments else None
        result = latest.assessment_result.value if latest is not None else "UNASSESSED"
        reasons = ",".join(latest.reason_codes) if latest is not None else "legacy_unassessed"
        raise AuthoringWorkflowError(
            f"target {target.target_id} is not generation-eligible "
            f"(admission_state={target.admission_state.value}, assessment_result={result}, reasons={reasons})"
        )

    @staticmethod
    def _canonical_digest(dataset: AuthoringDataset) -> str:
        if not dataset.canonical_digest:
            raise AuthoringWorkflowError("dataset has not been canonicalized")
        return dataset.canonical_digest

    def _validate_candidate_source(self, dataset: AuthoringDataset, candidate: QuestionCandidate) -> None:
        if candidate.source_sha256 != dataset.source.sha256 or candidate.canonical_digest != self._canonical_digest(dataset):
            raise AuthoringWorkflowError("candidate belongs to a different frozen source")

    def _save_candidate(self, dataset: AuthoringDataset, candidate: QuestionCandidate) -> None:
        self._validate_candidate_source(dataset, candidate)
        self.store.save_model(self.store.candidate_path(dataset.authoring_dataset_id, candidate.candidate_id), candidate)

    @staticmethod
    def _require_analyzed(dataset: AuthoringDataset) -> None:
        if dataset.state not in {AuthoringState.ANALYZED, AuthoringState.TARGETS_READY, AuthoringState.CANDIDATES_READY, AuthoringState.REVIEW_REQUIRED, AuthoringState.APPROVED, AuthoringState.EXPORTED, AuthoringState.REGISTERED, AuthoringState.BLOCKED}:
            raise AuthoringWorkflowError("dataset must be analyzed before authoring")

    @staticmethod
    def _require_editable(dataset: AuthoringDataset) -> None:
        if dataset.state == AuthoringState.FORMAL_RELEASED:
            raise AuthoringWorkflowError(
                "authoring dataset is already published and cannot be edited"
            )
        if dataset.state in {AuthoringState.ARCHIVED, AuthoringState.DELETED}:
            raise AuthoringWorkflowError(
                "authoring dataset is no longer editable; start a new authoring flow for changes"
            )

    def _advance_state(self, dataset: AuthoringDataset, state: AuthoringState) -> None:
        allowed = {AuthoringState.ANALYZED, AuthoringState.TARGETS_READY, AuthoringState.CANDIDATES_READY, AuthoringState.REVIEW_REQUIRED, AuthoringState.APPROVED, AuthoringState.EXPORTED, AuthoringState.REGISTERED, AuthoringState.BLOCKED}
        if dataset.state not in allowed:
            return
        current = self.store.get(dataset.authoring_dataset_id)
        # A background operation may have started with an older in-memory
        # snapshot. Never let that stale snapshot resurrect a workspace after
        # the user archives it or rewinds an immutable release.
        if current.state in {
            AuthoringState.ARCHIVED,
            AuthoringState.DELETED,
            AuthoringState.FORMAL_RELEASED,
        }:
            return
        # Never rewind a release merely because an earlier UI operation is retried.
        order = {item: index for index, item in enumerate((AuthoringState.ANALYZED, AuthoringState.TARGETS_READY, AuthoringState.CANDIDATES_READY, AuthoringState.REVIEW_REQUIRED, AuthoringState.APPROVED, AuthoringState.EXPORTED, AuthoringState.REGISTERED))}
        if current.state in order and state in order and order[current.state] > order[state]:
            return
        self.store.save(current.model_copy(update={"state": state}))
