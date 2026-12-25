"""Strict comparison uses the observed worker even after immutable publication."""

import asyncio
import json
from importlib.resources import files
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from rag_eval_hybrid_rag_adapter import adapter as hybrid
from rag_eval_hybrid_rag_adapter import retrieval

from rag_eval.adapters.generation import BASELINE_INSTRUCTIONS
from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.native import IngestionReceiptV2, PreparedSystemV2
from rag_eval.contracts.observation import ContentObservation
from rag_eval.contracts.run import ComparisonTier
from rag_eval.contracts.wire import WorkerHealthV2
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.execution import RunExecutor, stable_effective_config
from rag_eval.managed.admission import Dispatch, resolve
from rag_eval.managed.qualification import strict_pair
from rag_eval.managed.research import managed_models
from rag_eval.runs.plans import digest_json
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_managed_planning as planning
from tests.rag_eval_platform.test_comparison import _strict_spec
from tests.rag_eval_platform.test_comparison_eligibility import (
    _completed_pair,
    _EmptyIndexClient,
    _query_spec,
)
from tests.rag_eval_platform.test_curation_cli import _papers
from tests.rag_eval_platform.test_managed_inference import study_analysis
from tests.rag_eval_platform.test_run_record_v2 import _NativeProvider
from tests.rag_eval_platform.test_suites import _import, _paper, _request

custodian = planning.custodian


def _public_pair(tmp_path, spec):
    paths = PlatformPaths(tmp_path / "home")
    service = PlatformService(paths, automatic_semantic_reviews=False)
    store = curation_store(service)
    (dev,) = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "one", split="dev")
    )
    _publish_development(dev, store.formal, service.formal_datasets)
    benchmark = service.formal_datasets.resolve_native_benchmark(
        dev.members[0].release_id
    )
    _completed_pair(service, benchmark, spec)
    return PlatformService(paths, automatic_semantic_reviews=False)


@pytest.mark.parametrize(
    "factor", ["system.system_config_digest", "system.nonexistent"]
)
def test_constant_or_missing_system_factor_cannot_win_after_restart(tmp_path, factor):
    spec = _strict_spec().model_copy(update={"treatment_factors": [factor]})
    service = _public_pair(tmp_path, spec)
    result = compare_persisted_runs_v2(
        service, spec.experiment_ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
    )
    assert not result.compatible and not result.may_declare_winner
    assert any(factor in reason for reason in result.reasons)


@pytest.mark.parametrize("drift", ["none", "candidate", "both", "missing"])
@pytest.mark.parametrize(
    ("field", "frozen", "changed", "explicit"),
    [
        ("context_policy", "native", "protected_text_kg", False),
        ("query_mode", "mix", "naive", True),
        ("max_entity_tokens", 1200, 2400, True),
        ("enable_rerank", False, True, True),
        ("chunk_size", 512, 1024, True),
        ("rrf_k", 60, 5, True),
        ("generation", {"seed": 17}, {"seed": 3}, True),
        ("temperature", 0.0, 0.9, True),
    ],
    ids=[
        "context",
        "mode",
        "budget",
        "rerank",
        "chunk",
        "fusion",
        "generation",
        "sampling",
    ],
)
def test_query_contrast_keeps_actual_adapter_controls_after_restart(
    tmp_path, monkeypatch, drift, field, frozen, changed, explicit
):
    spec = _query_spec()
    if explicit:
        spec.controlled_factors.append(f"adapter.{field}")
    admit = PlatformService.admit_new_public_experiment
    prepare = _EmptyIndexClient.prepare

    def register(self, experiment):
        experiment.adapter_config[field] = frozen
        return admit(self, experiment)

    def observed(self, original, resolved, *, timeout):
        base = prepare(self, original, resolved, timeout=timeout)
        effective = dict(base.effective_config)
        if drift == "both" or (
            drift == "candidate" and resolved.run_id.startswith(spec.experiment_ids[1])
        ):
            effective[field] = changed
        if drift == "missing":
            del effective[field]
        self.prepared = PreparedSystemV2.build(
            effective_config=effective,
            source_identity=base.source_identity,
            runtime_profile=base.runtime_profile,
            observation_profile=base.observation_profile,
            ingestion_receipt=IngestionReceiptV2.build(
                document_id=original.document_id,
                source_sha256=original.source_sha256,
                index_fingerprint=base.ingestion_receipt.index_fingerprint,
                details={field: effective[field]} if field in effective else {},
            ),
        )
        return self.prepared

    monkeypatch.setattr(PlatformService, "admit_new_public_experiment", register)
    monkeypatch.setattr(_EmptyIndexClient, "prepare", observed)
    service = _public_pair(tmp_path, spec)
    result = compare_persisted_runs_v2(
        service, spec.experiment_ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
    )
    assert result.compatible == result.may_declare_winner == (drift == "none"), (
        result.reasons
    )
    if drift != "none":
        assert any(field in reason for reason in result.reasons)


