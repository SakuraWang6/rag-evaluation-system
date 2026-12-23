"""Build and exercise two five-case development suites from synthetic sources."""

from __future__ import annotations

import sys
from importlib.resources import files
from pathlib import Path

from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.datasets.public_import import PublicSourceMetadata, import_public_dataset
from rag_eval.datasets.suites import BenchmarkSuiteManifest, SuiteRequest
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.service import PlatformService
from rag_eval.systems import SystemRegistration
from rag_eval.worker.process import WorkerCommand

# Pin the distributed bytes independently of the local dataset catalog. A new
# fixture needs a new revision, even if it would still yield five valid cases.
_FIXTURES = {
    "qasper": "4c8dd276a9cab8d92829fbd662152b8efa1c37ec1f69a1fe85779418e466f118",
    "tatqa": "4f22c51210312f6c8515b2e3ec1eae86ddb024c15056b9008af7a95c887b9b09",
}


def build_quick_demo(service: PlatformService) -> tuple[BenchmarkSuiteManifest, ...]:
    """Freeze only the two bundled sources. Never sample an existing catalog."""

    if service.formal_datasets is None:
        raise ValueError("quick-demo requires the platform product layer")
    store = curation_store(service)
    root = files("rag_eval").joinpath("resources", "quick-demo")
    requests = []
    for dataset, checksum in _FIXTURES.items():
        result = import_public_dataset(
            store.formal,
            source=root.joinpath(f"{dataset}.json").read_bytes(),
            metadata=PublicSourceMetadata(
                dataset=dataset,
                revision="synthetic-1",
                source_sha256=checksum,
                license="Original synthetic example",
                distribution_terms="May be redistributed with this development demo.",
                source_split="dev",
                annotations_available=True,
                synthetic=True,
                reviewer="quick-demo-fixture",
            ),
        )
        if result.exclusions or len(result.documents) != 1 or result.case_count != 5:
            raise ValueError(f"incomplete quick-demo import for {dataset}")
        requests.append(
            SuiteRequest(
                suite_key=f"quick-demo-{dataset}",
                revision=3,
                domain=dataset,
                split="dev",
                imports=(result,),
            )
        )
    manifests = store.freeze(*requests)
    if {suite.domain for suite in manifests} != _FIXTURES.keys():
        raise ValueError("quick-demo requires both development suites")
    for suite in manifests:
        store.verify(suite.suite_key, suite.revision, suite.manifest_digest)
        if (
            suite.split != "dev"
            or suite.pool_key is not None
            or suite.post_partition.cases != 5
            or len(suite.members) != 1
        ):
            raise ValueError(f"invalid development suite for {suite.domain}")
    for suite in manifests:
        _publish_development(suite, store.formal, service.formal_datasets)
    return manifests


def _local_fake_worker(service: PlatformService) -> WorkerCommand:
    """Keep the Worker wire identity and preserve any user registration."""

    registration = SystemRegistration(
        system_id="fake-rag",
        adapter_id="fake",
        adapter_factory="rag_eval.adapters.fake:create_worker_definition",
        python_executable=sys.executable,
        environment={"PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )
    if not service.system_resolver.exists(registration.system_id):
        service.systems.register(registration)
    command = service.system_resolver.resolve(registration.system_id).command
    if command not in (
        registration.worker_command(),
        registration.model_copy(update={"environment": {}}).worker_command(),
    ):
        raise ValueError(
            "quick-demo requires the built-in fake-rag worker. Use a fresh --home."
        )
    return command


def run_quick_demo(service: PlatformService) -> dict[str, object]:
    """Admit and verify one local Native v2 Run per development document."""

    manifests = build_quick_demo(service)
    assert service.formal_datasets is not None
    command = _local_fake_worker(service)
    scorer_key = scorer_source_digest().removeprefix("sha256:")[:16]
    runs = []
    for suite in manifests:
        member = suite.members[0]
        benchmark = service.formal_datasets.resolve_native_benchmark(member.release_id)
        experiment = ExperimentSpec(
            experiment_id=f"{suite.suite_key}-v{suite.revision}-{scorer_key}",
            display_name=f"Development demo · {suite.domain}",
            dataset_release_id=benchmark.release_id,
            case_selection_id=benchmark.case_selection_id,
            system_id="fake-rag",
            adapter_id="fake",
            query_config={
                "generate_answer": True,
                "retrieval_candidate_k": 5,
                "final_context_k": 3,
                "max_context_tokens": 2048,
                "generation_options": {},
            },
            metric_config={"k_values": [1, 3, 5]},
        )
        reference = service.admit_new_public_experiment(experiment)
        service.experiments.create(experiment)
        record = service.executor.execute(
            experiment,
            command,
            resolved_plan=service.resolved_run_plans.get(reference),
            resolved_plan_reference=reference,
        )
        reader = service.run_history.artifact_reader(record.run_id)
        if not reader.verify().valid:
            raise ValueError(
                f"quick-demo artifact verification failed for {record.run_id}"
            )
        cases = reader.cases()
        if len(cases) != 5 or any(case.status != "completed" for case in cases):
            raise ValueError(f"incomplete quick-demo run {record.run_id}")
        runs.append(
            {
                "suite_key": suite.suite_key,
                "revision": suite.revision,
                "manifest_digest": suite.manifest_digest,
                "release_id": member.release_id,
                "run_id": record.run_id,
                "artifact_digest": record.artifact_digest,
                "verified_cases": len(cases),
            }
        )
    return {
        "mode": "quick-demo",
        "split": "dev",
        "adapter": "fake",
        "verified_cases": sum(run["verified_cases"] for run in runs),
        "runs": runs,
    }
