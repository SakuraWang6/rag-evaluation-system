"""Native-context study using only synthetic documents and offline Worker receipts."""

import json
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest

from rag_eval.comparison import ArtifactComparisonRunV2, validate_artifact_comparison_v2
from rag_eval.contracts.native import PreparedSystemV2
from rag_eval.contracts.observation import ObservationProfileIdentity
from rag_eval.contracts.run import ComparisonTier
from rag_eval.contracts.wire import WorkerHealthV2, WorkerIdentityV2
from rag_eval.execution import (
    RunExecutor,
    adapter_field_digests,
    stable_effective_config,
)
from rag_eval.managed import deployment, engine, reports
from rag_eval.managed.admission import resolve
from rag_eval.managed.qualification import strict_pair
from rag_eval.managed.research import ControlMismatch, Research, measured_fields
from rag_eval.runs.plans import digest_json
from rag_eval.service import PlatformService
from tests.rag_eval_platform import test_managed_planning as planning
from tests.rag_eval_platform import test_managed_qualification as managed
from tests.rag_eval_platform.test_curation_cli import _papers
from tests.rag_eval_platform.test_managed_inference import study_analysis
from tests.rag_eval_platform.test_managed_reports import _access
from tests.rag_eval_platform.test_observed_policy import _rebuild_mount
from tests.rag_eval_platform.test_run_record_v2 import _NativeClient, _NativeProvider

custodian = planning.custodian
make_arm = managed.make_arm
FROZEN = {"seed": 17, "temperature": 0.0}
EXPANDED = {**FROZEN, "user_prompt": None, "response_type": None}
MISSING = "CONTROL_MISSING_GENERATION"
MISMATCH = "CONTROL_MISMATCH_GENERATION"


def _probe(service, provider, command):
    adapter = command.adapter_id
    return WorkerHealthV2(
        ready=True,
        status="ok",
        identity=WorkerIdentityV2(
            adapter_id=adapter,
            system_id=adapter,
            adapter_version="1.0",
            system_version="2.0",
        ),
        details={
            "model_transport": "gateway",
            "managed_models_digest": digest_json(
                json.loads(command.environment["RAG_EVAL_MANAGED_MODELS"])
            ),
            "target_source_digest": managed.DIGEST,
            "evaluation_capabilities": {
                "query_modes": ["mix"],
                "context_policies": ["native", "protected_text_kg"],
                "stage_trace_modes": ["mix"],
                "protected_text_modes": ["mix"],
                "trace_schema_version": "1.2",
            },
        },
    )


def _plans(custodian, tmp_path, monkeypatch, *, repetitions=1):
    monkeypatch.setattr(deployment, "probe_worker", _probe)
    monkeypatch.setattr(engine, "probe_worker", _probe)
    cli, service = custodian
    _, sealed = cli(*_papers(tmp_path), "--managed", "--holdout-families", 1)["suites"]
    config = json.loads(planning.config(tmp_path).read_text())
    config["protocol_version"] = "native-context/1"
    config["workers"] = {
        code: {
            "python_executable": sys.executable,
            "connection_id": f"installed-{code}",
            **(
                {"expected_target_source_digest": managed.DIGEST}
                if code in "AB"
                else {}
            ),
        }
        for code in "ABCD"
    }
    deploy = cli("managed-deploy", planning.write_config(tmp_path, config))
    plans = cli(*planning.plans(sealed, deploy), "--repetitions", repetitions)["plans"]
    return {row["arm_code"]: resolve(service, row["experiment_id"]) for row in plans}


class _LightRAG(_NativeClient):
    def __init__(self, arm, receipt, generation, *, later_receipts=()):
        super().__init__(adapter_id="lightrag", system_id="lightrag")
        self.arm = arm
        self.receipts = (receipt, *later_receipts)
        self.generation = generation
        self.preflight_error = None

    def health(self):
        return WorkerHealthV2(
            identity=self.arm.research.pin.worker, ready=True, status="ok"
        )

    def prepare(self, original, resolved, *, timeout):
        base = super().prepare(original, resolved, timeout=timeout)
        experiment = self.arm.experiment
        identity = self.arm.research.pin.worker
        effective = {**resolved.adapter_config, **measured_fields(experiment)}
        effective["model_artifacts"] = {
            name: item.model_dump(mode="json")
            for name, item in experiment.model_artifacts.items()
        }
        if self.generation is None:
            effective.pop("generation")
        else:
            effective["generation"] = self.generation
        self.prepared = PreparedSystemV2.build(
            effective_config=effective,
            source_identity=base.source_identity,
            runtime_profile=base.runtime_profile.model_copy(
                update={"system_version": identity.system_version}
            ),
            observation_profile=ObservationProfileIdentity.build(
                profile_id="native",
                adapter_id=self.adapter_id,
                adapter_version=identity.adapter_version,
                capabilities=self.capabilities,
            ),
            ingestion_receipt=self.receipts[resolved.repetition - 1],
        )
        try:
            self.arm.research.pin.check_prepared(
                experiment, self.prepared, stable_effective_config(effective)
            )
        except ControlMismatch as error:
            self.preflight_error = error.code
        return self.prepared

    def query(self, prepared, query):
        result = super().query(prepared, query)
        result.telemetry["query_execution"] = "verified"
        return result


