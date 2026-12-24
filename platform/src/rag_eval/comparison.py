"""Fail-closed Artifact 2.0 metric comparison validation."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rag_eval.adapters.evidence import LightRAGGeneration, adapter_field_digests
from rag_eval.adapters.treatments import (
    BUILTIN_CONTROLS,
    applied_value,
    distinct_values,
    is_pinned_version,
)
from rag_eval.artifact_contract import artifact_digest
from rag_eval.contracts.native import IngestionReceiptV2
from rag_eval.contracts.research import ComparisonSpec
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec
from rag_eval.runs.plans import ResolvedRunPlanV2, digest_json
from rag_eval.runs.records import RunRecordStateV2, RunRecordV2

if TYPE_CHECKING:
    from rag_eval.runs.history import ComparisonEvidence
    from rag_eval.service import PlatformService

_VERSION_FACTOR = "system.system_config_digest"
_CONTEXT_FIELDS = frozenset({"context_policy", "protected_text_tokens"})
_TOKEN_FIELDS = frozenset(
    {
        "protected_text_tokens",
        "max_context_tokens",
        "max_entity_tokens",
        "max_relation_tokens",
    }
)
# LightRAG copies these fields from effective_config into each index receipt.
_RECEIPT_FIELDS = _TOKEN_FIELDS | {
    "context_policy",
    "query_mode",
    "code_identity",
    "target_source_digest",
    "tokenizer",
    "evaluation_capabilities",
    "ingestion_policy",
    "model_digests",
}


@dataclass(frozen=True, slots=True)
class MetricComparisonDecision:
    metric_id: str
    comparable: bool
    reasons: tuple[str, ...]
    coverage_by_run: dict[str, float]
    winner_eligible: bool


@dataclass(frozen=True, slots=True)
class ComparisonDecision:
    tier: ComparisonTier
    compatible: bool
    reasons: tuple[str, ...]
    may_declare_winner: bool
    metric_decisions: tuple[MetricComparisonDecision, ...] = field(
        default_factory=tuple
    )


@dataclass(frozen=True, slots=True)
class ArtifactComparisonRunV2:
    """Strict comparisons also require the original, frozen ExperimentSpec."""

    record: RunRecordV2
    plan: ResolvedRunPlanV2
    experiment: ExperimentSpec | None = None

    @property
    def run_id(self) -> str:
        return self.record.run_id


def compare_persisted_runs_v2(
    service: PlatformService,
    run_ids: Sequence[str],
    requested: ComparisonTier,
    *,
    spec: ComparisonSpec | None = None,
) -> ComparisonDecision:
    """Resolve each strict arm from its RunRecord, never from request content."""

    decision, _ = compare_with_evidence(service, run_ids, requested, spec=spec)
    return decision


def compare_with_evidence(
    service: PlatformService,
    run_ids: Sequence[str],
    requested: ComparisonTier,
    *,
    spec: ComparisonSpec | None = None,
) -> tuple[ComparisonDecision, dict[str, ComparisonEvidence]]:
    """Retain the exact verified inputs for the lifetime of the response."""
    evidence = {
        key: service.run_history.comparison_evidence(key) for key in dict.fromkeys(run_ids)
    }
    runs = []
    for run_id in run_ids:
        arm = evidence[run_id]
        experiment = None
        if requested == ComparisonTier.STRICT_CONTROLLED:
            try:
                experiment = service.experiments.get(arm.record.experiment_id)
            except (OSError, ValueError):
                # Report a failed comparison without exposing paths or raw content.
                pass
        runs.append(ArtifactComparisonRunV2(arm.record, arm.plan, experiment))
    decision = validate_artifact_comparison_v2(
        runs,
        requested,
        summaries={key: value.summary for key, value in evidence.items()},
        spec=spec,
        require_active_release=service.require_active_release,
    )
    return decision, evidence


def _preregistration_errors(
    runs: Sequence[ArtifactComparisonRunV2], spec: ComparisonSpec
) -> list[str]:
    errors: list[str] = []
    if (
        len({run.run_id for run in runs}) != len(runs)
        or len({run.record.experiment_id for run in runs}) != len(runs)
        or len(spec.experiment_ids) != len(runs)
    ):
        errors.append(
            "strict comparison requires exactly one distinct Run per experiment"
        )
    requested_digest = artifact_digest(spec)
    for run in runs:
        experiment = run.experiment
        if experiment is None or experiment.formal is not True:
            errors.append(f"{run.run_id} lacks a verified formal ExperimentSpec")
            continue
        try:
            # Revalidate nested lock contents even for in-memory managed callers.
            experiment = ExperimentSpec.model_validate(experiment.model_dump())
        except ValueError:
            errors.append(f"{run.run_id} has an invalid formal ExperimentSpec")
            continue
        if (
            run.record.experiment_id != run.plan.experiment_id
            or run.record.resolved_plan_digest != artifact_digest(run.plan)
            or not run.plan.matches_experiment(experiment)
        ):
            errors.append(f"{run.run_id} differs from its frozen experiment or plan")
        if (
            experiment.comparison_spec_digest != requested_digest
            or experiment.comparison_spec != spec
        ):
            errors.append(f"{run.run_id} ComparisonSpec differs from preregistration")
        for field_name in (
            "model_lock_digest",
            "analysis_contract_digest",
            "latency_protocol_digest",
        ):
            if getattr(spec, field_name) != getattr(experiment, field_name):
                errors.append(f"{run.run_id} {field_name} differs from the experiment")
    return errors


def validate_artifact_comparison_v2(
    runs: list[ArtifactComparisonRunV2],
    requested: ComparisonTier,
    *,
    summaries: dict[str, dict[str, Any]],
    spec: ComparisonSpec | None = None,
    require_active_release: Callable[[str], None] | None = None,
) -> ComparisonDecision:
    """Verify task controls, preregistration and persisted Artifact 2.0 metrics."""

    if len(runs) < 2:
        return ComparisonDecision(
            requested,
            False,
            ("at least two runs are required",),
            False,
        )
    reasons: list[str] = []
    if (
        requested == ComparisonTier.STRICT_CONTROLLED
        and require_active_release is not None
    ):
        # Standalone history stays readable when a later family review blocks a
        # new conclusion. Managed runs check sealed membership during admission.
        for release_id in dict.fromkeys(
            run.plan.benchmark_release.release_id for run in runs
        ):
            try:
                require_active_release(release_id)
            except (OSError, ValueError):
                reasons.append("Benchmark Release is ineligible for strict comparison")
    for run in runs:
        if run.record.state != RunRecordStateV2.COMPLETED:
            reasons.append(f"{run.run_id} is not a completed RunRecordV2")
        summary = summaries.get(run.run_id, {})
        if (
            summary.get("artifact_contract_version") != "2.0"
            or summary.get("availability") != "available"
        ):
            reasons.append(f"{run.run_id} Artifact 2.0 is not verified and available")
    for label, values in (
        (
            "Benchmark Release",
            {
                (
                    run.plan.benchmark_release.release_id,
                    run.plan.benchmark_release.release_digest,
                    run.plan.benchmark_release.benchmark_snapshot_digest,
                )
                for run in runs
            },
        ),
        ("case selection", {run.plan.case_selection_id for run in runs}),
        ("selected cases", {run.plan.case_ids for run in runs}),
        ("repetitions", {run.plan.repetitions for run in runs}),
        ("seed", {run.plan.seed for run in runs}),
    ):
        if len(values) > 1:
            reasons.append(f"task contract differs: {label}")

    if spec is None:
        if requested == ComparisonTier.STRICT_CONTROLLED:
            reasons.append(
                "strict controlled comparison requires a preregistered ComparisonSpec"
            )
    else:
        if spec.tier != requested.value:
            reasons.append("ComparisonSpec tier does not match requested tier")
        if set(spec.experiment_ids) != {run.record.experiment_id for run in runs}:
            reasons.append("ComparisonSpec experiment IDs do not match selected runs")
        plan_configs = [_comparison_config(run.plan) for run in runs]
        if requested == ComparisonTier.STRICT_CONTROLLED:
            reasons.extend(_preregistration_errors(runs, spec))
            _check_adapter_evidence(runs, spec, summaries, plan_configs, reasons)
        for factor in spec.controlled_factors:
            values = [lookup_factor(config, factor) for config in plan_configs]
            if any(value is _MISSING for value in values):
                reasons.append(f"controlled factor is missing: {factor}")
            elif len({serialized(value) for value in values}) > 1:
                reasons.append(f"controlled factor differs: {factor}")
        if requested == ComparisonTier.STRICT_CONTROLLED:
            baseline = flatten_config(plan_configs[0])
            allowed = tuple(spec.treatment_factors)
            for candidate in plan_configs[1:]:
                flattened = flatten_config(candidate)
                for path in sorted(set(baseline).union(flattened)):
                    if baseline.get(path, _MISSING) == flattened.get(path, _MISSING):
                        continue
                    # A policy digest covers one top-level adapter key, even
                    # when that key contains a literal dot.
                    flat_field = path.startswith("adapter.")
                    if path in allowed or (
                        not flat_field
                        and any(path.startswith(f"{factor}.") for factor in allowed)
                    ):
                        continue
                    reasons.append(f"undeclared treatment/config drift: {path}")

    metric_decisions = _metric_decisions(
        runs,
        requested,
        summaries,
        spec,
        reasons,
    )
    if requested == ComparisonTier.EXPLORATORY:
        return ComparisonDecision(
            requested,
            True,
            tuple(dict.fromkeys(reasons)),
            False,
            metric_decisions,
        )
    compatible = not reasons
    primary = set(spec.primary_metrics) if spec is not None else set()
    eligible = [item for item in metric_decisions if item.metric_id in primary]
    return ComparisonDecision(
        requested,
        compatible,
        tuple(dict.fromkeys(reasons)),
        bool(
            compatible
            and requested == ComparisonTier.STRICT_CONTROLLED
            and eligible
            and all(item.winner_eligible for item in eligible)
        ),
        metric_decisions,
    )


def _check_adapter_evidence(
    runs: Sequence[ArtifactComparisonRunV2],
    spec: ComparisonSpec,
    summaries: dict[str, dict[str, Any]],
    plan_configs: list[dict[str, Any]],
    reasons: list[str],
) -> None:
    """Expand adapter fields for strict comparisons before checking drift."""

    treatments = frozenset(
        factor.removeprefix("adapter.")
        for factor in spec.treatment_factors
        if factor.startswith("adapter.")
    )
    controls = frozenset(
        factor.removeprefix("adapter.")
        for factor in spec.controlled_factors
        if factor.startswith("adapter.")
    )
    context_comparison = bool(treatments & _CONTEXT_FIELDS) or any(
        len(
            {
                digest_json(run.experiment.adapter_config.get(key))
                for run in runs
                if run.experiment is not None
            }
        )
        > 1
        for key in _CONTEXT_FIELDS
    )
    reasons.extend(
        _index_equivalence_errors(
            runs,
            summaries,
            require_match=context_comparison,
            declared=treatments | controls,
        )
    )
    if "adapter" in spec.treatment_factors or "configuration_digest" in treatments:
        reasons.append("a policy comparison must declare individual adapter fields")
    versions = [summaries.get(run.run_id, {}).get("system_versions") for run in runs]
    if _VERSION_FACTOR not in spec.treatment_factors and any(
        value != versions[0] for value in versions[1:]
    ):
        reasons.append("undeclared treatment/config drift: measured system version")
    for factor in spec.treatment_factors:
        if factor == "adapter" or factor.startswith("adapter."):
            continue
        values = [lookup_factor(config, factor) for config in plan_configs]
        if any(value is _MISSING or value is None for value in values):
            reasons.append(f"missing frozen treatment: {factor}")
        elif factor.startswith("query."):
            if not _applied_contrast(runs, factor, values, reasons):
                reasons.append(f"no verified contrast for {factor}")
        elif factor == _VERSION_FACTOR:
            # A different launch configuration alone cannot show which
            # system version actually ran. Check both sources of evidence.
            measured = [
                items[0]
                if isinstance(items, list)
                and len(items) == 1
                and is_pinned_version(items[0])
                else None
                for items in versions
            ]
            if not distinct_values(values) or not distinct_values(measured):
                reasons.append(f"no verified version contrast for {factor}")
        else:
            reasons.append(f"unsupported strict treatment: {factor}")
    # Measured controls matter even when the only declared change is in a
    # query or system field. A request digest alone conceals effective drift.
    required = treatments | controls
    if context_comparison:
        required |= {"context_policy"}
    for run, config in zip(runs, plan_configs, strict=True):
        summary = summaries.get(run.run_id, {})
        issues = summary.get("query_execution_issues")
        if issues or (run.plan.system.adapter_id == "lightrag" and issues != []):
            reason = (
                "conflict"
                if isinstance(issues, list) and "conflict" in issues
                else "unverified"
            )
            reasons.append(f"{run.run_id}: query execution {reason}")
        dependencies = set(required)
        if run.experiment:
            # Reconcile direct policy fields even when a caller omitted the
            # control from the spec. Equal drift in both arms can hide here.
            requested = run.experiment.adapter_config
            direct = {"context_policy", "query_mode"} | BUILTIN_CONTROLS.get(
                run.plan.system.adapter_id, set()
            )
            dependencies.update(key for key in direct if requested.get(key) is not None)
            if run.plan.system.adapter_id == "lightrag" and "generation" in requested:
                dependencies.add("generation")
        if run.plan.system.adapter_id in {"lightrag", "hybrid-rag"} and treatments & {
            "rerank_model",
            "rerank_binding",
        }:
            dependencies.add("enable_rerank")
            if (
                run.plan.system.adapter_id == "hybrid-rag"
                and "rerank_model" in treatments
            ):
                dependencies.add("rerank_binding")
        config["adapter"] = _policy_fields(
            run, summary, frozenset(dependencies), reasons
        )
    unchanged = [
        key
        for key in sorted(treatments)
        if not _policy_changed(runs, plan_configs, key, reasons)
    ]
    if treatments and len(unchanged) == len(treatments):
        reasons.append("no verified change in the declared adapter policy")
    reasons.extend(f"no verified contrast for adapter.{key}" for key in unchanged)


def _policy_fields(
    run: ArtifactComparisonRunV2,
    summary: dict[str, Any],
    required: frozenset[str],
    errors: list[str],
) -> dict[str, tuple[str | None, str | None]]:
    """Keep the frozen request and the execution evidence as independent controls."""

    requested = run.experiment.adapter_config if run.experiment else {}
    fields = summary.get("adapter_field_digests")
    if not isinstance(fields, dict):
        fields = {}
    names = {key for key in fields if isinstance(key, str) and key}
    valid = {
        key: fields[key]
        for key in names
        if isinstance(fields[key], str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", fields[key])
    }
    if (
        len(valid) != len(fields)
        or not required <= valid.keys()
        or not requested.keys() <= valid.keys()
    ):
        errors.append(f"{run.run_id} lacks verified adapter field differences")

    # A digest over both inputs changes even when the Worker ignores the request.
    # Reconstruct the only valid receipt for each explicit policy, arm by arm.
    # Other inputs may legitimately be normalized, omitted or defaulted.
    for key in sorted(required):
        value = requested.get(key)
        if (
            value is None
            or (
                key in {"context_policy", "query_mode"}
                and (not isinstance(value, str) or not value.strip())
            )
            or (key in _TOKEN_FIELDS and (type(value) is not int or value < 1))
            or (key == "enable_rerank" and type(value) is not bool)
            or (key == "generation" and not isinstance(value, dict))
            or (key == "temperature" and type(value) not in {int, float})
        ):
            errors.append(f"{run.run_id}: missing or invalid frozen adapter.{key}")
            valid.pop(key, None)
            continue
        field = {key: value}
        observed = valid.get(key)
        if key == "generation" and run.plan.system.adapter_id == "lightrag":
            try:
                fixed = LightRAGGeneration.frozen(
                    value, run.plan.query_config.generation_options
                )
            except ValueError:
                errors.append(f"{run.run_id}: missing or invalid frozen adapter.{key}")
                valid.pop(key, None)
                continue
            status = fixed.evidence(value, observed)
            if status == "verified":
                # Normalize only after verifying this arm's original receipt.
                canonical = {key: fixed.normalized()}
                requested = {**requested, **canonical}
                valid[key] = adapter_field_digests(canonical, canonical)[key]
                continue
            missing = status == "missing"
        elif observed == adapter_field_digests(field, field)[key]:
            continue
        else:
            missing = not observed or observed == adapter_field_digests(field, {})[key]
        if missing:
            errors.append(f"{run.run_id}: missing effective adapter.{key} evidence")
        else:
            errors.append(
                f"{run.run_id}: effective adapter.{key} differs from preregistration"
            )
        valid.pop(key, None)

    return {
        key: (
            digest_json(requested[key]) if key in requested else None,
            valid.get(key),
        )
        for key in sorted(names | requested.keys())
    }


def _policy_changed(
    runs: Sequence[ArtifactComparisonRunV2],
    configs: Sequence[dict[str, Any]],
    key: str,
    errors: list[str],
) -> bool:
    # The receipts establish exact evidence for each arm. A difference in
    # JSON encodings alone cannot establish a numerical contrast.
    values = []
    for run, config in zip(runs, configs, strict=True):
        if not run.experiment or config["adapter"].get(key, (None, None))[1] is None:
            return False
        values.append(run.experiment.adapter_config[key])
    gateway = {
        run.run_id
        for run, config in zip(runs, configs, strict=True)
        if run.experiment
        and config["adapter"].get("model_transport", (None, None))[1]
        == adapter_field_digests(
            run.experiment.adapter_config, {"model_transport": "gateway"}
        )["model_transport"]
    }
    return _applied_contrast(runs, f"adapter.{key}", values, errors, gateway=gateway)


def _applied_contrast(
    runs: Sequence[ArtifactComparisonRunV2],
    factor: str,
    values: list[Any],
    errors: list[str],
    *,
    gateway: set[str] | None = None,
) -> bool:
    if not distinct_values(values):
        return False
    varied = set()
    if factor == "adapter.generation":
        varied = {
            name
            for name in set().union(*values)
            if any(value.get(name) != values[0].get(name) for value in values[1:])
        }
    active = []
    for run, value in zip(runs, values, strict=True):
        if not run.experiment:
            return False
        try:
            applied = applied_value(
                run.plan.system.adapter_id,
                run.experiment.adapter_config,
                run.plan.query_config,
                factor,
                value,
                varied,
                gateway=gateway is not None and run.run_id in gateway,
            )
        except (TypeError, ValueError):
            applied = None
        if applied is None:
            errors.append(f"{run.run_id}: query bypasses or overrides {factor}")
        active.append(applied)
    return distinct_values(active)


def _index_equivalence_errors(
    runs: Sequence[ArtifactComparisonRunV2],
    summaries: dict[str, dict[str, Any]],
    *,
    require_match: bool,
    declared: frozenset[str],
) -> list[str]:
    """A shared lookup key alone says nothing about a nondeterministic build."""

    errors: list[str] = []
    pins: dict[int, tuple[object, ...]] = {}
    for run in runs:
        summary = summaries.get(run.run_id, {})
        requested = run.experiment.adapter_config if run.experiment else {}
        fields = summary.get("adapter_field_digests")
        raw = summary.get("ingestion_receipts")
        if not isinstance(raw, (tuple, list)) or len(raw) != run.plan.repetitions:
            errors.append(
                f"{run.run_id} lacks a verified index receipt for every round"
            )
            continue
        for number, value in enumerate(raw, start=1):
            try:
                receipt = IngestionReceiptV2.model_validate(value)
            except ValueError:
                errors.append(f"{run.run_id} has an invalid index receipt")
                continue
            details = receipt.details
            # A mount retains the original build pin but reports this arm's own
            # settings. Compare any overlapping observations even on later rounds.
            keys = details.keys() & (_RECEIPT_FIELDS | declared)
            if run.plan.system.adapter_id == "lightrag" and "generation" in details:
                # A separate mount receipt, when present, must attest to the same
                # settings as the prepared Worker. Both are checked against the plan.
                keys.discard("generation")
                try:
                    fixed = LightRAGGeneration.model_validate(
                        requested.get("generation")
                    )
                    status = fixed.observation(details["generation"])
                except ValueError:
                    status = "conflict"
                if status != "verified":
                    problem = "lacks" if status == "missing" else "conflicts with"
                    errors.append(
                        f"{run.run_id}: receipt {problem} effective "
                        f"adapter.generation evidence for round {number}"
                    )
            expected = adapter_field_digests(
                {key: requested[key] for key in keys & requested.keys()},
                {key: details[key] for key in keys},
            )
            for key, digest in expected.items():
                if not isinstance(fields, dict) or fields.get(key) != digest:
                    errors.append(
                        f"{run.run_id}: receipt conflicts with effective "
                        f"adapter.{key} evidence for round {number}"
                    )
            if details.get("external_preexisting_index"):
                errors.append(f"{run.run_id} cannot verify its external index")
            # Independent builds can use ordered receipts without a snapshot.
            # Any explicit round identity must agree with that order.
            source_round = details.get("source_round")
            if (
                receipt.source_sha256 != run.plan.original_document.source_sha256
                or receipt.document_id != run.plan.original_document.document_id
                or (
                    "source_round" in details
                    and (type(source_round) is not int or source_round != number)
                )
            ):
                errors.append(
                    f"{run.run_id} has a conflicting receipt for round {number}"
                )
                continue
            if not require_match:
                continue
            if (
                details.get("preparation_mode") not in ("fresh_build", "snapshot_mount")
                or details.get("build_seed") != run.plan.seed + number - 1
                or (
                    details["preparation_mode"] == "fresh_build"
                    and details.get("source_run_id") != run.run_id
                )
            ):
                errors.append(
                    f"{run.run_id} has no verified index match for round {number}"
                )
                continue
            pin = (
                details["registration_digest"],
                details["source_run_id"],
                details.get("source_receipt_digest", receipt.receipt_digest),
                details["index_build_config_digest"],
                details["worker_identity_digest"],
                details["requested_build_digest"],
                receipt.index_fingerprint,
                receipt.index_artifact_digest,
            )
            if pins.setdefault(number, pin) != pin:
                errors.append(f"prepared index differs for round {number}")
    return errors


def _comparison_config(plan: ResolvedRunPlanV2) -> dict[str, Any]:
    """Expose only frozen plan fields to ComparisonSpec factor paths."""

    return {
        "benchmark": plan.benchmark_release.model_dump(mode="json"),
        "document": plan.original_document.model_dump(mode="json"),
        "system": plan.system.model_dump(mode="json"),
        "adapter": {"configuration_digest": plan.adapter_config_digest},
        "query": plan.query_config.model_dump(mode="json"),
        "metrics": plan.metric_config.model_dump(mode="json"),
        "evaluation": plan.evaluation_profile.model_dump(mode="json"),
        "resources": plan.resource_limits.model_dump(mode="json"),
        "case_ids": list(plan.case_ids),
        "case_selection_id": plan.case_selection_id,
        "seed": plan.seed,
        "repetitions": plan.repetitions,
    }


_MISSING = object()


def flatten_config(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        flattened: dict[str, Any] = {}
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            flattened.update(flatten_config(child, child_prefix))
        return flattened or {prefix: {}}
    if isinstance(value, list):
        flattened = {}
        for index, child in enumerate(value):
            child_prefix = f"{prefix}.{index}" if prefix else str(index)
            flattened.update(flatten_config(child, child_prefix))
        return flattened or {prefix: []}
    return {prefix: value}


def lookup_factor(config: dict[str, Any], path: str) -> Any:
    current: Any = config
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _metric_decisions(
    runs: Sequence[ArtifactComparisonRunV2],
    requested: ComparisonTier,
    summaries: dict[str, dict[str, Any]],
    spec: ComparisonSpec | None,
    global_reasons: list[str],
) -> tuple[MetricComparisonDecision, ...]:
    by_run = {}
    for run in runs:
        metrics = summaries.get(run.run_id, {}).get("metrics")
        by_run[run.run_id] = metrics if isinstance(metrics, dict) else {}
    metric_ids = {
        key for metrics in by_run.values() for key in metrics if isinstance(key, str)
    }
    # A missing primary on every arm still belongs in the winner decision.
    if spec is not None:
        metric_ids.update(spec.primary_metrics)
    planned = {
        (run.run_id, item.metric_id): digest_json(item.model_dump(mode="json"))
        for run in runs
        for item in run.plan.metric_descriptors
    }
    known_digests = set(planned.values())
    required_coverage = spec.minimum_metric_coverage if spec else 1.0
    declared_treatment = bool(spec and spec.treatment_factors)
    decisions: list[MetricComparisonDecision] = []
    for metric_id in sorted(metric_ids):
        strict_primary = (
            requested == ComparisonTier.STRICT_CONTROLLED
            and spec is not None
            and metric_id in spec.primary_metrics
        )
        reasons: list[str] = []
        coverage: dict[str, float] = {}
        descriptor_digests: set[str] = set()
        for run in runs:
            metric = by_run[run.run_id].get(metric_id)
            if not isinstance(metric, dict):
                coverage[run.run_id] = 0.0
                reasons.append(f"{run.run_id}: metric is absent")
                continue
            status = metric.get("status")
            value = metric.get("value")
            raw_coverage = metric.get("coverage")
            coverage[run.run_id] = (
                float(raw_coverage)
                if type(raw_coverage) in (int, float) and 0 < raw_coverage <= 1
                else 0.0
            )
            raw_descriptors = metric.get("descriptor_digests")
            if (
                isinstance(raw_descriptors, (list, tuple))
                and len(raw_descriptors) == 1
                and isinstance(raw_descriptors[0], str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", raw_descriptors[0])
            ):
                digest = raw_descriptors[0]
                descriptor_digests.add(digest)
                expected = planned.get((run.run_id, metric_id))
                # Diagnostic metrics may have their own descriptors. They cannot
                # reuse a core descriptor or qualify as an unplanned primary.
                if expected is None and (digest in known_digests or strict_primary):
                    reasons.append(
                        f"{run.run_id}: no planned descriptor for this metric"
                    )
                elif expected is not None and digest != expected:
                    reasons.append(f"{run.run_id}: metric descriptor differs from plan")
            else:
                reasons.append(
                    f"{run.run_id}: expected a single valid metric descriptor"
                )
            if status != "observed":
                reasons.append(f"{run.run_id}: metric status is {status}")
            elif type(value) not in (int, float) or not 0 <= value <= 1:
                reasons.append(f"{run.run_id}: invalid observed metric value")
            elif not coverage[run.run_id]:
                reasons.append(f"{run.run_id}: no verified metric coverage")
            elif coverage[run.run_id] < required_coverage:
                reasons.append(
                    f"{run.run_id}: metric coverage "
                    f"{coverage[run.run_id]:.3f} is below "
                    f"{required_coverage:.3f}"
                )
        if len(descriptor_digests) > 1:
            reasons.append("metric descriptor differs across Runs")
        comparable = not reasons and not global_reasons
        decisions.append(
            MetricComparisonDecision(
                metric_id=metric_id,
                comparable=comparable,
                reasons=tuple(dict.fromkeys(reasons)),
                coverage_by_run=coverage,
                # Identical replications can be compared descriptively. A
                # winner additionally requires an observed intervention.
                winner_eligible=comparable and strict_primary and declared_treatment,
            )
        )
    return tuple(decisions)


def serialized(value: Any) -> str:
    return repr(value)


__all__ = [
    "ArtifactComparisonRunV2",
    "ComparisonDecision",
    "MetricComparisonDecision",
    "compare_persisted_runs_v2",
    "flatten_config",
    "lookup_factor",
    "validate_artifact_comparison_v2",
]
