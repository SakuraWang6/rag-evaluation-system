"""Confirmatory eligibility from immutable comparison and measured execution evidence."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from rag_eval.comparison import ArtifactComparisonRunV2, validate_artifact_comparison_v2
from rag_eval.contracts.run import ComparisonTier
from rag_eval.managed.admission import Dispatch, resolve
from rag_eval.managed.protocols import protocol_for
from rag_eval.managed.research import ControlMismatch, verify_measured_fields

if TYPE_CHECKING:
    from rag_eval.managed.admission import Admission, BatchChecks
    from rag_eval.service import PlatformService


def _verified_arm(
    service: PlatformService,
    run_id: str,
    adapter_id: str,
    analysis: dict,
    checks: BatchChecks | None,
) -> tuple[ArtifactComparisonRunV2, Admission]:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("invalid managed run")
    path = service.paths.home / "managed" / run_id / "dispatch.json"
    if path.is_symlink():
        raise ValueError("invalid authorization path")
    dispatch = Dispatch.model_validate_json(path.read_bytes())
    history = service.run_history
    record = history.get(run_id)
    admit = checks.resolve if checks else resolve
    admission = admit(service, record.experiment_id)
    admission.validate(dispatch)
    experiment = admission.experiment
    pin = admission.research.pin
    if (
        admission.split != "sealed_test"
        or not pin
        or experiment.adapter_id != adapter_id
        or dispatch.grant_id is None
        or (dispatch.execution_policy.model_extra or {}).get("analysis") != analysis
        or record.run_id != run_id
        or record.resolved_plan_digest != admission.reference.digest
        or record.resolved_plan_path != admission.reference.path
        or history.plan(run_id) != admission.plan
    ):
        raise ValueError("unverified study authorization")

    # The history reader verifies the artifact against its completed record and plan.
    manifest = history.artifact_reader(run_id).manifest()
    if adapter_id == "lightrag" and not manifest.adapter_field_digests:
        raise ControlMismatch("generation", missing=True)
    if (
        not manifest.runtime_profiles
        or not manifest.observation_profiles
        or not manifest.adapter_field_digests
        or not manifest.ingestion_receipts
        or len(manifest.ingestion_receipts) != admission.plan.repetitions
        or any(
            p.system_id != pin.worker.system_id
            or p.system_version != pin.worker.system_version
            for p in manifest.runtime_profiles
        )
        or any(
            p.adapter_id != pin.worker.adapter_id
            or p.adapter_version != pin.worker.adapter_version
            for p in manifest.observation_profiles
        )
    ):
        raise ValueError("missing or conflicting measured worker identity")
    verify_measured_fields(
        experiment, manifest.adapter_field_digests, receipts=manifest.ingestion_receipts
    )

    if adapter_id == "lightrag":
        group = admission.registration(dispatch, run_id)
        if not group or any(
            receipt.details.get("registration_digest") != group.digest
            or receipt.details.get("source_run_id") != group.source_run_id
            or receipt.details.get("worker_identity_digest") != pin.worker_digest
            for receipt in manifest.ingestion_receipts
        ):
            raise ValueError("unverified index origin")
    else:
        for receipt in manifest.ingestion_receipts:
            pin.check_reference_receipt(receipt)
    return ArtifactComparisonRunV2(record, admission.plan, experiment), admission


def strict_pair(
    service: PlatformService,
    left_run_id: str,
    right_run_id: str,
    *,
    analysis: dict,
    checks: BatchChecks | None = None,
    issues: set[str] | None = None,
) -> bool:
    """Validate A then B. Scoring, adjudication and metering are separate gates."""
    try:
        protocol = protocol_for(analysis)
        left, right = protocol.pair
        a, baseline = _verified_arm(
            service, left_run_id, protocol.roles[left]["adapter"], analysis, checks
        )
        b, candidate = _verified_arm(
            service, right_run_id, protocol.roles[right]["adapter"], analysis, checks
        )
        if not protocol.share_index:
            first, second = baseline.metadata(), candidate.metadata()
            if (
                first["comparison_digest"] != second["comparison_digest"]
                or first["research"]["version_digest"]
                == second["research"]["version_digest"]
                or first["system_digest"] == second["system_digest"]
            ):
                return False
        spec = baseline.experiment.comparison_spec
        if (
            spec is None
            or spec != candidate.experiment.comparison_spec
            or spec.experiment_ids != [a.plan.experiment_id, b.plan.experiment_id]
        ):
            return False
        return validate_artifact_comparison_v2(
            [a, b],
            ComparisonTier.STRICT_CONTROLLED,
            summaries={
                run.run_id: service.run_history.artifact_comparison_summary(run.run_id)
                for run in (a, b)
            },
            spec=spec,
        ).compatible
    except ControlMismatch as exc:
        if issues is not None:
            issues.add(exc.code)
        return False
    except (ValueError, OSError, KeyError, RuntimeError):
        return False


def strict_reference(
    service: PlatformService,
    run_id: str,
    *,
    analysis: dict,
    arm_code: str,
    checks: BatchChecks | None = None,
) -> bool:
    """C and D need matching execution evidence but are outside the A/B treatment."""
    try:
        role = protocol_for(analysis).roles[arm_code]
        if role["role"] != "reference":
            return False
        adapter = role["adapter"]
        _verified_arm(service, run_id, adapter, analysis, checks)
        return True
    except (ValueError, OSError, KeyError, RuntimeError):
        return False
