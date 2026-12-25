from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from rag_eval.artifact_contract import artifact_digest
from rag_eval.comparison import (
    ArtifactComparisonRunV2,
    validate_artifact_comparison_v2,
)
from rag_eval.contracts.native import IngestionReceiptV2
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelArtifactIdentity,
    ModelLock,
)
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec
from rag_eval.execution import adapter_field_digests, stable_effective_config
from rag_eval.runs.plans import ResolvedRunPlanV2, digest_json
from rag_eval.runs.records import RunRecordStateV2, RunRecordV2
from tests.rag_eval_platform.test_run_record_v2 import _record_plan_store

MODEL_LOCK = ModelLock(
    models={
        "llm": ModelArtifactIdentity(
            display_name="fixture",
            requested_ref="fixture",
            revision="1",
            resolver="fixture",
            resolved_at=datetime(2026, 9, 9, tzinfo=UTC),
            verified=True,
        )
    }
)
ANALYSIS = AnalysisContract(analysis_seed=7)
LATENCY = LatencyProtocol()
LOCKS = {
    "model_lock_digest": artifact_digest(MODEL_LOCK),
    "analysis_contract_digest": artifact_digest(ANALYSIS),
    "latency_protocol_digest": artifact_digest(LATENCY),
}


def _formal_fields(spec: ComparisonSpec) -> dict[str, Any]:
    return {
        "formal": True,
        "model_artifacts": MODEL_LOCK.models,
        "analysis_contract": ANALYSIS,
        "latency_protocol": LATENCY,
        "comparison_spec": spec,
        "comparison_spec_digest": artifact_digest(spec),
        **LOCKS,
    }


def _run(
    plan: ResolvedRunPlanV2,
    run_id: str,
    experiment_id: str,
    spec: ComparisonSpec,
    *,
    adapter: dict[str, Any] | None = None,
) -> ArtifactComparisonRunV2:
    now = datetime(2026, 9, 9, tzinfo=UTC)
    experiment = ExperimentSpec(
        experiment_id=experiment_id,
        dataset_release_id=plan.benchmark_release.release_id,
        system_id=plan.system.system_id,
        adapter_id=plan.system.adapter_id,
        adapter_config=adapter or {},
        query_config=plan.query_config.model_dump(mode="json"),
        metric_config=plan.metric_config.model_dump(mode="json"),
        case_ids=list(plan.case_ids),
        case_selection_id=plan.case_selection_id,
        seed=plan.seed,
        repetitions=plan.repetitions,
        **_formal_fields(spec),
    )
    plan = plan.model_copy(
        update={
            "experiment_id": experiment_id,
            "experiment_digest": artifact_digest(experiment),
            "adapter_config_digest": digest_json(experiment.adapter_config),
        }
    )
    return ArtifactComparisonRunV2(
        record=RunRecordV2(
            run_id=run_id,
            experiment_id=experiment_id,
            resolved_plan_path=f"resolved-run-plans/{experiment_id}.json",
            resolved_plan_digest=artifact_digest(plan),
            state=RunRecordStateV2.COMPLETED,
            created_at=now,
            started_at=now,
            completed_at=now,
            artifact_path="artifact-v2/artifact.json",
            artifact_digest="sha256:" + ("b" if run_id == "run-1" else "c") * 64,
        ),
        plan=plan,
        experiment=experiment,
    )


def _runs(
    tmp_path: Path, spec: ComparisonSpec | None = None
) -> list[ArtifactComparisonRunV2]:
    store, reference = _record_plan_store(tmp_path)
    plan = store.get(reference)
    spec = spec or _strict_spec()
    return [
        _run(plan, "run-1", "experiment-1", spec),
        _run(plan, "run-2", "experiment-2", spec),
    ]


def _summary(
    run: ArtifactComparisonRunV2,
    *,
    status: str = "observed",
    value: float | None = 1.0,
    descriptor: str | None = None,
) -> dict[str, Any]:
    if descriptor is None:
        planned = next(
            item
            for item in run.plan.metric_descriptors
            if item.metric_id == "ranked_evidence_coverage@5"
        )
        descriptor = digest_json(planned.model_dump(mode="json"))
    return {
        "artifact_contract_version": "2.0",
        "availability": "available",
        "metrics": {
            "ranked_evidence_coverage@5": {
                "status": status,
                "value": value,
                "coverage": 1.0 if status == "observed" else 0.0,
                "descriptor_digests": [descriptor],
            }
        },
    }


