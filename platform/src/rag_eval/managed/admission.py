"""Resolve trusted, pre-admitted plans without loading DOCX or Gold."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.registry_checkpoint import has_history, is_projection
from rag_eval.datasets.suites import ReleaseIndex, SuitePosition
from rag_eval.evaluation.answers import ANSWER_SCORER_VERSION
from rag_eval.managed.bindings import Batch, PlanPublications, binding
from rag_eval.managed.protocols import VERSION_TREATMENT
from rag_eval.managed.research import GATEWAY_FACTORIES, Research
from rag_eval.runs.index_snapshots import IndexRegistration
from rag_eval.runs.plans import (
    ResolvedRunPlanReferenceV2,
    ResolvedRunPlanV2,
    digest_json,
    formal_metric_descriptors,
)
from rag_eval.storage.ids import safe_id

if TYPE_CHECKING:
    from rag_eval.datasets.formal import FormalDatasetReleaseService
    from rag_eval.datasets.suites import Split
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
    catalog: FormalDatasetReleaseService
    split: Split
    research: Research
    suite_binding: dict | None = None

    def metadata(self) -> dict[str, object]:
        if self.plan.primary_scope is None:
            raise ValueError("managed admission requires a frozen primary scope")
        protocol = self.experiment.latency_protocol
        # Do not use the full Experiment digest for an arm shared by many
        # documents. The plan separately binds the release, cases, seeds and
        # experiment identifiers. Model resolution timestamps are not versions.
        system_digest = digest_json(self.plan.system.model_dump(mode="json"))
        research = self.research.metadata(self.experiment)
        configuration = self.plan.model_dump(
            mode="json",
            include={
                "execution_contract",
                "query_config",
                "metric_config",
                "evaluation_profile",
                "metric_descriptors",
                "resource_limits",
            },
        )
        configuration.update(
            self.experiment.model_dump(
                mode="json",
                include={"runtime_model_selection", "latency_protocol", "formal"},
            ),
            system_digest=system_digest,
            models={
                role: model.model_dump(
                    mode="json", exclude={"display_name", "resolved_at"}
                )
                for role, model in self.experiment.model_artifacts.items()
            },
        )
        if self.research.pin:
            configuration["worker_identity_digest"] = research["worker_identity_digest"]
        query = self.plan.query_config
        adapter = self.experiment.adapter_config
        generation = adapter.get("generation")
        temperature = (
            generation.get("temperature") if isinstance(generation, dict) else None
        )
        # Jackson normalizes integral decimals before PostgreSQL persists jsonb.
        # Pin identical JSON types on both sides of the dispatch comparison.
        if isinstance(temperature, float) and temperature.is_integer():
            temperature = int(temperature)
        controls = {
            key: value for key, value in adapter.items() if key != "context_policy"
        }
        compared = {**configuration, "adapter": controls}
        if research.get("treatment") == VERSION_TREATMENT:
            # Only the installed build and the location of its executable may vary.
            compared.pop("worker_identity_digest")
            compared.pop("system_digest")
            compared["system"] = self.plan.system.model_dump(
                mode="json", exclude={"system_config_digest"}
            )
            compared["adapter"] = adapter
        return {
            **({"suite_binding": self.suite_binding} if self.suite_binding else {}),
            "experiment_id": self.plan.experiment_id,
            "plan_ref": self.reference.path,
            "plan_digest": self.reference.digest,
            "case_ids": list(self.plan.case_ids),
            "primary_scope": self.plan.primary_scope.model_dump(mode="json"),
            "release_id": self.plan.benchmark_release.release_id,
            "split": self.split,
            "release_digest": self.plan.benchmark_release.release_digest,
            "source_sha256": self.plan.original_document.source_sha256,
            "research": research,
            "system_digest": system_digest,
            "config_digest": digest_json({**configuration, "adapter": adapter}),
            "comparison_digest": digest_json(compared),
            "scorer_digest": self.plan.metric_descriptors[0].scorer_digest,
            "answer_scorer_version": ANSWER_SCORER_VERSION,
            "retrieval_candidate_k": query.retrieval_candidate_k,
            "final_context_k": query.final_context_k,
            "max_context_tokens": query.max_context_tokens,
            "temperature": temperature,
            "target_source_digest": adapter.get("expected_target_source_digest"),
            "context_policy": adapter.get("context_policy"),
            "query_mode": adapter.get("query_mode"),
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
            or dispatch.experiment_id != self.plan.experiment_id
            or self.reference.digest != dispatch.plan_digest
            or self.reference.path != dispatch.plan_ref
            or policy.formal_latency != frozen["formal_latency"]
            or policy.warmup_queries != frozen["warmup_queries"]
            or (policy.formal_latency and policy.concurrency != 1)
        ):
            raise ValueError("dispatch differs from the frozen plan")
        sealed = self.split == "sealed_test"
        if sealed or self.experiment.adapter_id in GATEWAY_FACTORIES:
            self.research.validate_policy(self.experiment, policy, sealed=sealed)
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


class BatchChecks:
    """One request's checked catalog and matrices. Never cache a run or an authorization."""

    def __init__(self, service: PlatformService) -> None:
        self._service = service
        self._resources = ExitStack()
        self._closed = False
        self._index: ReleaseIndex | None = None
        self.publications = PlanPublications()

    def __enter__(self) -> Self:
        if self._closed:
            raise ValueError("expired batch verification")
        return self

    def __exit__(self, *_exc) -> None:
        self._closed = True
        self._resources.close()

    def resolve(self, service: PlatformService, experiment_id: str) -> Admission:
        if self._closed or service is not self._service:
            raise ValueError("batch verification belongs to another request")
        return _resolve(service, experiment_id, self)

    def membership(self) -> ReleaseIndex:
        if self._closed:
            raise ValueError("expired batch verification")
        if self._index is None:
            self._service.home_access.require_managed()
            store = curation_store(self._service)
            self._index = self._resources.enter_context(store.release_index())
        return self._index

    @contextmanager
    def publication_guard(self) -> Iterator[None]:
        if self._closed:
            raise ValueError("expired batch verification")
        guard = self._index.publication_guard() if self._index else nullcontext()
        with guard:
            self.publications.verify()
            yield


