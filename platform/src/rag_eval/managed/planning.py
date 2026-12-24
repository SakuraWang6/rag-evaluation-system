"""Custodian-only suite planning. No model calls, execution grants or cancellations."""

from __future__ import annotations

from pathlib import Path

from rag_eval.adapters.model_binding import bind_adapter_models
from rag_eval.artifact_contract import (
    artifact_digest,
    canonical_artifact_bytes,
    freeze_artifact,
)
from rag_eval.contracts.benchmark import NativeBenchmarkReleaseV2
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelLock,
)
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.suites import ReleaseIndex
from rag_eval.managed.admission import Admission, _catalog
from rag_eval.managed.bindings import Batch, PlanRequest, Publication
from rag_eval.managed.deployment import DEVELOPMENT, Deployment
from rag_eval.managed.engine import preflight
from rag_eval.managed.protocols import VERSION_TREATMENT, protocol_by_version
from rag_eval.managed.research import Research
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.runtime_admission import admit_new_public_experiment
from rag_eval.service import PlatformService


def _formal(batch: Batch, deployment: Deployment, ordinal: int) -> dict:
    if deployment.protocol_version == DEVELOPMENT:
        return {}
    protocol = protocol_by_version(deployment.protocol_version)
    analysis = AnalysisContract(analysis_seed=batch.seed)
    latency = LatencyProtocol()
    locks = {
        "analysis_contract_digest": artifact_digest(analysis),
        "latency_protocol_digest": artifact_digest(latency),
    }
    control = "adapter" if protocol.treatment == VERSION_TREATMENT else "system"
    controls = ["query", control, "seed", "repetitions"]
    if protocol.treatment == "adapter.context_policy":
        controls.append("adapter.generation")
    spec = ComparisonSpec(
        comparison_id=batch.experiment_id(ordinal, "pair"),
        tier="strict_controlled",
        experiment_ids=[batch.experiment_id(ordinal, role) for role in protocol.pair],
        primary_metrics=["answer_pass_rate"],
        controlled_factors=controls,
        treatment_factors=[protocol.treatment],
        model_lock_digest=artifact_digest(ModelLock(models=deployment.models)),
        **locks,
    )
    return {
        **locks,
        "formal": True,
        "analysis_contract": analysis,
        "latency_protocol": latency,
        "comparison_spec": spec,
        "comparison_spec_digest": artifact_digest(spec),
    }


def _build(
    service: PlatformService,
    batch: Batch,
    deployment: Deployment,
    ordinal: int,
    code: str,
    benchmark: NativeBenchmarkReleaseV2,
    index: ReleaseIndex,
) -> Admission:
    arm = deployment.arms[code]
    connection = service.products.get_connection(arm.connection_id)
    profile = service.products.profiles.get(
        connection.profile_id, connection.profile_version
    )
    config = {
        **profile.defaults["adapter_config"],
        **connection.adapter_overrides,
        "generation": {"seed": batch.seed, "temperature": 0.0},
    }
    bind_adapter_models(
        config, profile, connection.connection_mode, deployment.selection
    )
    models = (
        deployment.models
        if profile.retrieval_supported
        else {"llm": deployment.models["llm"]}
    )
    experiment = ExperimentSpec(
        experiment_id=batch.experiment_id(ordinal, code),
        connection_id=arm.connection_id,
        connection_digest=arm.connection_digest,
        system_id=arm.system.system_id,
        adapter_id=arm.system.adapter_id,
        adapter_config=config,
        query_config=profile.defaults["query_config"],
        metric_config=profile.defaults["metric_config"],
        dataset_release_id=benchmark.release_id,
        case_selection_id=benchmark.case_selection_id,
        seed=batch.seed,
        repetitions=batch.repetitions,
        model_artifacts=models,
        model_lock_digest=artifact_digest(ModelLock(models=models)),
        runtime_model_selection=deployment.selection,
        **_formal(batch, deployment, ordinal),
    )
    resolver = service.system_resolver
    if (
        resolver.plan_identity(
            resolver.experiment_key(experiment),
            expected_adapter_id=experiment.adapter_id,
            runtime_model_selection=deployment.selection,
        )
        != arm.system
    ):
        raise ValueError("system configuration drift")
    plan = admit_new_public_experiment(
        experiment, benchmark, system_identity=arm.system, profile=profile
    )
    if any(m.scorer_digest != batch.scorer_digest for m in plan.metric_descriptors):
        raise ValueError("scorer changed during suite planning")
    research = Research.resolve(
        service.paths.product / "managed-pins", experiment, plan
    )
    if not research.pin or research.pin != arm.pin:
        raise ValueError("unverified deployment")
    catalog, split = _catalog(service, plan, batch, ordinal, index)
    reference = ResolvedRunPlanReferenceV2(
        path=f"{service.resolved_run_plans.root.name}/{experiment.experiment_id}.json",
        digest=artifact_digest(plan),
    )
    return Admission(experiment, plan, reference, catalog, split, research)