def test_artifact_v2_runs_compare_without_any_legacy_route_projection(
    tmp_path: Path,
) -> None:
    runs = _runs(tmp_path)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.TASK_COMPARABLE,
        summaries={run.run_id: _summary(run) for run in runs},
    )

    assert decision.compatible is True
    assert decision.reasons == ()
    assert decision.metric_decisions[0].comparable is True


def test_artifact_v2_comparison_requires_identical_metric_descriptors(
    tmp_path: Path,
) -> None:
    runs = _runs(tmp_path)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.TASK_COMPARABLE,
        summaries={
            "run-1": _summary(runs[0]),
            "run-2": _summary(runs[1], descriptor="sha256:" + "2" * 64),
        },
    )

    metric = decision.metric_decisions[0]
    assert not metric.comparable
    assert "metric descriptor differs across Runs" in metric.reasons


def test_artifact_v2_comparison_never_turns_unavailable_into_zero(
    tmp_path: Path,
) -> None:
    runs = _runs(tmp_path)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.TASK_COMPARABLE,
        summaries={
            "run-1": _summary(runs[0]),
            "run-2": _summary(runs[1], status="unavailable", value=None),
        },
    )

    metric = decision.metric_decisions[0]
    assert not metric.comparable
    assert any("status is unavailable" in reason for reason in metric.reasons)


def _strict_spec() -> ComparisonSpec:
    return ComparisonSpec(
        comparison_id="comparison-v2",
        experiment_ids=["experiment-1", "experiment-2"],
        tier="strict_controlled",
        controlled_factors=["query.final_context_k"],
        primary_metrics=["ranked_evidence_coverage@5"],
        **LOCKS,
    )


def _strict_summary(run: ArtifactComparisonRunV2) -> dict[str, Any]:
    doc = run.plan.original_document
    receipt = IngestionReceiptV2.build(
        document_id=doc.document_id,
        source_sha256=doc.source_sha256,
        index_fingerprint=run.run_id,
    )
    return {
        **_summary(run),
        "query_execution_issues": [],
        "ingestion_receipts": [receipt.model_dump(mode="json")],
    }


def test_strict_replicates_are_comparable_without_a_winner(
    tmp_path: Path,
) -> None:
    runs = _runs(tmp_path)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=_strict_spec(),
    )

    assert decision.compatible is True
    assert not decision.may_declare_winner
    assert all(
        item.comparable and not item.winner_eligible
        for item in decision.metric_decisions
    )


@pytest.mark.parametrize(
    ("versions", "eligible"),
    [
        (["1.0", "2.0"], True),
        (["1.0", "1.0"], False),
        (["1.0", "unknown"], False),
        (["1.0", None], False),
    ],
)
def test_system_digest_contrast_requires_observed_versions(
    tmp_path, versions, eligible
):
    spec = _strict_spec().model_copy(
        update={"treatment_factors": ["system.system_config_digest"]}
    )
    runs = _runs(tmp_path, spec)
    candidate = runs[1]
    system = candidate.plan.system.model_copy(
        update={"system_config_digest": digest_json("other executable")}
    )
    runs[1] = _run(
        candidate.plan.model_copy(update={"system": system}),
        candidate.run_id,
        candidate.record.experiment_id,
        spec,
    )
    summaries = {run.run_id: _strict_summary(run) for run in runs}
    for run, version in zip(runs, versions, strict=True):
        if version:
            summaries[run.run_id]["system_versions"] = [version]
    result = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert result.compatible == result.may_declare_winner == eligible, result.reasons