def _catalog(
    service: PlatformService,
    plan: ResolvedRunPlanV2,
    batch: Batch | None,
    ordinal: int,
    index: ReleaseIndex | None,
) -> tuple[FormalDatasetReleaseService, Split]:
    public = service.formal_datasets
    if public is None:
        raise ValueError("release service unavailable")
    if (
        batch is None
        and not (service.paths.product / "curation").exists()
        and not has_history(service.paths)
    ):
        if is_projection(public, plan.benchmark_release.release_id):
            raise ValueError("missing suite registry for a public projection")
        return public, "dev"

    # The curator retains both partitions. Only a published development
    # Release may also exist in the standalone catalog.
    service.home_access.require_managed()
    if index is None:
        store = curation_store(service)
        membership = store.release_split
    else:
        store = index.store
        membership = index.release_split
    pin = plan.benchmark_release
    split = membership(
        pin.release_id,
        pin.release_digest,
        plan.original_document.source_sha256,
        expected=(
            SuitePosition(
                batch.suite_key,
                batch.revision,
                batch.manifest_digest,
                ordinal,
                batch.member_count,
            )
            if batch
            else None
        ),
    )
    try:
        private = store.formal.releases.get(pin.release_id)
    except FileNotFoundError:
        if split == "sealed_test" or batch or (split is None and is_projection(public, pin.release_id)):
            raise ValueError("missing controlled release") from None
        return public, "dev"
    if split is None or private.release_digest != pin.release_digest:
        raise ValueError("unregistered or conflicting release")
    if split == "dev":
        return public, "dev"
    try:
        public.releases.get(pin.release_id)
    except FileNotFoundError:
        return store.formal, "sealed_test"
    raise ValueError("sealed release also present in the public catalog")


def resolve(service: PlatformService, experiment_id: str) -> Admission:
    """Recheck catalog pins. RunExecutor checks all bytes after the first heartbeat."""
    return _resolve(service, experiment_id, None)


def _resolve(
    service: PlatformService, experiment_id: str, checks: BatchChecks | None
) -> Admission:
    experiment = service.experiments.get(experiment_id)
    store = service.resolved_run_plans
    path = store.root / f"{safe_id(experiment_id)}.json"
    reference = ResolvedRunPlanReferenceV2(
        path=f"{store.root.name}/{path.name}",
        digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    plan = store.get(reference)
    bound = binding(
        service.paths.home,
        experiment_id,
        reference.digest,
        plan.metric_descriptors[0].scorer_digest,
        seed=plan.seed,
        repetitions=plan.repetitions,
        publications=checks.publications if checks else None,
    )
    research = Research.resolve(
        service.paths.product / "managed-pins", experiment, plan
    )
    if bound is None and not research.synthetic:
        raise ValueError("managed execution requires a published plan batch")
    catalog, split = _catalog(
        service,
        plan,
        bound.batch if bound else None,
        bound.ordinal if bound else 0,
        checks.membership() if checks and bound else None,
    )
    if split == "sealed_test" and bound is None:
        raise ValueError("sealed execution requires a published plan batch")
    releases = catalog.releases
    release = releases.get(plan.benchmark_release.release_id)
    report = releases.reports.get(release.validation_report_digest)
    if (
        not plan.matches_experiment(experiment)
        or release.release_id != plan.benchmark_release.release_id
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
            service.system_resolver.experiment_key(experiment),
            expected_adapter_id=experiment.adapter_id,
            provider=plan.system.execution_provider,
            runtime_model_selection=experiment.runtime_model_selection,
        )
    ):
        raise ValueError("managed plan identity drift")
    if research.pin:
        # Earlier versions of the native profile support only naive retrieval.
        profile = (
            service.products.profiles.get(
                plan.system.worker_profile_id, plan.system.worker_profile_version
            )
            if service.products
            else None
        )
        if (
            profile is None
            or experiment.adapter_config["query_mode"] not in profile.query_modes
        ):
            raise ValueError("worker profile does not support the registered mode")
    if bound and (split == "dev") != bool(bound.batch.owner_id):
        raise ValueError("managed partition drift")
    if bound and research.synthetic:
        if bound.batch.deployment_digest != digest_json(
            plan.system.model_dump(mode="json")
        ):
            raise ValueError("simulation worker differs from its publication")
    elif bound:
        from rag_eval.managed.deployment import Deployment

        deployment = Deployment.load(service, bound.batch.deployment_digest)
        if tuple(sorted(deployment.arms)) != bound.batch.arm_codes:
            raise ValueError("deployment arms differ from frozen batch")
        arm = deployment.arms[bound.code]
        if (
            arm.pin != research.pin
            or arm.system != plan.system
            or arm.connection_id != experiment.connection_id
            or arm.connection_digest != experiment.connection_digest
        ):
            raise ValueError("managed deployment or partition drift")
    return Admission(
        experiment,
        plan,
        reference,
        catalog,
        split,
        research,
        bound.metadata() if bound else None,
    )
