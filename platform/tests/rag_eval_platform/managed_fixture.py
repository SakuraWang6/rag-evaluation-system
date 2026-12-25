"""Test-only managed engine, native release and fault points for ManagedJobsTest."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from rag_eval.adapters.fake import create_worker_definition
from rag_eval.worker.app import WorkerDefinition
from tests.rag_eval_platform.index_worker_fixture import NondeterministicGraph


def _rank_fixture(result, reverse, *, hide_context=False):
    """Vary two spare ranks and optionally omit final context before publication."""
    from rag_eval.contracts.observation import (
        ObservationCompleteness,
        ObservationStatus,
        UnifiedTrace,
    )

    trace = result.trace
    source = trace.ingestion_catalog.items[0]
    original = trace.raw_retrieval.items[0]
    extras = [
        source.model_copy(update={"native_chunk_id": f"rank-fixture-{name}"})
        for name in ("x", "y")
    ]

    def order(stage, tail):
        spare = tuple(
            original.model_copy(
                update={"native_chunk_id": chunk.native_chunk_id, "native_rank": rank}
            )
            for rank, chunk in enumerate(tail, 2)
        )
        return stage.model_copy(update={"items": (original, *spare)})

    fields = dict(trace)
    for key in ("schema_version", "trace_digest", "provenance_map_digest"):
        fields.pop(key)
    fields.update(
        ingestion_catalog=trace.ingestion_catalog.model_copy(
            update={"items": (source, *extras)}
        ),
        raw_retrieval=order(trace.raw_retrieval, extras),
        ranked_retrieval=order(trace.ranked_retrieval, extras[::-1] if reverse else extras),
    )
    if hide_context:
        fields["final_context"] = trace.final_context.model_copy(
            update={
                "items": (),
                "observation_status": ObservationStatus.UNOBSERVED,
                "completeness": ObservationCompleteness.UNKNOWN,
                "proven_prefix_depth": None,
                "reason": "fixture omits the generator context",
            }
        )
    return result.model_copy(update={"trace": UnifiedTrace.build(**fields)})


class ManagedGraph(NondeterministicGraph):
    """Fail in an actual isolated Worker, or make one real Java gateway call."""

    async def prepare(self, original_docx, resolved_config):
        if resolved_config.adapter_config.get("observe_synthetic_cells"):
            self.capabilities = self.capabilities.model_copy(update={"provenance": True})
            self.sidecar = Path(resolved_config.source_dir) / original_docx.canonical_catalog_path
        return await super().prepare(original_docx, resolved_config)

    async def query(self, prepared_system, request):
        config = prepared_system.effective_config
        if config.get("crash"):
            (self.work / "sent").touch()
            os._exit(73)
        if model := config.get("model_name"):
            from rag_eval.managed.gateway import gateway_call

            result = await gateway_call(
                "/v1/chat/completions",
                {
                    "model": model,
                    "messages": [{"role": "user", "content": request.question}],
                },
            )
            assert result["choices"][0]["message"]["content"] == "private-answer"
        result = await super().query(prepared_system, request)
        if config.get("paired_rank_fixture"):
            return _rank_fixture(
                result, config["context_policy"] == "protected_text_kg",
                hide_context=config.get("omit_context_fixture", False),
            )
        if "营业收入" in request.question and "百分之几" in request.question:
            from rag_eval.contracts.observation import ContentObservation, UnifiedTrace

            trace = result.trace
            cells = trace.final_context.items[0].content.splitlines()
            start = cells.index("营业收入") + 1
            previous, current = map(int, cells[start : start + 2])
            change = f"{(current - previous) / previous:.0%}"
            fields = dict(trace)
            for key in ("schema_version", "trace_digest", "provenance_map_digest"):
                fields.pop(key)
            if config.get("observe_synthetic_cells"):
                from tests.rag_eval_platform.managed_revenue_fixture import record_cells

                record_cells(fields, self.sidecar, cells[start : start + 2])
            fields["answer"] = ContentObservation.observed(change)
            return result.model_copy(update={"trace": UnifiedTrace.build(**fields)})
        return result


def worker() -> WorkerDefinition:
    return WorkerDefinition(ManagedGraph(), create_worker_definition().identity)


def pin_synthetic(service, plan):
    """Only the offline fixture builder attests to the synthetic source."""
    root = service.paths.product / "managed-pins"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    release = plan.benchmark_release.release_digest
    (root / f"{release}.synthetic").write_text(plan.original_document.source_sha256)


def _release(root):
    from rag_eval.authoring.models import AnswerEvidenceCandidate, CandidateEvidence
    from tests.rag_eval_platform.test_formal_release_lineage import (
        _approve,
        _case_id,
        _workflow,
    )

    authoring, dataset, candidate, _, formal, target = _workflow(root)
    _approve(authoring, dataset, candidate)
    cases = [_case_id(formal, candidate)]
    for question in (
        "How long is the table latency?",
        "What response time is recorded in ms?",
        "Which value appears next to 延迟?",
        "Give the measured delay and units.",
    ):
        candidate = authoring.workflow.create_question(
            authoring.get(dataset.authoring_dataset_id),
            editor="authoring-author",
            target_id=target.target_id,
            question=question,
        )
        authoring.workflow.resolve_answer_evidence(
            authoring.get(dataset.authoring_dataset_id),
            editor="authoring-author",
            candidate_id=candidate.candidate_id,
            resolution=AnswerEvidenceCandidate(
                answer_kind="text",
                canonical_answer="42 ms",
                evidence=[
                    CandidateEvidence(source_object_id=target.primary_object_ids[0])
                ],
            ),
        )
        _approve(authoring, dataset, candidate)
        cases.append(_case_id(formal, candidate))
    release = formal.freeze(
        dataset.authoring_dataset_id,
        release_version="managed-1",
        case_ids=tuple(cases),
        actor="release-manager",
    )
    return formal, release.release_id, sorted(cases)


def fixture(home: Path, *, managed_secret: str | None = None):
    from rag_eval.authoring.service import AuthoringService
    from rag_eval.contracts.benchmark import benchmark_case_selection_id
    from rag_eval.contracts.research import LatencyProtocol
    from rag_eval.contracts.run import ExperimentSpec
    from rag_eval.datasets.formal import FormalDatasetReleaseService
    from rag_eval.service import PlatformService
    from rag_eval.storage.layout import PlatformPaths
    from rag_eval.systems import SystemRegistration

    service = PlatformService(
        PlatformPaths(home), product_enabled=True, managed_secret=managed_secret
    )
    if service.experiments.list():
        formal = FormalDatasetReleaseService(
            authoring_store=AuthoringService(home / "authoring").store,
            release_root=home / "formal-releases",
        )
        service.formal_datasets = service.executor.benchmark_service = formal
        return service

    formal, release, cases = _release(home)
    service.formal_datasets = service.executor.benchmark_service = formal
    service.systems.register(
        SystemRegistration(
            system_id="fake-rag",
            adapter_id="fake",
            adapter_factory="tests.rag_eval_platform.managed_fixture:worker",
            python_executable=sys.executable,
            environment={"PYTHONPATH": os.environ["PYTHONPATH"]},
        )
    )
    for name, config in {
        "A": {"query_mode": "mix", "context_policy": "native"},
        "B": {"query_mode": "mix", "context_policy": "protected_text_kg"},
        "drift": {
            "query_mode": "mix",
            "context_policy": "protected_text_kg",
            "chunk": 2,
        },
        "one": {},
        "crash": {"crash": True},
        "model": {"model_name": "test-chat"},
        "throttle": {"model_name": "rps"},
        "scale": {},
        "scale-model": {"model_name": "test-chat"},
    }.items():
        serial_study = name in {"scale", "scale-model"}
        selected = cases if serial_study or name in {"A", "B", "drift"} else cases[:1]
        if name == "throttle":
            selected = cases[:2]
        experiment = ExperimentSpec(
            experiment_id=name,
            system_id="fake-rag",
            adapter_id="fake",
            dataset_release_id=release,
            case_ids=selected,
            case_selection_id=benchmark_case_selection_id(
                selected, policy="explicit", seed=17
            ),
            seed=17,
            repetitions=2 if serial_study else 1,
            latency_protocol=LatencyProtocol() if serial_study else None,
            adapter_config=config,
            query_config={
                "generate_answer": True,
                "retrieval_candidate_k": 20,
                "final_context_k": 5,
                "max_context_tokens": 4000,
                "generation_options": {},
            },
            metric_config={"k_values": [1, 3, 5]},
        )
        reference = service.admit_new_public_experiment(experiment)
        pin_synthetic(service, service.resolved_run_plans.get(reference))
        service.experiments.create(experiment)
    return service


def publish_fixture_plans(service, suite, base, arms):
    """Publish a complete, content-addressed batch for the offline fake Worker."""
    from rag_eval.artifact_contract import freeze_artifact
    from rag_eval.datasets.curation import curation_store
    from rag_eval.evaluation.unified.scorer import scorer_source_digest
    from rag_eval.managed.bindings import Batch, Publication
    from rag_eval.runs.plans import digest_json
    from rag_eval.runtime_admission import admit_new_public_experiment

    assert suite.synthetic_source
    identity = service.system_resolver.plan_identity("fake-rag", expected_adapter_id="fake")
    batch = Batch(
        member_count=len(suite.members),
        arm_codes=tuple(sorted(arms)),
        suite_key=suite.suite_key,
        revision=suite.revision,
        manifest_digest=suite.manifest_digest,
        deployment_digest=digest_json(identity.model_dump(mode="json")),
        scorer_digest=scorer_source_digest(),
        owner_id="researcher-1" if suite.split == "dev" else None,
        seed=base.seed,
        repetitions=base.repetitions,
    )
    store = curation_store(service)
    published, refs = {}, []
    for ordinal, member in enumerate(suite.members):
        benchmark = store.formal.resolve_native_benchmark(member.release_id, seed=base.seed)
        for arm, config in arms.items():
            name = batch.experiment_id(ordinal, arm)
            experiment = base.model_copy(
                update={
                    "experiment_id": name,
                    "dataset_release_id": member.release_id,
                    "case_ids": None,
                    "case_selection_id": benchmark.case_selection_id,
                    "adapter_config": config,
                }
            )
            plan = admit_new_public_experiment(experiment, benchmark, system_identity=identity)
            reference = service.resolved_run_plans.create(plan)
            pin_synthetic(service, plan)
            service.experiments.create(experiment)
            published[name] = reference.digest
            refs.append({"experiment_id": name, "arm_code": arm})
    freeze_artifact(Publication.from_plans(batch, published), batch.path(service.paths.home))
    return {
        "suite_key": suite.suite_key,
        "revision": suite.revision,
        "manifest_digest": suite.manifest_digest,
        "plans": refs,
    }


def prepare_sealed_pair(service, home: Path, *, hide_secondary_context=False):
    """Stage a single synthetic paper for the cross-language registration test."""
    from rag_eval.datasets.curation import curation_store
    from rag_eval.storage.atomic import atomic_write_json
    from tests.rag_eval_platform.test_suites import _import, _paper, _request

    store = curation_store(service)
    imported = _import(store, _paper("synthetic", "An experiment in water filtration."))
    (suite,) = store.freeze(_request(imported, "sealed-paper"))
    arms = {
        code: service.experiments.get(code).adapter_config | {"paired_rank_fixture": True}
        for code in ("A", "B")
    }
    if hide_secondary_context:
        arms["B"]["omit_context_fixture"] = True
    request = publish_fixture_plans(service, suite, service.experiments.get("A"), arms)
    atomic_write_json(home / "sealed-plans.json", request)


def inject_faults(home: Path):
    import httpx

    send = httpx.Client.send

    def intercepted(self, request, **kwargs):
        # Stop delivery at a durable handoff boundary without a production fault flag.
        path = request.url.path
        for purpose in ("receipt", "artifact"):
            fault = home / f"lose-{purpose}"
            if path.endswith("/" + purpose) and fault.exists():
                fault.unlink()
                (home / "lost").write_bytes(request.content)
                if purpose == "artifact":
                    # The last Worker has closed and the atomic rename has committed.
                    os._exit(74)
                raise httpx.ReadError("simulated callback loss", request=request)
        response = send(self, request, **kwargs)
        fault = home / "lose-attempt"
        if path.endswith("/attempts") and fault.exists() and response.is_success:
            # The DB has committed IN_FLIGHT, but no Worker has seen this case.
            remaining = int(fault.read_text()) - 1
            if remaining:
                fault.write_text(str(remaining))
                return response
            fault.rename(home / "lost")
            raise httpx.ReadError("simulated loss of attempt permit", request=request)
        return response

    httpx.Client.send = intercepted
    post = httpx.AsyncClient.post

    async def replay(self, url, **kwargs):
        response = await post(self, url, **kwargs)
        marker = home / "replay-disclosure"
        if url.endswith("/disclosures/authorize") and marker.exists():
            retry = await post(self, url, **kwargs)
            marker.write_text(str(retry.status_code))
        return response

    httpx.AsyncClient.post = replay


if __name__ == "__main__":
    import uvicorn

    from rag_eval.api import create_app

    home = Path(sys.argv[1])
    service = fixture(home, managed_secret=os.environ["RAG_EVAL_SERVICE_SECRET"])
    if (home / "prepare-versions").exists() and not (home / "version-suite.json").exists():
        from tests.rag_eval_platform.managed_lightrag_fixture import prepare_versions

        prepare_versions(service, home)
    if (home / "prepare-sealed").exists() and not (home / "sealed-plans.json").exists():
        prepare_sealed_pair(service, home)
    if (home / "prepare-st024").exists() and not (home / "st024.json").exists():
        from tests.rag_eval_platform.st024_fixture import prepare_study

        prepare_study(service, home)
    review = home / "review.json"
    if review.exists():
        import json

        from rag_eval.reviews import CaseReviewSource, CaseReviewVerdict

        amendment = json.loads(review.read_text())
        run = amendment["run_id"]
        case = service.run_history.artifact_reader(run).cases()[0]
        service.case_reviews.append(
            run_id=run,
            case_id=case.case_id,
            repetition=case.repetition,
            artifact_case_digest=case.case_digest,
            verdict=CaseReviewVerdict(amendment["verdict"]),
            source=CaseReviewSource.HUMAN,
            reviewer="restricted-actor",
            note="restricted-note",
        )
        review.unlink()
    app = create_app(
        service,
        managed=True,
        control_url=sys.argv[3],
        hmac_secret=os.environ["RAG_EVAL_SERVICE_SECRET"],
    )
    inject_faults(home)
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]), access_log=False)