def _policy_pair(
    tmp_path, *, factor="context_policy", temperature=0.0, identical=False
):
    store, reference = _record_plan_store(tmp_path)
    plan = store.get(reference)
    spec = _strict_spec().model_copy(
        update={"treatment_factors": [f"adapter.{factor}"]}
    )
    first = {
        "context_policy": "protected_text_kg",
        "temperature": 0.0,
        "protected_text_tokens": 512,
        "requested_model": "fixture",
    }
    second = {**first, "temperature": temperature}
    if not identical:
        if factor == "context_policy":
            first["context_policy"] = "native"
        else:
            second["protected_text_tokens"] = 1024
    runs = [
        _run(plan, "run-1", "experiment-1", spec, adapter=first),
        _run(plan, "run-2", "experiment-2", spec, adapter=second),
    ]
    doc = plan.original_document
    digest = "sha256:" + "f" * 64
    details = {
        "registration_digest": digest,
        "worker_identity_digest": digest,
        "requested_build_digest": digest,
        "index_build_config_digest": digest,
        "snapshot_key": {
            "source_sha256": doc.source_sha256,
            "index_build_config_digest": digest,
        },
        "index_artifact_digest": digest,
        "source_run_id": "run-1",
        "source_round": 1,
        "build_seed": plan.seed,
        "preparation_mode": "fresh_build",
    }
    summaries = {}
    for run in runs:
        receipt = IngestionReceiptV2.build(
            document_id=doc.document_id,
            source_sha256=doc.source_sha256,
            index_fingerprint="graph",
            index_artifact_digest=digest,
            details=details,
            ingested_documents=int(run is runs[0]),
        )
        details = {
            **details,
            "ingestion_performed": False,
            "preparation_mode": "snapshot_mount",
            "source_receipt_digest": receipt.receipt_digest,
        }
        assert run.experiment and run.plan.matches_experiment(run.experiment)
        requested = run.experiment.adapter_config
        # Real Workers can normalize numbers, report defaults and observe
        # model versions at different times. Some options exist only on input.
        effective = stable_effective_config(
            {
                "context_policy": requested["context_policy"],
                "temperature": 0,
                "model_artifacts": {
                    "llm": {"revision": "1", "resolved_at": run.run_id}
                },
            }
        )
        if factor == "protected_text_tokens":
            effective[factor] = requested[factor]
        summaries[run.run_id] = {
            **_summary(run),
            "ingestion_receipts": [receipt.model_dump(mode="json")],
            "adapter_field_digests": adapter_field_digests(requested, effective),
        }
    return runs, summaries, spec


@pytest.mark.parametrize("factor", ["context_policy", "protected_text_tokens"])
def test_strict_policy_allows_normalized_and_effective_only_fields(tmp_path, factor):
    runs, summaries, spec = _policy_pair(tmp_path, factor=factor)
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert decision.compatible and decision.may_declare_winner, decision.reasons


def test_policy_digest_names_are_individual_fields_not_factor_subtrees(tmp_path):
    runs, summaries, spec = _policy_pair(tmp_path)
    summaries["run-2"]["adapter_field_digests"]["context_policy.temperature"] = (
        digest_json({"effective": 0.8})
    )
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert (
        "undeclared treatment/config drift: adapter.context_policy.temperature"
        in decision.reasons
    )


@pytest.mark.parametrize("mask", ["omit", "copy"])
def test_policy_cannot_hide_undeclared_frozen_request_drift(tmp_path, mask):
    runs, summaries, spec = _policy_pair(tmp_path, temperature=0.8)
    left, right = [summary["adapter_field_digests"] for summary in summaries.values()]
    if mask == "omit":
        del left["temperature"], right["temperature"]
    else:
        right["temperature"] = left["temperature"]
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert "undeclared treatment/config drift: adapter.temperature" in decision.reasons


@pytest.mark.parametrize(
    "defect", ["missing", "malformed", "effective-drift", "identical", "copied-policy"]
)
def test_strict_policy_requires_complete_fields_and_a_real_contrast(tmp_path, defect):
    runs, summaries, spec = _policy_pair(tmp_path, identical=defect == "identical")
    left, right = [summary["adapter_field_digests"] for summary in summaries.values()]
    if defect == "missing":
        del left["requested_model"], right["requested_model"]
    elif defect == "malformed":
        left["temperature"] = right["temperature"] = "sha256:invalid"
    elif defect == "effective-drift":
        right["model_artifacts"] = digest_json(
            {"effective": {"llm": {"revision": "2"}}}
        )
    elif defect == "copied-policy":
        right["context_policy"] = left["context_policy"]
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert not decision.compatible and not decision.may_declare_winner
    if defect in ("identical", "copied-policy"):
        assert "no verified change in the declared adapter policy" in decision.reasons
    elif defect == "effective-drift":
        assert (
            "undeclared treatment/config drift: adapter.model_artifacts"
            in decision.reasons
        )
    else:
        assert any(
            "lacks verified adapter field" in reason for reason in decision.reasons
        )


