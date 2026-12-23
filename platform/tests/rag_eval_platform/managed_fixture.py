"""Test-only managed engine, native release and fault points for ManagedJobsTest."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from rag_eval.adapters.fake import create_worker_definition
from rag_eval.worker.app import WorkerDefinition
from tests.rag_eval_platform.index_worker_fixture import NondeterministicGraph


class ManagedGraph(NondeterministicGraph):
    """Fail in an actual isolated Worker, or make one real Java gateway call."""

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
        return await super().query(prepared_system, request)


def worker() -> WorkerDefinition:
    return WorkerDefinition(ManagedGraph(), create_worker_definition().identity)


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
            target_id=target.target_id,
            question=question,
        )
        authoring.workflow.resolve_answer_evidence(
            authoring.get(dataset.authoring_dataset_id),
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


def fixture(home: Path):
    from rag_eval.authoring.service import AuthoringService
    from rag_eval.contracts.benchmark import benchmark_case_selection_id
    from rag_eval.contracts.research import LatencyProtocol
    from rag_eval.contracts.run import ExperimentSpec
    from rag_eval.datasets.formal import FormalDatasetReleaseService
    from rag_eval.service import PlatformService
    from rag_eval.storage.layout import PlatformPaths
    from rag_eval.systems import SystemRegistration

    service = PlatformService(PlatformPaths(home), product_enabled=True)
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
        service.admit_new_public_experiment(experiment)
        service.experiments.create(experiment)
    return service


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


if __name__ == "__main__":
    import uvicorn

    from rag_eval.api import create_app

    home = Path(sys.argv[1])
    app = create_app(
        fixture(home),
        managed=True,
        control_url=sys.argv[3],
        hmac_secret=os.environ["RAG_EVAL_SERVICE_SECRET"],
    )
    inject_faults(home)
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]), access_log=False)
