"""Only synthetic releases, locally built locks, and measured Worker doubles."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from rag_eval.adapters.generation import post_model
from rag_eval.artifact_contract import artifact_digest
from rag_eval.contracts.native import IngestionReceiptV2
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelArtifactIdentity,
    ModelLock,
)
from rag_eval.contracts.run import (
    ExperimentSpec,
    RuntimeModelBinding,
    RuntimeModelSelection,
)
from rag_eval.contracts.wire import WorkerHealthV2, WorkerIdentityV2
from rag_eval.execution import adapter_field_digests
from rag_eval.managed import qualification
from rag_eval.managed.admission import Admission, Dispatch
from rag_eval.managed.engine import _managed_command
from rag_eval.managed.gateway import GatewayFailure, gateway_scope
from rag_eval.managed.model_routes import GatewayRoutes
from rag_eval.managed.protocols import protocol_for
from rag_eval.managed.research import (
    GATEWAY_FACTORIES,
    LIGHTRAG_FACTORY,
    Research,
    WorkerPin,
    managed_models,
    measured_fields,
)
from rag_eval.runs.plans import digest_json
from rag_eval.runs.records import RunRecordStateV2
from rag_eval.runtime_admission import admit_new_public_experiment
from rag_eval.worker.process import WorkerCommand
from tests.rag_eval_platform.managed_fixture import fixture, pin_synthetic
from tests.rag_eval_platform.test_managed_inference import parameters, study_analysis
from tests.rag_eval_platform.test_resolved_run_plan_v2 import _native_experiment

A = "a" * 32
B = "b" * 32
DIGEST = "sha256:" + "f" * 64
ANALYSIS = study_analysis(data_kind="PUBLIC_HOLDOUT")


def _route(name):
    return RuntimeModelBinding(
        provider_id="fixture",
        provider_kind="openai_compatible",
        logical_endpoint_ref="llm-provider.fixture",
        model=name,
        provider_config_digest=DIGEST,
    )


@pytest.fixture
def make_arm(tmp_path):
    service, base, benchmark = _native_experiment(tmp_path)
    template = service.resolve_new_public_experiment(base).system
    assert service.products is not None

    def build(
        code, *, worker_overrides=None, spec_overrides=None, system_overrides=None
    ):
        adapter = {"C": "hybrid-rag", "D": "closed-book"}.get(code, "lightrag")
        protocol = LatencyProtocol()
        analysis = AnalysisContract(analysis_seed=13)
        names = ["llm"] if code == "D" else ["llm", "embedding"]
        models = {
            name: ModelArtifactIdentity(
                display_name=name,
                requested_ref=name,
                revision="v5",
                resolver="fixture",
                resolved_at=datetime(2026, 1, 1, tzinfo=UTC),
                verified=True,
            )
            for name in names
        }
        locks = {
            "model_lock_digest": artifact_digest(ModelLock(models=models)),
            "analysis_contract_digest": artifact_digest(analysis),
            "latency_protocol_digest": artifact_digest(protocol),
        }
        spec = ComparisonSpec(
            comparison_id="policy",
            tier="strict_controlled",
            experiment_ids=["A", "B"],
            primary_metrics=["answer_pass_rate"],
            controlled_factors=["query.final_context_k"],
            treatment_factors=["adapter.context_policy"],
            **(locks | (spec_overrides or {})),
        )
        experiment = ExperimentSpec.model_validate(
            {
                **base.model_dump(),
                **locks,
                "experiment_id": code,
                "adapter_id": adapter,
                "system_id": adapter,
                "repetitions": 1,
                "formal": True,
                "model_artifacts": models,
                "runtime_model_selection": RuntimeModelSelection(
                    generation=_route("llm"), embedding=_route("embedding")
                ),
                "analysis_contract": analysis,
                "latency_protocol": protocol,
                "comparison_spec": spec,
                "comparison_spec_digest": artifact_digest(spec),
                "adapter_config": {
                    "query_mode": "mix",
                    "generation": {"seed": base.seed, "temperature": 0.0},
                    "embedding_dimension": 1536,
                    "context_policy": "native" if code == "A" else "protected_text_kg",
                    "expected_target_source_digest": DIGEST,
                    "model": {
                        "llm_binding": "openai",
                        "llm_model": "llm",
                        "query_llm_binding": "openai",
                        "query_llm_model": "llm",
                        "embedding_binding": "openai",
                        "embedding_model": "embedding",
                    },
                }
                if adapter == "lightrag"
                else {
                    "query_mode": "hybrid" if code == "C" else "closed_book",
                    **({"embedding_dimension": 1536} if code == "C" else {}),
                    "model": {
                        "llm_binding": "openai",
                        "llm_model": "llm",
                        "query_llm_binding": "openai",
                        "query_llm_model": "llm",
                        **(
                            {
                                "embedding_binding": "openai",
                                "embedding_model": "embedding",
                            }
                            if code == "C"
                            else {}
                        ),
                    },
                },
                "query_config": {**base.query_config, "generate_answer": True},
            }
        )
        profile = service.products.profiles.latest(adapter)
        assert profile.adapter_factory == GATEWAY_FACTORIES[adapter]
        system = template.model_copy(
            update={
                "adapter_id": profile.adapter_id,
                "system_id": profile.system_id,
                "adapter_factory": profile.adapter_factory,
                "worker_profile_id": profile.profile_id,
                "worker_profile_version": profile.profile_version,
                "worker_profile_digest": digest_json(profile.model_dump(mode="json")),
            }
        )
        plan = admit_new_public_experiment(
            experiment, benchmark, system_identity=system, profile=profile
        )
        # Inject storage drift after valid admission to exercise dispatch independently.
        if system_overrides:
            system = system.model_copy(update=system_overrides)
            plan = plan.model_copy(update={"system": system})
        ref = service.resolved_run_plans.create(plan)
        digest = digest_json(system.model_dump(mode="json"))
        pin = WorkerPin(
            worker=WorkerIdentityV2(
                **{
                    "adapter_id": adapter,
                    "system_id": adapter,
                    "adapter_version": "2.0",
                    "system_version": "4.1",
                    **(worker_overrides or {}),
                }
            ),
            system_digest=digest,
            model_transport="gateway",
            required_models=tuple(f"fixture/{name}@v5" for name in names),
        )
        (tmp_path / f"{digest[7:]}.json").write_text(pin.model_dump_json())
        research = Research.resolve(tmp_path, experiment, plan)
        return Admission(
            experiment, plan, ref, service.formal_datasets, "sealed_test", research
        )

    return build


def _dispatch(arm, *, analysis=ANALYSIS, role=None):
    snapshot = None
    if arm.experiment.adapter_id == "lightrag":
        snapshot = {
            "group_id": "member",
            "experiment_ids": arm.experiment.comparison_spec.experiment_ids,
            "source_job_id": A,
        }
    return Dispatch(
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
            "index_snapshot": snapshot,
            "analysis": analysis,
            "model_profile": analysis["protocol"]["roles"][
                role or arm.experiment.experiment_id
            ]["metering"],
            "allowed_models": arm.metadata()["research"]["required_models"],
        },
    )


def test_rehearsal_needs_both_controlled_source_and_test_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    service = fixture(tmp_path)
    ref = service.resolved_run_plans.list()[0]
    exp = service.experiments.get(ref.experiment_id)
    root = service.paths.product / "managed-pins"
    assert Research.resolve(root, exp, ref).synthetic
    source = root / f"{ref.benchmark_release.release_digest}.synthetic"
    source.write_text("0" * 64)
    exp.adapter_config["synthetic"] = True
    assert not Research.resolve(root, exp, ref).synthetic
    pin_synthetic(service, ref)
    other = ref.system.model_copy(update={"adapter_factory": "untrusted:worker"})
    assert not Research.resolve(
        root, exp, ref.model_copy(update={"system": other})
    ).synthetic


@pytest.mark.parametrize(
    "overrides",
    [
        {"system_overrides": {"worker_profile_version": "unversioned"}},
        {"worker_overrides": {"system_version": "unknown"}},
        {"system_overrides": {"adapter_factory": "untrusted:gateway"}},
        {"spec_overrides": {"analysis_contract_digest": DIGEST}},
        {"spec_overrides": {"model_lock_digest": DIGEST}},
        {"spec_overrides": {"latency_protocol_digest": DIGEST}},
    ],
)
def test_stale_or_unmetered_identity_rejected_before_dispatch(make_arm, overrides):
    arm = make_arm("A", **overrides)
    assert not arm.metadata()["research"]["identity_pinned"]
    with pytest.raises(ValueError, match="unverified"):
        arm.validate(_dispatch(arm))


def test_routes_index_and_analysis_are_preregistered(make_arm, tmp_path):
    arm = make_arm("A")
    job = _dispatch(arm)
    arm.validate(job)
    assert job.expected["research"]["generation_model"] == "fixture/llm@v5"
    # A controlled development run still needs its exact model scope but
    # does not need a sealed grant, shared index or domain analysis.
    dev = replace(arm, split="dev")
    request = _dispatch(dev)
    policy = request.execution_policy.model_copy(update={"index_snapshot": None})
    policy.model_extra.pop("analysis")
    dev.validate(
        request.model_copy(update={"execution_policy": policy, "grant_id": None})
    )
    missing_profile = policy.model_copy(deep=True)
    missing_profile.model_extra.pop("model_profile")
    with pytest.raises(ValueError, match="model profile"):
        dev.validate(request.model_copy(update={"execution_policy": missing_profile}))
    policy.model_extra["allowed_models"] = []
    with pytest.raises(ValueError, match="routes"):
        dev.validate(request.model_copy(update={"execution_policy": policy}))
    for key, value in (
        ("analysis", {}),
        ("analysis", {k: v for k, v in ANALYSIS.items() if k != "protocol"}),
        ("analysis", {k: v for k, v in ANALYSIS.items() if k != "inference"}),
        ("analysis", {**ANALYSIS, "inference": parameters()}),
        ("analysis", {**ANALYSIS, "gold_revealed_at": "2026-01-01"}),
        ("analysis", {**ANALYSIS, "uncertainty": "case_bootstrap"}),
        ("analysis", {**ANALYSIS, "scoring_rubric": "custom"}),
        ("analysis", {**ANALYSIS, "correction": "none"}),
        ("analysis", {**ANALYSIS, "exclusions": ["hard"]}),
        (
            "analysis",
            {**ANALYSIS, "thresholds": {"minimum_gain": 0, "evidence_coverage": True}},
        ),
        ("allowed_models", ["fixture/llm@v5"]),
        ("model_profile", "answer-only/1"),
        ("index_snapshot", None),
    ):
        policy = job.execution_policy.model_copy(update={key: value})
        with pytest.raises(ValueError):
            arm.validate(job.model_copy(update={"execution_policy": policy}))
    missing = job.model_copy(deep=True)
    missing.execution_policy.model_extra.pop("model_profile")
    with pytest.raises(ValueError, match="model profile"):
        arm.validate(missing)
    exp = arm.experiment
    exp.runtime_model_selection.generation.model = "unlocked"
    assert Research.resolve(tmp_path, exp, arm.plan).pin is None
    exp.runtime_model_selection = None
    assert Research.resolve(tmp_path, exp, arm.plan).pin is None


def test_sealed_rehearsals_require_the_registered_method_and_real_worker_profile(
    make_arm,
):
    arm = make_arm("A")
    policy = _dispatch(arm).execution_policy
    fake = Research(synthetic=True)
    with pytest.raises(ValueError, match="fake Worker"):
        fake.validate_policy(arm.experiment, policy, sealed=True)
    mock_pin = arm.research.pin.model_copy(
        update={"required_models": ("mock/llm@v5", "mock/embedding@v5")}
    )
    worker = Research(pin=mock_pin)
    policy.model_extra["allowed_models"] = list(mock_pin.required_models)
    with pytest.raises(ValueError, match="mock routes"):
        worker.validate_policy(arm.experiment, policy, sealed=True)
    policy.model_extra["analysis"] = study_analysis()
    worker.validate_policy(arm.experiment, policy, sealed=True)
    policy.model_extra.pop("model_profile")
    with pytest.raises(ValueError, match="model profile"):
        worker.validate_policy(arm.experiment, policy, sealed=True)
    fake.validate_policy(arm.experiment, policy, sealed=True)
    policy.model_extra["analysis"]["inference"] = parameters(data_kind="SYNTHETIC")
    with pytest.raises(ValueError, match="document-bootstrap/2"):
        fake.validate_policy(arm.experiment, policy, sealed=True)
    policy.model_extra.pop("analysis")
    with pytest.raises(ValueError):
        fake.validate_policy(arm.experiment, policy, sealed=True)


def test_worker_must_observe_version_model_and_treatment_before_queries(make_arm):
    arm = make_arm("A")
    pin = arm.research.pin
    fields = measured_fields(arm.experiment)
    health = WorkerHealthV2(
        identity=pin.worker,
        status="ok",
        ready=True,
        details={
            "model_transport": "gateway",
            "managed_models_digest": fields["managed_models_digest"],
            "target_source_digest": DIGEST,
            "evaluation_capabilities": {
                "query_modes": ["mix"],
                "stage_trace_modes": ["mix"],
                "context_policies": ["native"],
                "trace_schema_version": "1.2",
            },
        },
    )
    pin.check_health(health, arm.experiment)
    for details in (
        {},
        {"model_transport": "gateway"},
        {**health.details, "managed_models_digest": DIGEST},
    ):
        with pytest.raises(ValueError):
            pin.check_health(
                health.model_copy(update={"details": details}), arm.experiment
            )
    with pytest.raises(ValueError):
        changed = pin.worker.model_copy(update={"system_version": "5.1"})
        pin.check_health(
            health.model_copy(update={"identity": changed}), arm.experiment
        )
    prepared = SimpleNamespace(
        runtime_profile=pin.worker, observation_profile=pin.worker
    )
    pin.check_prepared(arm.experiment, prepared, fields)
    for key in fields:
        with pytest.raises(ValueError):
            pin.check_prepared(arm.experiment, prepared, {**fields, key: None})
    for key, value in (
        ("runtime", {**fields["runtime"], "query_llm_model": "wrong"}),
        ("ingestion_policy", {**fields["ingestion_policy"], "kg_extraction_model": {}}),
    ):
        with pytest.raises(ValueError):
            pin.check_prepared(arm.experiment, prepared, {**fields, key: value})


def test_native_config_cannot_override_approved_routes(make_arm, tmp_path):
    arm = make_arm("A")
    model = arm.experiment.adapter_config["model"]
    for change in (
        {"connection_mode": "direct_service"},
        {"service_url": "https://example.invalid"},
        {"enable_rerank": True},
        {"rerank_model": "external"},
        {"model": {**model, "query_llm_host": "https://example.invalid"}},
        {"model": {**model, "llm_binding": "ollama"}},
        {"model": {**model, "embedding_model": "replacement"}},
        {"model": {**model, "query_llm_model": "replacement"}},
        {"model": {}},
    ):
        experiment = arm.experiment.model_copy(
            update={
                "adapter_config": {**arm.experiment.adapter_config, **change},
            }
        )
        assert Research.resolve(tmp_path, experiment, arm.plan).pin is None


def test_native_launch_uses_only_operator_pins_and_command_bindings(
    make_arm, tmp_path, monkeypatch
):
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    arm = make_arm("A")
    bindings = {
        key.upper(): value
        for key, value in arm.experiment.adapter_config["model"].items()
    }
    command = WorkerCommand(
        adapter_id="lightrag",
        adapter_factory=LIGHTRAG_FACTORY,
        environment={
            **bindings,
            "RAG_EVAL_CONNECTION_MODE": "managed_worker",
            "RAG_EVAL_MANAGED_MODELS": "forged",
            "LLM_BINDING_HOST": "https://example.invalid",
            "LLM_BINDING_API_KEY": "secret",
            "OLLAMA_HOST": "https://example.invalid",
            "PYTHONPATH": "untrusted",
            "HTTPS_PROXY": "https://example.invalid",
        },
    )
    env = _managed_command(command, arm).environment
    assert env.keys() == bindings.keys() | {
        "RAG_EVAL_MANAGED_MODELS",
        "RAG_EVAL_MANAGED_WORKER",
        "RAG_EVAL_CONNECTION_MODE",
        "TIKTOKEN_CACHE_DIR",
    }
    models = json.loads(env["RAG_EVAL_MANAGED_MODELS"])
    for role in ("llm", "embedding"):
        assert models[role] == {
            **({"dimensions": 1536} if role == "embedding" else {}),
            "provider": "fixture",
            "model": role,
            "revision": "v5",
            "artifact": arm.experiment.model_artifacts[role].model_dump(mode="json"),
        }
    assert (
        digest_json(models) == measured_fields(arm.experiment)["managed_models_digest"]
    )
    for overrides in (
        {"RAG_EVAL_CONNECTION_MODE": "direct_service"},
        {"RAG_EVAL_SERVICE_URL": "https://example.invalid"},
        {"QUERY_LLM_MODEL": "override"},
    ):
        with pytest.raises(ValueError):
            _managed_command(
                replace(command, environment=command.environment | overrides), arm
            )
    with pytest.raises(ValueError):
        _managed_command(command, replace(arm, research=Research()))


def _receipt(arm, dispatch, run_id, source, **observations):
    doc = arm.plan.original_document
    build = {
        "registration_digest": arm.registration(dispatch, run_id).digest,
        "worker_identity_digest": arm.metadata()["research"]["worker_identity_digest"],
        "requested_build_digest": DIGEST,
        "index_build_config_digest": DIGEST,
        "snapshot_key": {
            "source_sha256": doc.source_sha256,
            "index_build_config_digest": DIGEST,
        },
        "index_artifact_digest": DIGEST,
        "source_run_id": A,
        "source_round": 1,
        "build_seed": arm.plan.seed,
        "preparation_mode": "fresh_build",
    }
    if source:
        build.update(
            ingestion_performed=False,
            preparation_mode="snapshot_mount",
            source_receipt_digest=source.receipt_digest,
        )
    return IngestionReceiptV2.build(
        document_id=doc.document_id,
        source_sha256=doc.source_sha256,
        index_fingerprint="graph",
        index_artifact_digest=DIGEST,
        details={**build, **observations},
        ingested_documents=0 if source else 1,
    )


def _history(tmp_path, monkeypatch, arms):
    by_name = {arm.plan.experiment_id: arm for arm in arms.values()}
    monkeypatch.setattr(qualification, "resolve", lambda _, name: by_name[name])
    records, manifests, summaries = {}, {}, {}
    source = None
    for run_id, arm in arms.items():
        dispatch = _dispatch(arm)
        root = tmp_path / "managed" / run_id
        root.mkdir(parents=True)
        (root / "dispatch.json").write_text(dispatch.model_dump_json())
        records[run_id] = SimpleNamespace(
            run_id=run_id,
            experiment_id=arm.plan.experiment_id,
            state=RunRecordStateV2.COMPLETED,
            resolved_plan_path=arm.reference.path,
            resolved_plan_digest=arm.reference.digest,
        )
        worker = arm.research.pin.worker
        fields = adapter_field_digests(
            arm.experiment.adapter_config, measured_fields(arm.experiment)
        )
        receipts = []
        if arm.experiment.adapter_id == "lightrag":
            source = _receipt(arm, dispatch, run_id, source)
            receipts.append(source)
        else:
            doc = arm.plan.original_document
            closed = arm.experiment.adapter_id == "closed-book"
            receipts.append(
                IngestionReceiptV2.build(
                    document_id=doc.document_id,
                    source_sha256=doc.source_sha256,
                    index_fingerprint="closed" if closed else "hybrid",
                    ingested_documents=0 if closed else 1,
                    index_artifact_digest=None if closed else DIGEST,
                    details={
                        "ingestion_performed": not closed,
                        "closed_book_no_retrieval": closed,
                    },
                )
            )
        manifests[run_id] = SimpleNamespace(
            runtime_profiles=[worker],
            observation_profiles=[worker],
            ingestion_receipts=receipts,
            adapter_field_digests=fields,
        )
        summaries[run_id] = {
            "artifact_contract_version": "2.0",
            "availability": "available",
            "adapter_field_digests": fields,
            "query_execution_issues": [],
            "system_versions": [worker.system_version],
            "ingestion_receipts": [r.model_dump(mode="json") for r in receipts],
        }
    history = SimpleNamespace(
        get=records.__getitem__,
        plan=lambda key: arms[key].plan,
        artifact_reader=lambda key: SimpleNamespace(manifest=lambda: manifests[key]),
        artifact_comparison_summary=summaries.__getitem__,
    )
    return SimpleNamespace(
        paths=SimpleNamespace(home=tmp_path), run_history=history
    ), manifests


def test_strict_pair_uses_measured_comparison_and_checked_analysis(
    tmp_path, monkeypatch, make_arm
):
    service, manifests = _history(
        tmp_path, monkeypatch, {A: make_arm("A"), B: make_arm("B")}
    )
    assert qualification.strict_pair(service, A, B, analysis=ANALYSIS)
    assert not qualification.strict_pair(service, B, A, analysis=ANALYSIS)
    assert not qualification.strict_pair(
        service, A, B, analysis={**ANALYSIS, "exclusions": ["outlier"]}
    )
    fields = manifests[B].adapter_field_digests
    fields["undeclared"] = DIGEST
    assert not qualification.strict_pair(service, A, B, analysis=ANALYSIS)
    del fields["undeclared"]
    fields["context_policy"] = manifests[A].adapter_field_digests["context_policy"]
    assert not qualification.strict_pair(service, A, B, analysis=ANALYSIS)


@pytest.mark.parametrize("issues", [None, ["conflict"], ["unverified"]])
def test_managed_strict_pair_requires_each_query_check_after_restart(
    tmp_path, monkeypatch, make_arm, issues
):
    service, _ = _history(
        tmp_path, monkeypatch, {A: make_arm("A"), B: make_arm("B")}
    )
    summary = service.run_history.artifact_comparison_summary(B)
    if issues is None:
        del summary["query_execution_issues"]
    else:
        summary["query_execution_issues"] = issues
    assert not qualification.strict_pair(service, A, B, analysis=ANALYSIS)


@pytest.mark.parametrize("code", ["C", "D"])
def test_reference_arms_require_measured_versions(
    tmp_path, monkeypatch, make_arm, code
):
    service, manifests = _history(tmp_path, monkeypatch, {A: make_arm(code)})
    assert qualification.strict_reference(service, A, arm_code=code, analysis=ANALYSIS)
    manifests[A].observation_profiles = []
    assert not qualification.strict_reference(
        service, A, arm_code=code, analysis=ANALYSIS
    )


@pytest.mark.parametrize("code", ["C", "D"])
@pytest.mark.asyncio
async def test_reference_routes_are_pinned_and_fail_closed(
    code, make_arm, monkeypatch, tmp_path
):
    arm = make_arm(code)
    experiment = arm.experiment
    pin = arm.research.pin
    assert pin
    monkeypatch.setenv("RAG_EVAL_MANAGED_WORKER", "1")
    monkeypatch.delenv("RAG_EVAL_MANAGED_MODELS", raising=False)
    with pytest.raises(ValueError):
        GatewayRoutes.load(retrieval=code == "C")
    bindings = managed_models(experiment)
    monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(bindings))
    routes = GatewayRoutes.load(retrieval=code == "C")
    health = WorkerHealthV2(
        identity=pin.worker, status="ready", ready=True, details=routes.details
    )
    pin.check_health(health, experiment)
    for key in ("model_transport", "managed_models_digest"):
        with pytest.raises(ValueError):
            pin.check_health(
                health.model_copy(update={"details": {**routes.details, key: "wrong"}}),
                experiment,
            )
    called = []

    async def provider(_client, url, *, headers, json):
        called.append((url, headers["X-Provider"]))
        return httpx.Response(
            200, json={"model": json["model"], "model_revision": "drifted"}
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    with gateway_scope(
        {"x-gateway-url": "http://localhost", "x-gateway-token": "permit"}
    ):
        with pytest.raises(GatewayFailure, match="gateway_rejected"):
            await post_model(
                "https://direct.invalid", "/chat/completions", {"model": "wrong"}, None
            )
        if code == "D":
            with pytest.raises(GatewayFailure, match="gateway_rejected"):
                await post_model(
                    "https://direct.invalid",
                    "/embeddings",
                    {"model": "embedding"},
                    None,
                )
        assert not called
        with pytest.raises(GatewayFailure, match="gateway_indeterminate"):
            await post_model(
                "https://direct.invalid", "/chat/completions", {"model": "llm"}, None
            )
    assert called == [("http://localhost/v1/chat/completions", "fixture")]
    for override in (
        {"query_llm_binding": "deterministic"},
        {"llm_host": "https://direct.invalid"},
    ):
        invalid = experiment.model_copy(deep=True)
        invalid.adapter_config["model"].update(override)
        assert Research.resolve(tmp_path, invalid, arm.plan).pin is None
    wrong = arm.plan.model_copy(deep=True)
    wrong = wrong.model_copy(
        update={
            "system": wrong.system.model_copy(
                update={"adapter_factory": "fixture:mock"}
            )
        }
    )
    assert Research.resolve(tmp_path, experiment, wrong).pin is None


def test_frozen_protocol_cannot_be_relaxed_or_reassigned(make_arm):
    arm = make_arm("B")
    dispatch = _dispatch(arm)
    arm.validate(dispatch)
    protocol = protocol_for(ANALYSIS)
    protocol.check_role("B", dispatch.expected)
    for research in (None, {}, "fake", {"synthetic": 1}):
        with pytest.raises(ValueError, match="Worker kind"):
            protocol.check_role("B", dispatch.expected | {"research": research})
    for override in (
        {"protocol": {"version": "native-context/1", "share_index": False}},
        {"protocol": {"version": "native-context/9"}},
        {"paired_comparison": "candidate:baseline"},
    ):
        policy = dispatch.execution_policy.model_copy(
            update={"analysis": {**ANALYSIS, **override}}
        )
        with pytest.raises(ValueError):
            arm.validate(dispatch.model_copy(update={"execution_policy": policy}))
    for key in ("C", "D"):
        reference = make_arm(key)
        job = _dispatch(reference)
        policy = job.execution_policy.model_copy(
            update={"index_snapshot": dispatch.execution_policy.index_snapshot}
        )
        with pytest.raises(ValueError, match="unexpected index sharing"):
            reference.validate(job.model_copy(update={"execution_policy": policy}))


@pytest.mark.parametrize("code", ["A", "B", "C", "D"])
def test_managed_dimensions_cannot_be_implicit_or_attached_to_chat(
    make_arm, monkeypatch, code
):
    experiment = make_arm(code).experiment.model_copy(deep=True)
    bindings = managed_models(experiment)
    if code == "D":
        experiment.adapter_config["embedding_dimension"] = 1536
    else:
        del experiment.adapter_config["embedding_dimension"]
    with pytest.raises(ValueError, match="embedding"):
        managed_models(experiment)
    for role in bindings:
        invalid = dict(bindings)
        invalid[role] = dict(invalid[role])
        if role == "llm":
            invalid[role]["dimensions"] = 1536
        else:
            del invalid[role]["dimensions"]
        monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(invalid))
        with pytest.raises(ValueError, match="bindings"):
            GatewayRoutes.load(retrieval=code != "D")


@pytest.mark.asyncio
async def test_hybrid_gateway_rejects_embedding_resize_and_observed_drift(
    make_arm, monkeypatch
):
    experiment = make_arm("C").experiment.model_copy(deep=True)
    experiment.adapter_config["embedding_dimension"] = 1024
    bindings = managed_models(experiment)
    monkeypatch.setenv("RAG_EVAL_MANAGED_WORKER", "1")
    monkeypatch.setenv("RAG_EVAL_MANAGED_MODELS", json.dumps(bindings))
    calls = []

    async def provider(_client, url, *, headers, json):
        calls.append(url)
        return httpx.Response(
            200,
            json={
                "model": json["model"],
                "data": [
                    {
                        "index": 0,
                        "embedding": [0.1] * (1536 if len(calls) == 1 else 1024),
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    payload = {"model": bindings["embedding"]["model"], "input": ["synthetic"]}
    with gateway_scope(
        {"x-gateway-url": "http://localhost", "x-gateway-token": "permit"}
    ):
        with pytest.raises(GatewayFailure, match="gateway_rejected"):
            await post_model("", "/embeddings", dict(payload, dimensions=1536), None)
        with pytest.raises(GatewayFailure, match="gateway_rejected"):
            await post_model(
                "", "/chat/completions", {"model": "llm", "dimensions": 1024}, None
            )
        assert not calls
        with pytest.raises(GatewayFailure, match="gateway_indeterminate"):
            await post_model("", "/embeddings", payload, None)
        assert len(calls) == 1
        reply = await post_model("", "/embeddings", payload, None)
        assert len(reply["data"][0]["embedding"]) == 1024
    assert calls == ["http://localhost/v1/embeddings"] * 2