@pytest.mark.parametrize(
    "changes",
    [
        *({field: "sha256:" + "0" * 64} for field in LOCKS),
        {"comparison_id": "rewritten"},
        {"minimum_metric_coverage": 0.5},
        {"controlled_factors": ["query.retrieval_candidate_k"]},
        {"treatment_factors": ["adapter"]},
    ],
)
def test_request_cannot_change_preregistered_locks_or_controls(tmp_path, changes):
    runs = _runs(tmp_path)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=_strict_spec().model_copy(update=changes),
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert any("preregistration" in reason for reason in decision.reasons)
    assert not any(item.winner_eligible for item in decision.metric_decisions)


@pytest.mark.parametrize("lock", LOCKS)
def test_frozen_spec_must_agree_with_individually_verified_locks(tmp_path, lock):
    spec = _strict_spec().model_copy(update={lock: "sha256:" + "0" * 64})
    runs = _runs(tmp_path, spec)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=spec,
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert any(lock in reason for reason in decision.reasons)


@pytest.mark.parametrize("extra", ["same-run", "same-experiment", "same-id"])
def test_strict_selection_requires_one_unique_run_per_experiment(tmp_path, extra):
    runs = _runs(tmp_path)
    first = runs[0]
    if extra == "same-run":
        runs.append(first)
    elif extra == "same-experiment":
        record = first.record.model_copy(update={"run_id": "retry"})
        runs.append(replace(first, record=record))
    else:
        record = runs[1].record.model_copy(update={"run_id": first.run_id})
        runs[1] = replace(runs[1], record=record)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=_strict_spec(),
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert any("one distinct Run" in reason for reason in decision.reasons)


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "informal",
        "other-plan",
        "changed-experiment",
        "inconsistent-plan",
        "broken-lock",
    ],
)
def test_strict_requires_formal_experiment_record_and_matching_plan(tmp_path, defect):
    runs = _runs(tmp_path)
    first = runs[0]
    experiment = first.experiment
    assert experiment is not None
    plan, record = first.plan, first.record
    if defect == "missing":
        experiment = None
    elif defect == "other-plan":
        record = record.model_copy(
            update={"resolved_plan_digest": "sha256:" + "0" * 64}
        )
    elif defect == "changed-experiment":
        experiment = experiment.model_copy(update={"display_name": "replacement"})
    else:
        if defect == "informal":
            experiment = experiment.model_copy(update={"formal": False})
        elif defect == "broken-lock":
            experiment = experiment.model_copy(update={"model_artifacts": {}})
        else:
            experiment = experiment.model_copy(update={"adapter_config": {"top_k": 3}})
        # Keep digests consistent to exercise content checks independently.
        plan = plan.model_copy(
            update={"experiment_digest": artifact_digest(experiment)}
        )
        record = record.model_copy(
            update={"resolved_plan_digest": artifact_digest(plan)}
        )
    runs[0] = replace(first, experiment=experiment, record=record, plan=plan)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=_strict_spec(),
    )
    assert not decision.compatible and not decision.may_declare_winner
    assert any(first.run_id in reason for reason in decision.reasons)


@pytest.mark.parametrize("copy_registered_digest", [False, True])
def test_unknown_primary_cannot_borrow_a_registered_metric_descriptor(
    tmp_path, copy_registered_digest
):
    spec = _strict_spec().model_copy(update={"primary_metrics": ["unknown"]})
    runs = _runs(tmp_path, spec)
    summaries = {run.run_id: _strict_summary(run) for run in runs}
    for summary in summaries.values():
        metrics = summary["metrics"]
        metrics["unknown"] = dict(metrics["ranked_evidence_coverage@5"])
        if not copy_registered_digest:
            metrics["unknown"]["descriptor_digests"] = ["sha256:" + "a" * 64]
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert decision.compatible and not decision.may_declare_winner
    metrics = {metric.metric_id: metric for metric in decision.metric_decisions}
    assert not metrics["unknown"].comparable
    assert not metrics["unknown"].winner_eligible
    assert metrics["ranked_evidence_coverage@5"].comparable


