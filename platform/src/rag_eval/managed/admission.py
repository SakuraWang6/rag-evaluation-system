"""Resolve trusted, pre-admitted plans without loading DOCX or Gold."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.run import ExperimentSpec
from rag_eval.runs.index_snapshots import IndexRegistration
from rag_eval.runs.plans import (
    ResolvedRunPlanReferenceV2,
    ResolvedRunPlanV2,
    digest_json,
    formal_metric_descriptors,
)
from rag_eval.storage.ids import safe_id

if TYPE_CHECKING:
    from rag_eval.service import PlatformService


class Snapshot(BaseModel):
    group_id: str = Field(min_length=1)
    experiment_ids: tuple[str, ...] = Field(min_length=1, max_length=2)
    source_job_id: UUID


class Policy(BaseModel):
    model_config = ConfigDict(extra="allow")
    concurrency: int = Field(ge=1)
    formal_latency: bool
    warmup_queries: int = Field(ge=0)
    index_snapshot: Snapshot | None = None
    failure_policy: Literal["fail", "unavailable"] = "fail"


class Attempt(BaseModel):
    attempt_id: UUID
    repetition: int = Field(ge=1)
    case_id: str
    seed: int
    binding_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: Literal["IN_FLIGHT", "UNKNOWN", "VERIFIED"]
    receipt_digest: str | None = None
    receipt_ref: str | None = None
    evidence_digest: str | None = None


class Dispatch(BaseModel):
    registration_id: UUID
    grant_id: UUID | None
    experiment_id: str
    plan_ref: str
    plan_digest: str
    expected: dict[str, object]
    lease_epoch: int = Field(ge=1)
    execution_policy: Policy
    recovery: tuple[Attempt, ...]

    @property
    def authorization(self) -> str:
        # All later leases must continue the exact original admission.
        return digest_json(
            self.model_dump(mode="json", exclude={"lease_epoch", "recovery"})
        )


@dataclass(frozen=True)
class Admission:
    experiment: ExperimentSpec
    plan: ResolvedRunPlanV2
    reference: ResolvedRunPlanReferenceV2

    def metadata(self) -> dict[str, object]:
        protocol = self.experiment.latency_protocol
        return {
            "experiment_id": self.plan.experiment_id,
            "plan_ref": self.reference.path,
            "plan_digest": self.reference.digest,
            "case_ids": list(self.plan.case_ids),
            "release_digest": self.plan.benchmark_release.release_digest,
            "seed": self.plan.seed,
            "repetitions": self.plan.repetitions,
            "formal_latency": protocol is not None,
            "warmup_queries": protocol.warmup_queries if protocol else 0,
        }

    def validate(self, dispatch: Dispatch) -> None:
        frozen = self.metadata()
        policy = dispatch.execution_policy
        if (
            digest_json(frozen) != digest_json(dispatch.expected)
            or self.reference.digest != dispatch.plan_digest
            or self.reference.path != dispatch.plan_ref
            or policy.formal_latency != frozen["formal_latency"]
            or policy.warmup_queries != frozen["warmup_queries"]
            or (policy.formal_latency and policy.concurrency != 1)
        ):
            raise ValueError("dispatch differs from the frozen plan")
        keys = set()
        for item in dispatch.recovery:
            key = item.repetition, item.case_id
            if (
                key in keys
                or item.repetition > self.plan.repetitions
                or item.case_id not in self.plan.case_ids
                or item.seed != self.plan.seed + item.repetition - 1
            ):
                raise ValueError("invalid checkpoint recovery set")
            keys.add(key)

    def registration(self, dispatch: Dispatch, run_id: str) -> IndexRegistration | None:
        snapshot = dispatch.execution_policy.index_snapshot
        experiment = self.experiment
        if not snapshot:
            if experiment.adapter_id != "lightrag":
                return None
            # No shared lookup by key. This build belongs only to this job.
            return IndexRegistration(
                group_id=f"job:{run_id}",
                source_run_id=run_id,
                experiment_ids=(experiment.experiment_id,),
            )
        ids = snapshot.experiment_ids
        source = snapshot.source_job_id.hex
        if experiment.experiment_id not in ids or (source == run_id) != (
            ids[0] == experiment.experiment_id
        ):
            raise ValueError("job is outside the approved index group")
        if len(ids) == 2:
            config = experiment.adapter_config
            expected = "native" if source == run_id else "protected_text_kg"
            if (
                config.get("query_mode") != "mix"
                or config.get("context_policy") != expected
            ):
                raise ValueError(
                    "only registered Native Mix and Protected Text + KG may share"
                )
        return IndexRegistration(
            group_id=f"{dispatch.registration_id}:{dispatch.grant_id}:{snapshot.group_id}",
            source_run_id=source,
            experiment_ids=ids,
        )


def resolve(service: PlatformService, experiment_id: str) -> Admission:
    """Recheck catalog pins. RunExecutor checks all bytes after the first heartbeat."""
    experiment = service.experiments.get(experiment_id)
    store = service.resolved_run_plans
    path = store.root / f"{safe_id(experiment_id)}.json"
    reference = ResolvedRunPlanReferenceV2(
        path=f"{store.root.name}/{path.name}",
        digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    plan = store.get(reference)
    if service.formal_datasets is None:
        raise ValueError("release service unavailable")
    releases = service.formal_datasets.releases
    release = releases.get(plan.benchmark_release.release_id)
    report = releases.reports.get(release.validation_report_digest)
    if (
        not plan.matches_experiment(experiment)
        or releases.is_removed(release.release_id)
        or release.release_digest != plan.benchmark_release.release_digest
        or release.payload_snapshot_digest
        != plan.benchmark_release.payload_snapshot_digest
        or release.document.source_digest != plan.original_document.source_sha256
        or report.report_digest != plan.benchmark_release.validation_report_digest
        or report.has_errors
        or plan.metric_descriptors != formal_metric_descriptors(plan.evaluation_profile)
        or plan.system
        != service.system_resolver.plan_identity(
            experiment.system_id,
            expected_adapter_id=experiment.adapter_id,
            provider=plan.system.execution_provider,
            runtime_model_selection=experiment.runtime_model_selection,
        )
    ):
        raise ValueError("managed plan identity drift")
    return Admission(experiment, plan, reference)