@pytest.mark.parametrize("check", ["conflict", "unverified", "invalid"])
def test_query_issue_survives_publication_without_erasing_measured_result(
    tmp_path, monkeypatch, check
):
    query = _EmptyIndexClient.query

    def observed(self, prepared, request):
        result = query(self, prepared, request)
        result.telemetry["query_execution"] = check
        return result

    monkeypatch.setattr(_EmptyIndexClient, "query", observed)
    spec = _query_spec()
    service = _public_pair(tmp_path, spec)
    strict = compare_persisted_runs_v2(
        service, spec.experiment_ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
    )
    assert not strict.compatible and not strict.may_declare_winner
    assert any("query execution" in reason for reason in strict.reasons)
    exploratory = compare_persisted_runs_v2(
        service, spec.experiment_ids, ComparisonTier.EXPLORATORY
    )
    assert exploratory.compatible and not exploratory.may_declare_winner
    for run_id in spec.experiment_ids:
        history = service.run_history
        summary = history.artifact_comparison_summary(run_id)
        assert summary["metrics"]["ranked_evidence_coverage@5"]["value"] == 0
        (case,) = history.artifact_reader(run_id).cases()
        assert case.adapter_result.trace.answer.content
        assert case.adapter_result.telemetry["query_execution"] == check


class _HybridClient:
    """Use the real Hybrid config, index, retrieval and prepare evidence offline."""

    def __init__(self, arm, changes, patch):
        self.arm = arm
        self.pin = arm.research.pin
        self.changes = changes
        self.config = changes
        if "bm25" in changes:
            # Both the live ranker and the prepared receipt use these values.
            for module in (retrieval, hybrid):
                patch.setattr(module, "K1", changes["bm25"]["k1"])
                patch.setattr(module, "B", changes["bm25"]["b"])
            self.config = {}
        if "tokenizer" in changes:
            patch.setattr(hybrid, "TOKENIZER", changes["tokenizer"])
            self.config = {}
        if changes.keys() & {"enable_rerank", "rerank_model"}:
            # Current routes already reject a real reranker. Simulate a Worker
            # reporting a different setting without invoking any third model.
            observe = hybrid.GatewayRoutes.observe
            patch.setattr(
                hybrid.GatewayRoutes,
                "observe",
                lambda routes, config: observe(routes, config) | changes,
            )
            self.config = {}
        patch.setenv("RAG_EVAL_MANAGED_WORKER", "1")
        patch.setenv(
            "RAG_EVAL_MANAGED_MODELS", json.dumps(managed_models(arm.experiment))
        )
        patch.setattr(hybrid, "ADAPTER_VERSION", self.pin.worker.adapter_version)
        patch.setattr(hybrid, "SYSTEM_VERSION", self.pin.worker.system_version)
        patch.setattr(
            hybrid,
            "embed",
            AsyncMock(side_effect=lambda _, texts: [[1.0] * 1536 for _ in texts]),
        )
        patch.setattr(
            hybrid,
            "generate_answer",
            AsyncMock(return_value=ContentObservation.observed("fixture answer")),
        )
        self.adapter = hybrid.HybridRAGAdapter()

    def health(self):
        health = asyncio.run(self.adapter.health())
        result = WorkerHealthV2(
            identity=self.pin.worker, ready=True, status="ok", details=health.details
        )
        self.pin.check_health(result, self.arm.experiment)
        return result

    def prepare(self, original, resolved, *, timeout):
        config = {**resolved.adapter_config, **self.config}
        observed = resolved.model_copy(
            update={
                "adapter_config": config,
                "adapter_config_digest": digest_json(config),
            }
        )
        prepared = asyncio.run(self.adapter.prepare(original, observed))
        effective = stable_effective_config(prepared.effective_config)
        if self.changes:
            # Publish through the ordinary executor as if this Worker predated
            # the admission fix. Never change an Artifact after it was written.
            with pytest.raises(ValueError, match=next(iter(self.changes))):
                self.pin.check_prepared(self.arm.experiment, prepared, effective)
        else:
            assert effective["generation"] == {
                "seed": 17,
                "temperature": 0.0,
                "max_tokens": 512,
                "user_prompt": BASELINE_INSTRUCTIONS["hybrid-rag"],
            }
            self.pin.check_prepared(self.arm.experiment, prepared, effective)
            for missing in ("bm25", "tokenizer"):
                incomplete = dict(effective)
                del incomplete[missing]
                with pytest.raises(ValueError, match=missing):
                    self.pin.check_prepared(self.arm.experiment, prepared, incomplete)
        return prepared

    def query(self, prepared, query):
        return asyncio.run(self.adapter.query(prepared, query))