@pytest.mark.parametrize(
    "defect", ["missing", "null", "wrong-source", "wrong-round", "boolean"]
)
def test_strict_comparison_requires_plan_bound_receipts_for_any_treatment(
    tmp_path: Path, defect: str
) -> None:
    runs = _runs(tmp_path)
    summaries = {run.run_id: _strict_summary(run) for run in runs}
    damaged = summaries["run-2"]
    if defect == "missing":
        del damaged["ingestion_receipts"]
    elif defect == "null":
        damaged["ingestion_receipts"] = None
    else:
        doc = runs[1].plan.original_document
        receipt = IngestionReceiptV2.build(
            document_id="another" if defect == "wrong-source" else doc.document_id,
            source_sha256=doc.source_sha256,
            index_fingerprint="run-2",
            details={"source_round": True if defect == "boolean" else 2}
            if defect != "wrong-source"
            else {},
        )
        damaged["ingestion_receipts"] = [receipt.model_dump(mode="json")]
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=_strict_spec()
    )
    assert not decision.compatible
    assert not decision.may_declare_winner
    assert any("run-2" in reason for reason in decision.reasons)


def test_missing_preregistered_metric_on_every_arm_blocks_a_winner(tmp_path: Path):
    spec = _strict_spec()
    absent = "ranked_evidence_coverage@3"
    spec = spec.model_copy(update={"primary_metrics": [*spec.primary_metrics, absent]})
    runs = _runs(tmp_path, spec)
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries={run.run_id: _strict_summary(run) for run in runs},
        spec=spec,
    )
    assert decision.compatible and not decision.may_declare_winner
    metrics = {metric.metric_id: metric for metric in decision.metric_decisions}
    assert not metrics[absent].comparable
    assert metrics[absent].coverage_by_run == {"run-1": 0.0, "run-2": 0.0}
    assert metrics["ranked_evidence_coverage@5"].comparable


def test_zero_coverage_threshold_still_requires_an_observed_primary(tmp_path: Path):
    spec = _strict_spec().model_copy(update={"minimum_metric_coverage": 0.0})
    runs = _runs(tmp_path, spec)
    summaries = {run.run_id: _strict_summary(run) for run in runs}
    metric = summaries["run-1"]["metrics"]["ranked_evidence_coverage@5"]
    for key, invalid in (
        ("coverage", None),
        ("coverage", 0),
        ("coverage", 1.01),
        ("coverage", float("nan")),
        ("value", 1.01),
        ("value", float("inf")),
        ("value", False),
    ):
        metric[key] = invalid
        decision = validate_artifact_comparison_v2(
            runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
        )
        assert decision.compatible and not decision.may_declare_winner, (key, invalid)
        metric[key] = 1.0


@pytest.mark.parametrize(
    "descriptors",
    [[], [""], ["sha256:" + "a" * 64], ["sha256:" + "a" * 64, "sha256:" + "b" * 64]],
    ids=["empty", "blank", "plan-mismatch", "ambiguous"],
)
def test_matching_unbound_descriptors_do_not_allow_a_strict_winner(
    tmp_path: Path, descriptors: list[str]
):
    runs = _runs(tmp_path)
    summaries = {run.run_id: _strict_summary(run) for run in runs}
    for summary in summaries.values():
        summary["metrics"]["ranked_evidence_coverage@5"]["descriptor_digests"] = (
            descriptors
        )
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=_strict_spec()
    )
    assert decision.compatible and not decision.may_declare_winner
    (metric,) = decision.metric_decisions
    assert not metric.winner_eligible
    assert any("descriptor" in reason for reason in metric.reasons)


def test_corrupted_artifact_v2_is_not_comparable(tmp_path: Path) -> None:
    runs = _runs(tmp_path)
    corrupted = _summary(runs[1])
    corrupted["availability"] = "corrupted"
    decision = validate_artifact_comparison_v2(
        runs,
        ComparisonTier.TASK_COMPARABLE,
        summaries={"run-1": _summary(runs[0]), "run-2": corrupted},
    )

    assert decision.compatible is False
    assert any("not verified and available" in reason for reason in decision.reasons)