def _publish(
    service: PlatformService,
    batch: Batch,
    entries: list[Admission],
    index: ReleaseIndex,
) -> None:
    """Verify all conflicts before writing. Uncommitted files cannot be resolved."""
    publication = Publication.from_plans(
        batch=batch,
        plans={item.plan.experiment_id: item.reference.digest for item in entries},
    )
    marker = batch.path(service.paths.home)
    published = marker.exists()
    if marker.is_symlink():
        raise ValueError("existing batch differs")
    missing: list[Path] = []
    for item in entries:
        name = f"{item.plan.experiment_id}.json"
        for root, artifact in (
            (service.resolved_run_plans.root, item.plan),
            (service.experiments.root, item.experiment),
        ):
            path = root / name
            if path.is_symlink():
                raise ValueError("invalid plan location")
            if not path.exists() and not published:
                missing.append(path)
            elif path == service.experiments.root / name:
                if service.experiments.get(item.experiment.experiment_id) != artifact:
                    raise ValueError("experiment conflict")
            elif path.read_bytes() != canonical_artifact_bytes(artifact):
                raise ValueError("plan conflict")
    if published:
        expected = canonical_artifact_bytes(publication)
        with index.publication_guard():
            if marker.is_symlink() or marker.read_bytes() != expected:
                raise ValueError("existing batch differs")
            return
    try:
        for item in entries:
            service.resolved_run_plans.create(item.plan)
            service.experiments.create(item.experiment)
        with index.publication_guard():
            freeze_artifact(publication, marker)
    except Exception:
        for path in missing:
            path.unlink(missing_ok=True)
        raise


def create_plans(service: PlatformService, request: PlanRequest) -> dict:
    service.home_access.require_managed()
    store = curation_store(service)
    suite = store.verify(request.suite_key, request.revision, request.manifest_digest)
    deployment = Deployment.load(service, request.deployment_digest)
    batch = Batch(
        **request.model_dump(),
        member_count=len(suite.members),
        arm_codes=tuple(sorted(deployment.arms)),
    )
    development = suite.split == "dev"
    if development != bool(batch.owner_id) or (
        not development and deployment.protocol_version == DEVELOPMENT
    ):
        raise ValueError("owner and deployment must match the suite partition")
    catalog = service.formal_datasets if development else store.formal
    references = []
    entries = []
    with store.release_index() as index:
        for ordinal, member in enumerate(suite.members):
            benchmark = catalog.resolve_native_benchmark(
                member.release_id, seed=batch.seed
            )
            if benchmark.release_digest != member.release_digest:
                raise ValueError("release drift")
            for code in deployment.arms:
                item = _build(
                    service, batch, deployment, ordinal, code, benchmark, index
                )
                if (
                    item.split != suite.split
                    or len(item.plan.case_ids) != member.case_count
                ):
                    raise ValueError("member coverage drift")
                if ordinal == 0:
                    preflight(service, item)
                entries.append(item)
                references.append(
                    {
                        "experiment_id": item.experiment.experiment_id,
                        **(
                            {"plan_digest": item.reference.digest}
                            if development
                            else {"arm_code": code}
                        ),
                    }
                )
        store.verify(batch.suite_key, batch.revision, batch.manifest_digest)
        _publish(service, batch, entries, index)
    return {
        "suite_key": suite.suite_key,
        "revision": suite.revision,
        "manifest_digest": suite.manifest_digest,
        "plans": references,
    }
