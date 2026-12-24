"""Scorer-free presentation models backed exclusively by Artifact 2.0."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.adapters.query_controls import execution_issue
from rag_eval.evaluation.unified.models import MetricDescriptor
from rag_eval.runs.artifacts import ArtifactReadSnapshot, ArtifactV2Verification
from rag_eval.runs.models import (
    ARTIFACT_V2_DIRECTORY,
    ArtifactAnswerJudgment,
    ArtifactEvidenceJudgment,
    RunArtifactCaseV2,
    RunArtifactManifestV2,
    RunArtifactSummaryV2,
)
from rag_eval.runs.plans import ResolvedRunPlanV2
from rag_eval.runs.records import RunRecordStateV2

ARTIFACT_PRESENTATION_SCHEMA_VERSION = "2.0"
CORRUPTED_REASON = (
    "Artifact 2.0 integrity or RunRecord binding validation failed; persisted "
    "result content is withheld from scoring and presentation."
)


class ArtifactPresentationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ArtifactViewAvailability(StrEnum):
    AVAILABLE = "available"
    CORRUPTED = "corrupted"


class ArtifactVerificationView(ArtifactPresentationModel):
    valid: bool
    missing: tuple[str, ...] = ()
    unexpected: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()
    invalid_models: tuple[str, ...] = ()

    @classmethod
    def from_v2(cls, value: ArtifactV2Verification) -> ArtifactVerificationView:
        return cls(
            valid=value.valid,
            missing=value.missing,
            unexpected=value.unexpected,
            mismatched=value.mismatched,
            invalid_models=value.invalid_models,
        )


class RunRecordViewV2(ArtifactPresentationModel):
    """Public orchestration view joined with immutable plan identity only."""

    schema_version: Literal["2.0"] = ARTIFACT_PRESENTATION_SCHEMA_VERSION
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    state: RunRecordStateV2
    resolved_plan_path: str = Field(min_length=1)
    resolved_plan_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    benchmark_release_id: str = Field(min_length=1)
    system_id: str = Field(min_length=1)
    adapter_id: str = Field(min_length=1)
    worker_profile_id: str = Field(min_length=1)
    worker_profile_version: str = Field(min_length=1)
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    execution_error: str | None = None
    artifact_path: str | None = None
    artifact_digest: str | None = None
    display_name: str = Field(min_length=1)
    display_name_source: Literal["override", "generated"]


class MetricDescriptorBindingView(ArtifactPresentationModel):
    metric_id: str = Field(min_length=1)
    descriptor_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    descriptor: MetricDescriptor


class RunArtifactViewEnvelope(ArtifactPresentationModel):
    schema_version: Literal["2.0"] = ARTIFACT_PRESENTATION_SCHEMA_VERSION
    run_id: str = Field(min_length=1)
    artifact_contract_version: Literal["2.0"] = "2.0"
    availability: ArtifactViewAvailability
    reason: str | None = None
    verification: ArtifactVerificationView


class RunArtifactOverviewView(RunArtifactViewEnvelope):
    manifest: RunArtifactManifestV2 | None = None
    summary: RunArtifactSummaryV2 | None = None
    metric_descriptors: tuple[MetricDescriptorBindingView, ...] = ()


class RunCaseIndexEntryView(ArtifactPresentationModel):
    case_id: str = Field(min_length=1)
    repetition: int = Field(ge=1)
    seed: int
    status: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answer_judgment: ArtifactAnswerJudgment
    evidence_judgment: ArtifactEvidenceJudgment
    core_metrics_available: bool = False
    failure_kind: str | None = None


class RunArtifactCaseIndexView(RunArtifactViewEnvelope):
    cases: tuple[RunCaseIndexEntryView, ...] = ()


class RunArtifactCaseView(RunArtifactViewEnvelope):
    artifact_case: RunArtifactCaseV2 | None = None


class RunArtifactCaseCollectionView(RunArtifactViewEnvelope):
    cases: tuple[RunArtifactCaseView, ...] = ()


class ArtifactPresentationReader:
    """Expose only a verified Artifact 2.0 bound to its RunRecordV2."""

    def __init__(
        self,
        run_directory: Path,
        *,
        run_id: str,
        expected_experiment_id: str | None = None,
        expected_artifact_digest: str | None = None,
        expected_benchmark_release_id: str | None = None,
        expected_benchmark_release_digest: str | None = None,
        expected_case_selection_id: str | None = None,
        expected_plan: ResolvedRunPlanV2 | None = None,
    ) -> None:
        self.run_directory = run_directory
        self.run_id = run_id
        self.expected_experiment_id = expected_experiment_id
        self.expected_artifact_digest = expected_artifact_digest
        self.expected_benchmark_release_id = expected_benchmark_release_id
        self.expected_benchmark_release_digest = expected_benchmark_release_digest
        self.expected_case_selection_id = expected_case_selection_id
        self.expected_plan = expected_plan

    @property
    def artifact_root(self) -> Path:
        return self.run_directory / ARTIFACT_V2_DIRECTORY

    def overview(self) -> RunArtifactOverviewView:
        return self._overview(*self._state())

    def _overview(
        self,
        state: ArtifactViewAvailability,
        verification: ArtifactVerificationView,
        reader: ArtifactReadSnapshot,
    ) -> RunArtifactOverviewView:
        if state == ArtifactViewAvailability.CORRUPTED:
            return RunArtifactOverviewView(**self._envelope(state, verification))
        summary = reader.summary()
        bindings: dict[tuple[str, str], MetricDescriptorBindingView] = {}
        if self.expected_plan is not None:
            descriptors = {
                item.metric_id: item for item in self.expected_plan.metric_descriptors
            }
            for metric in summary.metrics:
                descriptor = descriptors.get(metric.metric_id)
                if descriptor is None or len(metric.descriptor_digests) != 1:
                    continue
                digest = metric.descriptor_digests[0]
                bindings[(metric.metric_id, digest)] = MetricDescriptorBindingView(
                    metric_id=metric.metric_id,
                    descriptor_digest=digest,
                    descriptor=descriptor,
                )
        return RunArtifactOverviewView(
            **self._envelope(state, verification),
            manifest=reader.manifest(),
            summary=summary,
            metric_descriptors=tuple(bindings[key] for key in sorted(bindings)),
        )

    def case_index(self) -> RunArtifactCaseIndexView:
        state, verification, reader = self._state()
        if state == ArtifactViewAvailability.CORRUPTED:
            return RunArtifactCaseIndexView(**self._envelope(state, verification))
        entries = tuple(
            RunCaseIndexEntryView(
                case_id=item.case_id,
                repetition=item.repetition,
                seed=item.seed,
                status=item.status,
                question=item.question,
                answer_judgment=item.answer_judgment,
                evidence_judgment=item.evidence_judgment,
                core_metrics_available=item.core_metrics_available,
                failure_kind=item.failure_kind,
            )
            for item in reader.case_index().cases
        )
        return RunArtifactCaseIndexView(
            **self._envelope(state, verification), cases=entries
        )

    def case(self, case_id: str, *, repetition: int = 1) -> RunArtifactCaseView:
        state, verification, reader = self._state()
        envelope = self._envelope(state, verification)
        if state == ArtifactViewAvailability.CORRUPTED:
            return RunArtifactCaseView(**envelope)
        return RunArtifactCaseView(
            **envelope,
            artifact_case=reader.case(case_id, repetition=repetition),
        )

    def case_presentation(
        self, case_id: str, *, repetition: int = 1
    ) -> dict[str, Any]:
        """Return the UI projection while retaining full proofs on disk."""

        state, verification, reader = self._state()
        envelope = {
            "schema_version": ARTIFACT_PRESENTATION_SCHEMA_VERSION,
            "artifact_contract_version": "2.0",
            **self._envelope(state, verification),
        }
        if state == ArtifactViewAvailability.CORRUPTED:
            return {**envelope, "artifact_case": None}
        payload = reader.raw_case(case_id, repetition=repetition)
        adapter_result = payload.get("adapter_result")
        if isinstance(adapter_result, dict):
            trace = adapter_result.get("trace")
            if isinstance(trace, dict):
                # Keep only the already-persisted source-object links needed by
                # the UI reader before removing the much larger proof graph.
                # This is a projection of receipt-backed edges, never a fresh
                # provenance mapping or scoring pass.
                raw_edges = trace.get("provenance_edges")
                edge_targets: dict[str, tuple[str, str]] = {}
                if isinstance(raw_edges, list):
                    for edge in raw_edges:
                        if not isinstance(edge, dict):
                            continue
                        edge_id = edge.get("edge_id")
                        native_chunk_id = edge.get("native_chunk_id")
                        canonical_object_id = edge.get("canonical_object_id")
                        if all(
                            isinstance(value, str) and value
                            for value in (edge_id, native_chunk_id, canonical_object_id)
                        ):
                            edge_targets[edge_id] = (
                                native_chunk_id,
                                canonical_object_id,
                            )
                for stage_name in (
                    "raw_retrieval",
                    "ranked_retrieval",
                    "final_context",
                ):
                    observation = trace.get(stage_name)
                    if not isinstance(observation, dict):
                        continue
                    stage_items = observation.get("items")
                    if not isinstance(stage_items, list):
                        continue
                    for item in stage_items:
                        if not isinstance(item, dict):
                            continue
                        native_chunk_id = item.get("native_chunk_id")
                        provenance_edge_ids = item.get("provenance_edge_ids")
                        source_object_ids: list[str] = []
                        if isinstance(provenance_edge_ids, list):
                            for edge_id in provenance_edge_ids:
                                target = edge_targets.get(edge_id)
                                if (
                                    target is not None
                                    and target[0] == native_chunk_id
                                    and target[1] not in source_object_ids
                                ):
                                    source_object_ids.append(target[1])
                        item["presentation_source_object_ids"] = source_object_ids
                ingestion_catalog = trace.get("ingestion_catalog")
                ingestion_item_count = 0
                if isinstance(ingestion_catalog, dict):
                    items = ingestion_catalog.get("items")
                    ingestion_item_count = len(items) if isinstance(items, list) else 0
                    ingestion_catalog["items"] = []
                counts = {}
                for field in (
                    "canonical_mapping_records",
                    "mapping_diagnostics",
                    "provenance_edges",
                    "transformations",
                    "validation_receipts",
                ):
                    items = trace.get(field)
                    counts[field] = len(items) if isinstance(items, list) else 0
                    trace[field] = []
                trace["presentation_proof_counts"] = {
                    "ingestion_catalog_items": ingestion_item_count,
                    **counts,
                }
        return {**envelope, "artifact_case": payload}

    def case_model(self, case_id: str, *, repetition: int = 1) -> RunArtifactCaseV2:
        state, _, reader = self._state()
        if state != ArtifactViewAvailability.AVAILABLE:
            raise ValueError("corrupted Artifact 2.0 cannot provide a review subject")
        return reader.case(case_id, repetition=repetition)

    def verified_snapshot(self) -> ArtifactReadSnapshot:
        state, _, reader = self._state()
        if state != ArtifactViewAvailability.AVAILABLE:
            raise ValueError(CORRUPTED_REASON)
        return reader

    def case_models(self) -> tuple[RunArtifactCaseV2, ...]:
        return self.verified_snapshot().cases()

    def cases(self) -> RunArtifactCaseCollectionView:
        state, verification, reader = self._state()
        envelope = self._envelope(state, verification)
        if state == ArtifactViewAvailability.CORRUPTED:
            return RunArtifactCaseCollectionView(**envelope)
        values = tuple(
            RunArtifactCaseView(**envelope, artifact_case=item)
            for item in reader.cases()
        )
        return RunArtifactCaseCollectionView(**envelope, cases=values)

    def comparison(self) -> tuple[RunArtifactOverviewView, dict[str, Any]]:
        """Use one verified snapshot for both comparison evidence and disclosure."""
        state, verification, reader = self._state()
        overview = self._overview(state, verification, reader)
        return overview, self._comparison_summary(overview, reader)

    @staticmethod
    def _comparison_summary(
        overview: RunArtifactOverviewView, reader: ArtifactReadSnapshot
    ) -> dict[str, Any]:
        if overview.summary is None or overview.manifest is None:
            return {
                "artifact_contract_version": "2.0",
                "availability": overview.availability.value,
                "metrics": {},
            }
        manifest = overview.manifest
        # The score itself remains descriptive. Only evidence persisted with
        # each answer can attest to the requested native query after restart.
        issues = {
            issue.value
            for case in reader.cases()
            if (issue := execution_issue(case.adapter_result))
        }
        return {
            "artifact_contract_version": "2.0",
            "availability": overview.availability.value,
            "ingestion_receipts": (
                [
                    receipt.model_dump(mode="json")
                    for receipt in manifest.ingestion_receipts
                ]
                if manifest.ingestion_receipts is not None
                else None
            ),
            "adapter_field_digests": manifest.adapter_field_digests,
            "query_execution_issues": sorted(issues),
            "system_versions": sorted(
                {p.system_version for p in manifest.runtime_profiles}
            ),
            "metrics": {
                metric.metric_id: {
                    "status": metric.status.value,
                    "value": metric.value,
                    "coverage": metric.observed_case_count / metric.case_count,
                    "descriptor_digests": list(metric.descriptor_digests),
                }
                for metric in overview.summary.metrics
            },
        }

    def _state(
        self,
    ) -> tuple[ArtifactViewAvailability, ArtifactVerificationView, ArtifactReadSnapshot]:
        reader = ArtifactReadSnapshot(self.artifact_root)
        verification = reader.verify_integrity()
        invalid_models = list(verification.invalid_models)
        if verification.valid:
            manifest = reader.manifest()
            if manifest.run_id != self.run_id:
                invalid_models.append("run-record:run-id")
            if (
                self.expected_experiment_id is not None
                and manifest.experiment_id != self.expected_experiment_id
            ):
                invalid_models.append("run-record:experiment-id")
            if (
                self.expected_artifact_digest is not None
                and manifest.artifact_digest != self.expected_artifact_digest
            ):
                invalid_models.append("run-record:artifact-digest")
            benchmark = manifest.benchmark_identity
            if (
                self.expected_benchmark_release_id is not None
                and benchmark.release_id
                != self.expected_benchmark_release_id
            ):
                invalid_models.append("resolved-plan:benchmark-release-id")
            if (
                self.expected_benchmark_release_digest is not None
                and benchmark.release_digest
                != self.expected_benchmark_release_digest
            ):
                invalid_models.append("resolved-plan:benchmark-release-digest")
            if (
                self.expected_case_selection_id is not None
                and benchmark.case_selection_id != self.expected_case_selection_id
            ):
                invalid_models.append("resolved-plan:case-selection-id")
            if self.expected_plan is not None:
                plan = self.expected_plan
                source = benchmark.source_identity
                if (
                    source.document_id != plan.original_document.document_id
                    or source.source_sha256
                    != plan.original_document.source_sha256
                    or source.canonical_digest
                    != plan.original_document.canonical_digest
                    or source.canonical_catalog_sha256
                    != plan.original_document.canonical_catalog_sha256
                    or source.media_type != plan.original_document.mime_type
                ):
                    invalid_models.append("resolved-plan:original-document")
                expected_case_keys = {
                    (case_id, repetition)
                    for case_id in plan.case_ids
                    for repetition in range(1, plan.repetitions + 1)
                }
                observed_case_keys = {
                    (item.case_id, item.repetition) for item in manifest.cases
                }
                if observed_case_keys != expected_case_keys:
                    invalid_models.append("resolved-plan:case-executions")
                if any(
                    item.adapter_id != plan.system.adapter_id
                    for item in manifest.observation_profiles
                ):
                    invalid_models.append("resolved-plan:adapter-identity")
                if any(
                    item.system_id != plan.system.system_id
                    for item in manifest.runtime_profiles
                ):
                    invalid_models.append("resolved-plan:system-identity")
        if invalid_models:
            verification = ArtifactV2Verification(
                valid=False,
                missing=verification.missing,
                unexpected=verification.unexpected,
                mismatched=verification.mismatched,
                invalid_models=tuple(sorted(set(invalid_models))),
            )
        view = ArtifactVerificationView.from_v2(verification)
        return (
            ArtifactViewAvailability.AVAILABLE
            if verification.valid
            else ArtifactViewAvailability.CORRUPTED,
            view,
            reader,
        )

    def _envelope(
        self,
        state: ArtifactViewAvailability,
        verification: ArtifactVerificationView,
    ) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "availability": state,
            "reason": (
                None
                if state == ArtifactViewAvailability.AVAILABLE
                else CORRUPTED_REASON
            ),
            "verification": verification,
        }


__all__ = [
    "ARTIFACT_PRESENTATION_SCHEMA_VERSION",
    "ArtifactPresentationReader",
    "ArtifactVerificationView",
    "ArtifactViewAvailability",
    "MetricDescriptorBindingView",
    "RunArtifactCaseCollectionView",
    "RunArtifactCaseIndexView",
    "RunArtifactCaseView",
    "RunArtifactOverviewView",
    "RunCaseIndexEntryView",
    "RunRecordViewV2",
]
