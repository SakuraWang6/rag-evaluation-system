"""A local Worker and a synthetic upstream exercise the sealed A/B protocol."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import venv
from datetime import UTC, datetime
from importlib import import_module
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
    for code, policy in (("A", "native"), ("B", "protected_text_kg")):
        service.products.save_connection(
            SystemConnection(
                connection_id=f"mix-{code}",
                system_id=profile.system_id,
                display_name=f"Native {code}",
                profile_id=profile.profile_id,
                profile_version=profile.profile_version,
                python_executable=python,
                adapter_overrides={
                    "query_mode": "mix",
                    "context_policy": policy,
                    "expected_target_source_digest": target,
                },
            )
        )
    routes = _routes(service.llm)
    system = service.system_resolver.plan_identity(
        "mix-A", expected_adapter_id="lightrag", runtime_model_selection=routes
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

    benchmark, suite = _benchmark(service)
    artifacts, latency, analysis, locks = _locks()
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
        connection = service.products.get_connection(f"mix-{code}")
        experiment = ExperimentSpec(
            connection_id=connection.key,
            connection_digest=connection.configuration_digest(),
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
    for code, adapter in (("C", "hybrid-rag"), ("D", "closed-book")):
        reference = service.products.profiles.latest(adapter)
        service.products.save_connection(
            SystemConnection(
                system_id=adapter,
                display_name=adapter,
                profile_id=reference.profile_id,
                profile_version=reference.profile_version,
                python_executable=sys.executable,
            )
        )
        system = service.system_resolver.plan_identity(
            adapter, expected_adapter_id=adapter, runtime_model_selection=routes
        )
        module, factory = system.adapter_factory.split(":")
        identity = getattr(import_module(module), factory)().identity
        models = artifacts if code == "C" else {"llm": artifacts["llm"]}
        pin = WorkerPin(
            system_digest=digest_json(system.model_dump(mode="json")),
            worker=identity,
            model_transport="gateway",
            required_models=tuple(
                f"mock/{model.requested_ref}@r1" for model in models.values()
            ),
        )
        atomic_write_json(
            root / f"{pin.system_digest[7:]}.json", pin.model_dump(mode="json")
        )
        config = {
            **reference.defaults["adapter_config"],
            "generation": {"seed": 17, "temperature": 0.25},
        }
        bind_adapter_models(config, reference, "managed_worker", routes)
        experiment = ExperimentSpec.model_validate(
            {
                **experiment.model_dump(),
                "experiment_id": f"native-{code}",
                "system_id": adapter,
                "connection_id": None,
                "connection_digest": None,
                "adapter_id": adapter,
                "adapter_config": config,
                "model_artifacts": models,
                "model_lock_digest": artifact_digest(ModelLock(models=models)),
            }
        )
        service.resolved_run_plans.create(
            admit_new_public_experiment(experiment, benchmark, system_identity=system)
        )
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


def _benchmark(service):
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
    return benchmark, suite


def _locks():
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
    return artifacts, latency, analysis, locks


def _variant(home: Path) -> Path:
    """Build a local synthetic second implementation, without changing the installation."""
    from rag_eval_hybrid_rag_adapter import retrieval

    root = home / "versions" / "candidate"
    venv.EnvBuilder(symlinks=True).create(root)
    packages = next(root.glob("lib/python*/site-packages"))
    # Make the already installed dependencies available offline. The copy of the
    # Worker lives inside this temporary interpreter and takes precedence.
    paths = [
        p for p in sys.path if p and p.endswith(("/site-packages", "/platform/src"))
    ]
    (packages / "fixture.pth").write_text("\n".join(paths) + "\n")
    original = Path(retrieval.__file__).parent
    copy = shutil.copytree(
        original, packages / original.name, ignore=shutil.ignore_patterns("__pycache__")
    )
    source = copy / "retrieval.py"
    code = source.read_text()
    assert "K1 = 1.2" in code
    source.write_text(code.replace("K1 = 1.2", "K1 = 1.5"))
    return root / "bin" / "python"


def prepare_versions(service, home: Path) -> None:
    """Two actual Hybrid builds, their measured identities and independent index builds."""
    profile = service.products.profiles.latest("hybrid-rag")
    routes = _routes(service.llm)
    benchmark, suite = _benchmark(service)
    artifacts, latency, analysis, locks = _locks()
    spec = ComparisonSpec(
        comparison_id="version",
        tier="strict_controlled",
        experiment_ids=["version-baseline", "version-candidate"],
        primary_metrics=["answer_pass_rate"],
        controlled_factors=["query", "adapter", "seed", "repetitions"],
        treatment_factors=["system.system_config_digest"],
        **locks,
    )
    config = {
        **profile.defaults["adapter_config"],
        "generation": {"seed": 17, "temperature": 0.25},
    }
    bind_adapter_models(config, profile, "managed_worker", routes)
    pins = service.paths.product / "managed-pins"
    pins.mkdir(mode=0o700, parents=True, exist_ok=True)
    plans = []
    for code, runtime in (
        ("baseline", sys.executable),
        ("candidate", str(_variant(home))),
    ):
        connection = service.products.save_connection(
            SystemConnection(
                connection_id=f"version-{code}",
                system_id=profile.system_id,
                display_name=code,
                profile_id=profile.profile_id,
                profile_version=profile.profile_version,
                python_executable=runtime,
            )
        )
        system = service.system_resolver.plan_identity(
            connection.key,
            expected_adapter_id=profile.adapter_id,
            runtime_model_selection=routes,
        )
        observed = subprocess.check_output(
            [
                runtime,
                "-I",
                "-c",
                (
                    "from rag_eval_hybrid_rag_adapter.adapter import create_worker_definition; "
                    "print(create_worker_definition().identity.model_dump_json())"
                ),
            ],
            timeout=20,
        )
        pin = WorkerPin(
            system_digest=digest_json(system.model_dump(mode="json")),
            worker=WorkerIdentityV2.model_validate_json(observed),
            model_transport="gateway",
            required_models=tuple(f"mock/{name}@r1" for name in _MODELS.values()),
        )
        atomic_write_json(
            pins / f"{pin.system_digest[7:]}.json", pin.model_dump(mode="json")
        )
        experiment = ExperimentSpec(
            experiment_id=connection.key,
            dataset_release_id=benchmark.release_id,
            connection_id=connection.key,
            connection_digest=connection.configuration_digest(),
            system_id=profile.system_id,
            adapter_id=profile.adapter_id,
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
        service.resolved_run_plans.create(
            admit_new_public_experiment(experiment, benchmark, system_identity=system)
        )
        service.experiments.create(experiment)
        plans.append({"experiment_id": experiment.experiment_id, "arm_code": code})
    atomic_write_json(
        home / "version-suite.json",
        {
            "suite_key": suite.suite_key,
            "revision": suite.revision,
            "manifest_digest": suite.manifest_digest,
            "plans": plans,
        },
    )