def _publish(service, arm, run_id, dispatch, client):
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
    # Publish even a noncompliant Worker through the ordinary executor to test
    # historical report eligibility without modifying any completed artifact.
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
    ("left", "right", "rejected", "expected"),
    [
        (FROZEN, FROZEN, "", None),
        (EXPANDED, {"seed": 17, "temperature": 0}, "", None),
        (None, None, "AB", MISSING),
        ({"seed": 17}, {"seed": 17}, "AB", MISSING),
        ({"temperature": 0}, FROZEN, "A", MISSING),
        (FROZEN, None, "B", MISSING),
        ({**FROZEN, "seed": 99}, {**FROZEN, "seed": 99}, "AB", MISMATCH),
        (
            {**FROZEN, "temperature": 0.85},
            {**FROZEN, "temperature": 0.85},
            "AB",
            MISMATCH,
        ),
        (FROZEN, {**EXPANDED, "seed": 99}, "B", MISMATCH),
        (FROZEN, {**FROZEN, "temperature": False}, "B", MISMATCH),
    ],
    ids=[
        "compact",
        "expanded",
        "missing-both",
        "missing-temperature",
        "missing-seed",
        "missing-B",
        "seeds",
        "temperatures",
        "seed-B",
        "boolean-B",
    ],
)
def test_generation_evidence_after_restart(
    custodian, tmp_path, monkeypatch, left, right, rejected, expected
):
    arms = _plans(custodian, tmp_path, monkeypatch)
    _verify_reopened(custodian[1], arms, left, right, rejected, expected, {})


@pytest.mark.parametrize(
    ("target", "observation", "expected"),
    [
        ("AB", {**FROZEN, "temperature": -0.0, "user_prompt": None}, None),
        ("AB", {"temperature": 0.9, "seed": 99}, MISMATCH),
        ("A", {**FROZEN, "seed": 99}, MISMATCH),
        ("B", {"temperature": 0}, MISSING),
        ("A", {"seed": 17}, MISSING),
        ("B", {**FROZEN, "response_type": "different"}, MISMATCH),
        ("B", {**FROZEN, "temperature": False}, MISMATCH),
    ],
)
def test_additional_index_generation_after_restart(
    custodian, tmp_path, monkeypatch, target, observation, expected
):
    # Only the second build/mount carries the optional observation. A valid
    # first round must not hide a later conflict or a partially reported value.
    arms = _plans(custodian, tmp_path, monkeypatch, repetitions=2)
    details = {role: {"generation": observation} for role in target}
    _verify_reopened(custodian[1], arms, EXPANDED, FROZEN, target, expected, details)


def _verify_reopened(service, arms, left, right, rejected, expected, details):
    analysis = study_analysis(("qasper",))
    sources = [None] * arms["A"].plan.repetitions
    receipts = {}
    for role, run_id, generation in (("A", managed.A, left), ("B", managed.B, right)):
        arm = arms[role]
        assert arm.plan.seed == 17
        assert "adapter.generation" in arm.experiment.comparison_spec.controlled_factors
        assert arm.experiment.adapter_config["generation"] == FROZEN
        dispatch = managed._dispatch(arm, analysis=analysis, role=role)
        sources = [
            managed._receipt(
                arm,
                dispatch,
                run_id,
                source,
                source_round=number,
                build_seed=arm.plan.seed + number - 1,
                **(details.get(role, {}) if number == arm.plan.repetitions else {}),
            )
            for number, source in enumerate(sources, 1)
        ]
        client = _LightRAG(arm, sources[0], generation, later_receipts=sources[1:])
        _publish(service, arm, run_id, dispatch, client)
        effective = stable_effective_config(client.prepared.effective_config)
        receipts[run_id] = adapter_field_digests(
            arm.experiment.adapter_config, effective
        )
        assert client.preflight_error == (expected if role in rejected else None)
        raw = {"requested": FROZEN}
        if generation is not None:
            raw["effective"] = generation
        assert receipts[run_id]["generation"] == digest_json(raw)

    reopened = PlatformService(service.paths, managed_secret=planning.SECRET)
    history = reopened.run_history
    runs, summaries = [], {}
    for run_id, receipt in receipts.items():
        record = history.get(run_id)
        arm = resolve(reopened, record.experiment_id)
        runs.append(ArtifactComparisonRunV2(record, arm.plan, arm.experiment))
        summaries[run_id] = history.artifact_comparison_summary(run_id)
        assert summaries[run_id]["adapter_field_digests"] == receipt
        assert (
            history.artifact_reader(run_id).manifest().adapter_field_digests == receipt
        )
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries=summaries,
        spec=arms["A"].experiment.comparison_spec,
    )
    assert decision.compatible == (expected is None), decision.reasons
    if expected:
        assert not decision.may_declare_winner
        assert any("adapter.generation" in reason for reason in decision.reasons)
    issues = set()
    assert strict_pair(
        reopened, managed.A, managed.B, analysis=analysis, issues=issues
    ) == (expected is None)
    assert issues == ({expected} if expected else set())
    report = _freeze_and_read(reopened, analysis, runs)
    assert report["comparison_eligible"] == (expected is None)
    assert report["classification"] == ("EXPLORATORY" if expected else "CONFIRMATORY")
    if expected:
        assert expected in report["domains"][0]["inference"]["reasons"]


