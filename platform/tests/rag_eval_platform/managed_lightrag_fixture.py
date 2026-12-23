"""A local Worker and a synthetic upstream exercise the sealed A/B protocol."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from rag_eval.adapters.model_binding import bind_adapter_models
from rag_eval.artifact_contract import artifact_digest
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelArtifactIdentity,
    ModelLock,
)
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.datasets.curation import curation_store
from rag_eval.llm import LLMHealthStatus, LLMProviderConfig, LLMProviderKind
from rag_eval.managed.research import WorkerPin
from rag_eval.products import SystemConnection
from rag_eval.runs.plans import digest_json
from rag_eval.runtime_admission import admit_new_public_experiment
from rag_eval.storage.atomic import atomic_write_json
from tests.rag_eval_platform.test_suites import _import, _paper, _request

_MODELS = {"llm": "test-chat", "embedding": "test-embed"}


def _probe_worker(executable: str):
    cache = Path(os.environ["TIKTOKEN_CACHE_DIR"])
    assert Path(executable).is_absolute() and cache.is_absolute() and cache.is_dir()
    output = subprocess.check_output(
        [
            executable,
            "-I",
            "-c",
            """
import json
from rag_eval_lightrag_adapter.adapter import create_worker_definition, package_source_digest
print(json.dumps([create_worker_definition().identity.model_dump(), package_source_digest("lightrag")]))
""",
        ],
        env={"PATH": os.environ["PATH"], "TIKTOKEN_CACHE_DIR": str(cache)},
        timeout=30,
        text=True,
    )
    identity, digest = json.loads(output)
    return WorkerIdentityV2.model_validate(identity), digest


def _routes(llm):
    # This unreachable endpoint must never be visible to the managed Worker.
    current = llm.current()
    provider = LLMProviderConfig(
        provider_id="mock",
        display_name="Synthetic gateway",
        kind=LLMProviderKind.OPENAI_COMPATIBLE,
        endpoint="https://mock.invalid/v1",
        model=_MODELS["llm"],
        embedding_model=_MODELS["embedding"],
    )
    llm.save(
        [*current.providers, provider],
        current.bindings,
        actor="fixture",
        reason="gateway test",
    )
    llm.update_health(
        "mock",
        status=LLMHealthStatus.HEALTHY,
        message=None,
        models=list(_MODELS.values()),
        chat_models=[_MODELS["llm"]],
        embedding_models=[_MODELS["embedding"]],
    )
    return llm.runtime_model_selection(
        generation_provider_id="mock",
        generation_model=_MODELS["llm"],
        embedding_provider_id="mock",
        embedding_model=_MODELS["embedding"],
    )


def prepare_native_pair(service, home: Path) -> None:
    python = os.environ["RAG_EVAL_LIGHTRAG_WORKER_PYTHON"]
    worker, target = _probe_worker(python)
    profile = service.products.profiles.get("lightrag", "1.1.0")
    service.products.save_connection(
        SystemConnection(
            system_id=profile.system_id,
            display_name="Native A/B",
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            python_executable=python,
        )
    )
    routes = _routes(service.llm)
    system = service.system_resolver.plan_identity(
        "lightrag", expected_adapter_id="lightrag", runtime_model_selection=routes
    )
    pin = WorkerPin(
        system_digest=digest_json(system.model_dump(mode="json")),
        worker=worker,
        model_transport="gateway",
        required_models=tuple(f"mock/{name}@r1" for name in _MODELS.values()),
    )
    root = service.paths.product / "managed-pins"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_json(
        root / f"{pin.system_digest[7:]}.json", pin.model_dump(mode="json")
    )

    paper = _paper("native", "Water filtration in Reedbank Basin.", title="Field study")
    paper["full_text"] = [
        {
            "section_name": "Study site",
            "paragraphs": [
                (
                    "Reedbank Basin is a wetland. The North River flows into Reedbank Basin. "
                    "Researchers studied water filtration in Reedbank Basin."
                )
            ],
        }
    ]
    store = curation_store(service)
    (suite,) = store.freeze(_request(_import(store, paper), "native-paper"))
    benchmark = store.formal.resolve_native_benchmark(
        suite.members[0].release_id, seed=17
    )

    artifacts = {
        role: ModelArtifactIdentity(
            display_name=name,
            requested_ref=name,
            revision="r1",
            resolver="mock",
            resolved_at=datetime.now(UTC),
            verified=True,
        )
        for role, name in _MODELS.items()
    }
    latency = LatencyProtocol()
    analysis = AnalysisContract(analysis_seed=17)
    locks = {
        "model_lock_digest": artifact_digest(ModelLock(models=artifacts)),
        "analysis_contract_digest": artifact_digest(analysis),
        "latency_protocol_digest": artifact_digest(latency),
    }
    spec = ComparisonSpec(
        comparison_id="native-policy",
        tier="strict_controlled",
        experiment_ids=["native-A", "native-B"],
        primary_metrics=["answer_pass_rate"],
        controlled_factors=["query", "system", "seed", "repetitions"],
        treatment_factors=["adapter.context_policy"],
        **locks,
    )
    plans = []
    for code, policy in (("A", "native"), ("B", "protected_text_kg")):
        config = {
            **profile.defaults["adapter_config"],
            "query_mode": "mix",
            "context_policy": policy,
            "generation": {"seed": 17, "temperature": 0.25},
            "expected_target_source_digest": target,
        }
        bind_adapter_models(config, profile, "managed_worker", routes)
        experiment = ExperimentSpec(
            experiment_id=f"native-{code}",
            dataset_release_id=benchmark.release_id,
            system_id="lightrag",
            adapter_id="lightrag",
            adapter_config=config,
            query_config=profile.defaults["query_config"],
            metric_config=profile.defaults["metric_config"],
            case_selection_id=benchmark.case_selection_id,
            seed=17,
            repetitions=2,
            formal=True,
            model_artifacts=artifacts,
            runtime_model_selection=routes,
            analysis_contract=analysis,
            latency_protocol=latency,
            comparison_spec=spec,
            comparison_spec_digest=artifact_digest(spec),
            **locks,
        )
        plan = admit_new_public_experiment(
            experiment, benchmark, system_identity=system
        )
        service.resolved_run_plans.create(plan)
        service.experiments.create(experiment)
        plans.append({"experiment_id": experiment.experiment_id, "arm_code": code})
    atomic_write_json(
        home / "native-suite.json",
        {
            "suite_key": suite.suite_key,
            "revision": suite.revision,
            "manifest_digest": suite.manifest_digest,
            "plans": plans,
        },
    )