def _version_arm(service, arm, analysis, run_id, client):
    dispatch = Dispatch(
        registration_id=UUID(int=1),
        grant_id=UUID(int=2),
        lease_epoch=1,
        experiment_id=arm.plan.experiment_id,
        expected=arm.metadata(),
        plan_ref=arm.reference.path,
        plan_digest=arm.reference.digest,
        recovery=(),
        execution_policy={
            "concurrency": 1,
            "formal_latency": True,
            "warmup_queries": 1,
            "analysis": analysis,
            "model_profile": "hybrid/1",
            "allowed_models": arm.metadata()["research"]["required_models"],
        },
    )
    arm.validate(dispatch)
    root = service.paths.home / "managed" / run_id
    root.mkdir(parents=True)
    (root / "dispatch.json").write_text(dispatch.model_dump_json())
    resolver = service.system_resolver
    command = resolver.resolve(
        resolver.experiment_key(arm.experiment),
        provider=arm.plan.system.execution_provider,
        runtime_model_selection=arm.experiment.runtime_model_selection,
    ).command
    executor = RunExecutor(arm.catalog, service.run_records, _NativeProvider(client))
    record = executor.execute(
        arm.experiment,
        command,
        run_id=run_id,
        resolved_plan=arm.plan,
        resolved_plan_reference=arm.reference,
    )
    assert record.state == "completed", record


@pytest.mark.parametrize(
    ("changes", "both"),
    [
        ({}, False),
        ({"bm25": {"k1": 1.5, "b": 0.75}}, False),
        ({"bm25": {"k1": 1.2, "b": 0.5}}, True),
        ({"tokenizer": "other/1"}, True),
        ({"chunk_size": 1024}, False),
        ({"rrf_k": 7}, True),
        ({"chunk_overlap": 16}, False),
        ({"enable_rerank": True}, False),
        ({"enable_rerank": 0}, True),
        ({"rerank_model": "unregistered"}, True),
        ({"rerank_binding": "jina"}, False),
        ({"generation": {"temperature": 0.9, "seed": 123}}, True),
    ],
    ids=[
        "same-controls",
        "bm25-candidate",
        "bm25-both",
        "tokenizer-both",
        "chunk-size",
        "rrf-both",
        "chunk-overlap",
        "rerank",
        "rerank-type",
        "rerank-model",
        "rerank-binding",
        "generation-both",
    ],
)
def test_only_version_can_change_across_managed_hybrid_builds(
    custodian, tmp_path, monkeypatch, changes, both
):
    cli, service = custodian
    _, sealed = cli(*_papers(tmp_path), "--managed", "--holdout-families", 1)["suites"]
    deployment = cli("managed-deploy", planning.config(tmp_path, "/variant/bin/python"))
    plans = cli(*planning.plans(sealed, deployment))["plans"]
    analysis = study_analysis(("qasper",))
    analysis["protocol"] = json.loads(
        files("rag_eval.managed").joinpath("protocols.json").read_bytes()
    )["hybrid-version/1"]
    analysis["paired_comparison"] = "baseline:candidate"
    runs = {}
    for i, row in enumerate(plans, 1):
        arm = resolve(service, row["experiment_id"])
        role = row["arm_code"]
        runs[role] = f"{i:032x}"
        observed = changes if both or role == "candidate" else {}
        with monkeypatch.context() as patch:
            client = _HybridClient(arm, observed, patch)
            _version_arm(service, arm, analysis, runs[role], client)
    reopened = PlatformService(service.paths, managed_secret=planning.SECRET)
    issues = set()
    assert strict_pair(
        reopened, runs["baseline"], runs["candidate"], analysis=analysis, issues=issues
    ) == (not changes)
    assert issues == {f"CONTROL_MISMATCH_{field.upper()}" for field in changes}