def _freeze_and_read(service, analysis, runs):
    batch = reports.FreezeRequest(
        study_id=UUID(int=3),
        registration_id=UUID(int=1),
        registration_digest=managed.DIGEST,
        classification="CONFIRMATORY",
        metering_complete=True,
        analysis=analysis,
        runs=tuple(
            reports.RunPin(
                run_id=run.run_id,
                experiment_id=run.record.experiment_id,
                plan_digest=run.record.resolved_plan_digest,
                artifact_digest=run.record.artifact_digest,
                member_id=UUID(int=4),
                domain="qasper",
                arm_code=code,
                query_tokens=10,
            )
            for run, code in zip(runs, ("A", "B"), strict=True)
        ),
    )
    version = reports.freeze_report(service, batch)
    query = reports.ReadRequest.model_validate_json(json.dumps(_access(version)))
    reopened = PlatformService(service.paths, managed_secret=planning.SECRET)
    return reports.read_report(reopened, query)


@pytest.mark.parametrize(
    "override",
    [
        {"temperature": False},
        {"temperature": -1},
        {"temperature": 2.1},
        {"temperature": "0"},
        {"seed": False},
        {"seed": -1},
        {"seed": 2**31},
        {"seed": 0.0},
        {"seed": 123},
        {"seed": None},
        {"temperature": None},
        {"unknown": None},
    ],
)
def test_invalid_frozen_generation_never_pins_a_worker(tmp_path, make_arm, override):
    arm = make_arm("A")
    experiment = arm.experiment
    experiment.adapter_config["generation"].update(override)
    assert Research.resolve(tmp_path, experiment, arm.plan).pin is None


@pytest.mark.parametrize(
    "override",
    [
        {"seed": False},
        {"temperature": False},
        {"seed": None},
        {"temperature": None},
        {"temperature": "0"},
        {"unknown": None},
        {"user_prompt": "different instruction"},
        {"response_type": "unexpected format"},
    ],
)
def test_malformed_generation_is_not_a_matching_receipt(make_arm, override):
    arm = make_arm("A")
    experiment, pin = arm.experiment, arm.research.pin
    effective = measured_fields(experiment)
    effective["generation"] = {**experiment.adapter_config["generation"], **override}
    prepared = SimpleNamespace(
        runtime_profile=pin.worker, observation_profile=pin.worker
    )
    with pytest.raises(ControlMismatch, match="generation"):
        pin.check_prepared(experiment, prepared, effective)


def test_optional_index_generation_must_agree_with_preparation(
    tmp_path, monkeypatch, make_arm
):
    arms = {managed.A: make_arm("A"), managed.B: make_arm("B")}
    service, manifests = managed._history(tmp_path, monkeypatch, arms)
    summary = service.run_history.artifact_comparison_summary(managed.B)
    fixed = arms[managed.B].experiment.adapter_config["generation"]
    for value, allowed in [
        ({**fixed, "response_type": None, "temperature": -0.0}, True),
        ({**fixed, "temperature": False}, False),
        ({**fixed, "temperature": 0.9}, False),
    ]:
        manifests[managed.B].ingestion_receipts[0] = _rebuild_mount(
            summary, generation=value
        )
        assert (
            strict_pair(service, managed.A, managed.B, analysis=managed.ANALYSIS)
            is allowed
        )


def test_absent_generation_digest_is_missing_even_with_matching_other_controls(
    tmp_path, monkeypatch, make_arm
):
    arms = {managed.A: make_arm("A"), managed.B: make_arm("B")}
    service, manifests = managed._history(tmp_path, monkeypatch, arms)
    for manifest in manifests.values():
        del manifest.adapter_field_digests["generation"]
    for evidence in (manifests[managed.A].adapter_field_digests, None):
        manifests[managed.A].adapter_field_digests = evidence
        issues = set()
        assert not strict_pair(
            service, managed.A, managed.B, analysis=managed.ANALYSIS, issues=issues
        )
        assert issues == {MISSING}


@pytest.mark.parametrize(
    "option", [{"seed": 91}, {"temperature": 0.4}, {"temperature": False}]
)
def test_conflicting_query_cannot_override_prepared_sampling(
    make_arm, tmp_path, option
):
    arm = make_arm("A")
    arm.experiment.query_config["generation_options"] = option
    assert Research.resolve(tmp_path, arm.experiment, arm.plan).pin is None
