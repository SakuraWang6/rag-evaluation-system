"""Run explicitly in the isolated LightRAG Worker environment.

Only the Ollama endpoint is simulated. DOCX parsing, indexing, the HTTP server,
the Worker, plan admission, scoring and publication run in their real processes.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from rag_eval.adapters.observation_tck import assert_unified_observation_tck
from rag_eval.artifact_contract import artifact_digest
from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.observation import ObservationStatus
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelArtifactIdentity,
    ModelLock,
)
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec
from rag_eval.datasets.quick_demo import build_quick_demo
from rag_eval.products import SystemConnection
from rag_eval.runs.checkpoints import RoundCheckpoints
from rag_eval.runs.index_snapshots import IndexRegistration
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval_lightrag_adapter.adapter import package_source_digest

MODELS = ("fixture-chat:v1", "fixture-embed:v1")
BUDGET = {"retrieval_candidate_k": 20, "final_context_k": 5, "max_context_tokens": 2048}
TIGHT_MIX_BUDGET = 1120


@pytest.fixture
def ollama(monkeypatch):
    calls = Counter()

    class Models(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, **result):
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            assert self.path == "/api/tags"
            self.respond(
                models=[
                    {"name": name, "digest": hashlib.sha256(name.encode()).hexdigest()}
                    for name in MODELS
                ]
            )

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/embed":
                assert data["model"] == MODELS[1]
                calls["embed"] += 1
                self.respond(embeddings=[[1.0] * 1024 for _ in data["input"]])
                return
            assert self.path == "/api/chat" and data["model"] == MODELS[0]
            prompt = "\n".join(message["content"] for message in data["messages"])
            if "high_level_keywords" in prompt:
                calls["keywords"] += 1
                content = json.dumps(
                    {
                        "high_level_keywords": ["flood alerts"],
                        "low_level_keywords": ["Reedbank Basin"],
                    }
                )
            elif "<|COMPLETE|>" in prompt:
                calls["extract"] += 1
                # Changing the description on every build makes an accidental
                # second extraction visible even with identical source bytes.
                content = (
                    "entity<|#|>Reedbank Basin<|#|>location<|#|>A river basin.\n"
                    "entity<|#|>Filter<|#|>method<|#|>Detects false flood alerts.\n"
                    "relation<|#|>Filter<|#|>Reedbank Basin<|#|>flood alerts<|#|>"
                    f"The filter was tested in this basin (build {calls['extract']}).\n"
                    "<|COMPLETE|>"
                )
            else:
                calls["answer"] += 1
                content = "Reedbank Basin"
            self.respond(message={"role": "assistant", "content": content}, done=True)

    with ThreadingHTTPServer(("127.0.0.1", 0), Models) as server:
        monkeypatch.setenv(
            "RAG_EVAL_LOGICAL_ENDPOINT_LIGHTRAG_FIXTURE",
            f"http://127.0.0.1:{server.server_port}",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield calls
        finally:
            server.shutdown()
            thread.join()


def _setup(root: Path):
    service = PlatformService(PlatformPaths(root), automatic_semantic_reviews=False)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.1.0")
    service.products.save_connection(
        SystemConnection(
            system_id=profile.system_id,
            display_name=profile.display_name,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            logical_endpoint_ref="lightrag.fixture",
            python_executable=sys.executable,
        )
    )
    suite = next(s for s in build_quick_demo(service) if s.domain == "qasper")
    benchmark = service.formal_datasets.resolve_native_benchmark(
        suite.members[0].release_id
    )
    return service, profile, benchmark


def _experiment(profile, benchmark, mode, policy, *, budget=BUDGET):
    config = dict(profile.defaults["adapter_config"])
    config.update(
        query_mode=mode,
        context_policy=policy,
        expected_target_source_digest=package_source_digest("lightrag"),
        model={
            "llm_binding": "ollama",
            "llm_model": MODELS[0],
            "embedding_binding": "ollama",
            "embedding_model": MODELS[1],
        },
        **budget,
    )
    return ExperimentSpec(
        experiment_id=f"{mode}-{policy}",
        dataset_release_id=benchmark.release_id,
        case_selection_id=benchmark.case_selection_id,
        system_id=profile.system_id,
        adapter_id=profile.adapter_id,
        adapter_config=config,
        query_config={**profile.defaults["query_config"], **budget},
        metric_config=profile.defaults["metric_config"],
        latency_protocol=LatencyProtocol(),
    )


def _run(service, experiment, reference, **options):
    plan = service.resolved_run_plans.get(reference)
    assert plan.system.worker_profile_kind == "product_profile"
    assert plan.system.worker_profile_id == "lightrag"
    assert plan.system.worker_profile_version == "1.1.0"
    command = service.system_resolver.resolve(experiment.system_id).command
    fixture_host = os.environ["RAG_EVAL_LOGICAL_ENDPOINT_LIGHTRAG_FIXTURE"]
    for key in (
        "OLLAMA_HOST",
        "LLM_BINDING_HOST",
        "QUERY_LLM_BINDING_HOST",
        "EMBEDDING_BINDING_HOST",
    ):
        assert command.environment[key] == fixture_host
    record = service.executor.execute(
        experiment,
        command,
        run_id=experiment.experiment_id,
        resolved_plan=plan,
        resolved_plan_reference=reference,
        **options,
    )
    reader = service.run_history.artifact_reader(record.run_id)
    assert reader.verify().valid
    assert record.artifact_digest == reader.manifest().artifact_digest
    cases = reader.cases()
    assert len(cases) == 5
    for case in cases:
        assert case.status == "completed", case.error
        result = assert_unified_observation_tck(
            case.adapter_result,
            adapter_id="lightrag",
            system_id="lightrag",
            case_id=case.case_id,
        )
        assert result.telemetry["native_query_executions"] == 1
        trace = result.trace
        for stage in (
            trace.ingestion_catalog,
            trace.raw_retrieval,
            trace.ranked_retrieval,
            trace.final_context,
        ):
            assert stage.observation_status == ObservationStatus.OBSERVED, stage
            assert stage.items
        assert trace.provenance_edges and trace.canonical_mapping_records
        assert case.question in trace.prompt_trace.content
        assert trace.answer.content == "Reedbank Basin"
        if experiment.adapter_config["query_mode"] != "naive":
            diagnostics = trace.final_context.diagnostics
            assert (
                diagnostics["context_policy"]
                == experiment.adapter_config["context_policy"]
            )
            assert diagnostics["query_mode"] == experiment.adapter_config["query_mode"]
            limit = experiment.query_config["max_context_tokens"]
            assert diagnostics["max_total_tokens"] == limit
            assert diagnostics["final_context"] in trace.prompt_trace.content
            expected = {"identity_subset"}
            if limit == TIGHT_MIX_BUDGET and diagnostics["context_policy"] == "native":
                assert diagnostics["kg_context"]["dropped_relations"]
                assert diagnostics["kg_context"]["dropped_entities"]
            else:
                expected.update(("kg_entity", "kg_relation"))
            assert {
                item.transformation_kind for item in trace.transformations
            } == expected
            # A native chunk may itself be retrieved via an entity or relation.
            # Identify generated statements by their output receipts.
            kinds = {
                record.output_native_chunk_id: record.transformation_kind
                for record in trace.transformations
            }
            for item in trace.final_context.items:
                if kinds[item.native_chunk_id] == "identity_subset":
                    assert item.provenance_edge_ids
                else:
                    assert not item.provenance_edge_ids
                    assert item.metadata["canonical_provenance"] == "unobserved"
    print(record.run_id, record.artifact_digest)
    return reader


def test_naive(tmp_path, ollama):
    calls = ollama
    service, profile, benchmark = _setup(tmp_path)
    experiment = _experiment(profile, benchmark, "naive", "native")
    _run(service, experiment, service.admit_new_public_experiment(experiment))
    assert calls["answer"] == 5
    assert calls["extract"] == calls["keywords"] == 0


@pytest.mark.parametrize(
    ("mode", "limit"),
    [
        (mode, BUDGET["max_context_tokens"])
        for mode in ("mix", "local", "global", "hybrid")
    ]
    + [("mix", TIGHT_MIX_BUDGET)],
)
def test_registered_policy_pair(tmp_path, ollama, mode, limit):
    calls = ollama
    service, profile, benchmark = _setup(tmp_path)
    assert mode in profile.query_modes
    models = ModelLock(
        models={
            role: ModelArtifactIdentity(
                display_name=name,
                requested_ref=name,
                resolver="ollama",
                resolved_digest="sha256:" + hashlib.sha256(name.encode()).hexdigest(),
                resolved_at=datetime.now(UTC),
                verified=True,
            )
            for role, name in zip(("llm", "embedding"), MODELS, strict=True)
        }
    )
    analysis = AnalysisContract(analysis_seed=0)
    budget = {**BUDGET, "max_context_tokens": limit}
    pair = [
        _experiment(profile, benchmark, mode, policy, budget=budget)
        for policy in ("native", "protected_text_kg")
    ]
    spec = ComparisonSpec(
        comparison_id=f"development-{mode}",
        experiment_ids=[arm.experiment_id for arm in pair],
        tier="strict_controlled",
        controlled_factors=[f"query.{key}" for key in budget],
        treatment_factors=["adapter.context_policy"],
        primary_metrics=["ranked_complete_evidence_recall@5"],
        model_lock_digest=artifact_digest(models),
        analysis_contract_digest=artifact_digest(analysis),
        latency_protocol_digest=artifact_digest(pair[0].latency_protocol),
    )
    registration = IndexRegistration(
        group_id=spec.comparison_id,
        experiment_ids=tuple(spec.experiment_ids),
        source_run_id=pair[0].experiment_id,
    )
    # Freeze both arms before either Worker starts. These are synthetic model
    # identities used to exercise the full lock checks on development data.
    arms = [
        ExperimentSpec.model_validate(
            {
                **arm.model_dump(),
                "formal": True,
                "model_artifacts": models.models,
                "model_lock_digest": spec.model_lock_digest,
                "analysis_contract": analysis,
                "analysis_contract_digest": spec.analysis_contract_digest,
                "latency_protocol_digest": spec.latency_protocol_digest,
                "comparison_spec": spec,
                "comparison_spec_digest": artifact_digest(spec),
            }
        )
        for arm in pair
    ]
    references = [service.admit_new_public_experiment(arm) for arm in arms]
    for arm in arms:
        service.experiments.create(arm)
    native = _run(service, arms[0], references[0], index_registration=registration)
    builds = calls["extract"]
    assert builds > 0 and calls["answer"] == 5
    protected = _run(service, arms[1], references[1], index_registration=registration)
    assert calls["extract"] == builds and calls["answer"] == 10
    assert calls["keywords"] == 12  # Five questions plus one warmup per arm.
    (source,) = native.manifest().ingestion_receipts
    (mounted,) = protected.manifest().ingestion_receipts
    assert source.details["preparation_mode"] == "fresh_build"
    assert mounted.details["preparation_mode"] == "snapshot_mount"
    assert mounted.details["source_receipt_digest"] == source.receipt_digest
    assert mounted.index_artifact_digest == source.index_artifact_digest
    for a, b in zip(native.cases(), protected.cases(), strict=True):
        assert a.case_id == b.case_id
        assert (
            a.adapter_result.trace.ranked_retrieval
            == b.adapter_result.trace.ranked_retrieval
        )
    decision = compare_persisted_runs_v2(
        service,
        spec.experiment_ids,
        ComparisonTier.STRICT_CONTROLLED,
        spec=spec,
    )
    assert decision.compatible, decision.reasons


def test_recovery_after_one_verified_case(tmp_path, ollama, monkeypatch):
    calls = ollama
    service, profile, benchmark = _setup(tmp_path)
    arm = _experiment(profile, benchmark, "mix", "protected_text_kg")
    reference = service.admit_new_public_experiment(arm)
    registration = IndexRegistration(
        group_id="development-recovery",
        experiment_ids=(arm.experiment_id,),
        source_run_id=arm.experiment_id,
    )
    persist = RoundCheckpoints.finish

    def interrupt_after_write(checkpoints, case):
        persist(checkpoints, case)
        raise SystemExit("simulated interruption")

    with monkeypatch.context() as patch:
        patch.setattr(RoundCheckpoints, "finish", interrupt_after_write)
        with pytest.raises(SystemExit, match="simulated interruption"):
            _run(service, arm, reference, index_registration=registration)
    builds = calls["extract"]
    assert builds > 0 and calls["answer"] == 1
    restarted = PlatformService(service.paths, automatic_semantic_reviews=False)
    reader = _run(
        restarted, arm, reference, index_registration=registration, resume=True
    )
    (receipt,) = reader.manifest().ingestion_receipts
    assert receipt.details["preparation_mode"] == "snapshot_mount"
    assert receipt.details["source_run_id"] == arm.experiment_id
    assert calls["extract"] == builds and calls["answer"] == 5
