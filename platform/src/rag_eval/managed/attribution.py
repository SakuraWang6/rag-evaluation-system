"""Compare already-verified observations at the same member, case, round and seed."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from rag_eval.contracts.observation import ObservationCompleteness, ObservationStatus
from rag_eval.evaluation.unified.models import EvaluationMetricStatus
from rag_eval.runs.plans import digest_json

if TYPE_CHECKING:
    from rag_eval.contracts.native import IngestionReceiptV2
    from rag_eval.runs.models import RunArtifactCaseV2

STAGES = ("candidate", "ranked", "context")


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Stage(_Frozen):
    # Private fingerprints, never returned to a recipient. Identical text from
    # different chunks is not interchangeable, even at a non-critical rank.
    sequence: tuple[str, ...]
    complete: bool


class Observations(_Frozen):
    seed: int
    source: str | None
    index_digest: str | None
    mount_of: str | None
    candidate: Stage | None
    ranked: Stage | None
    context: Stage | None
    context_loss: float | None


def stages(trace):
    if trace is None:
        return dict.fromkeys(STAGES)
    return {
        "candidate": trace.raw_retrieval,
        "ranked": trace.ranked_retrieval,
        "context": trace.final_context,
    }


def _stage(observation) -> Stage | None:
    if (
        observation is None
        or observation.observation_status != ObservationStatus.OBSERVED
    ):
        return None
    if observation.completeness not in (
        ObservationCompleteness.COMPLETE,
        ObservationCompleteness.TRUNCATED,
    ):
        return None
    return Stage(
        sequence=tuple(
            digest_json([item.native_chunk_id, item.content_sha256])
            for item in observation.items
        ),
        complete=observation.completeness == ObservationCompleteness.COMPLETE,
    )


def observe(
    case: RunArtifactCaseV2, receipt: IngestionReceiptV2 | None
) -> Observations:
    trace = case.adapter_result.trace if case.adapter_result else None
    proof = next(
        (
            delta
            for delta in case.evaluation.pipeline_deltas
            if delta.transition == "ranked_to_context"
            and delta.status == EvaluationMetricStatus.OBSERVED
        ),
        None,
    )
    mount = None
    if (
        receipt
        and receipt.details.get("preparation_mode") == "snapshot_mount"
        and receipt.details.get("source_round") == case.repetition
    ):
        mount = receipt.details.get("source_run_id")
    return Observations(
        seed=case.seed,
        source=trace.source_identity.source_sha256 if trace else None,
        index_digest=receipt.index_artifact_digest if receipt else None,
        mount_of=mount,
        context_loss=proof.loss_fraction if proof else None,
        **{name: _stage(stage) for name, stage in stages(trace).items()},
    )


class Alignment(_Frozen):
    status: Literal["MATCH", "DIFFERENT", "UNAVAILABLE"]
    first_difference: int | None = None


def compare(a: Stage | None, b: Stage | None) -> Alignment:
    if a is not None and b is not None:
        for rank, (left, right) in enumerate(zip(a.sequence, b.sequence), 1):
            if left != right:
                return Alignment(status="DIFFERENT", first_difference=rank)
        n, m = len(a.sequence), len(b.sequence)
        if (n < m and a.complete) or (m < n and b.complete):
            return Alignment(status="DIFFERENT", first_difference=min(n, m) + 1)
        if a.complete and b.complete:
            return Alignment(status="MATCH")
    # An equal prefix cannot establish full agreement.
    return Alignment(status="UNAVAILABLE")


def diagnose(left, right, *, shared: bool, controlled: bool) -> dict:
    a, b = left.observations, right.observations
    if (
        a
        and b
        and (a.seed != b.seed or (a.source and b.source and a.source != b.source))
    ):
        raise ValueError("study observations do not describe the same query")
    aligned = {
        name: compare(getattr(a, name, None), getattr(b, name, None)) for name in STAGES
    }
    upstream = [aligned[name].status for name in ("candidate", "ranked")]
    matched_index = bool(
        shared
        and a
        and b
        and a.index_digest
        and a.index_digest == b.index_digest
        and b.mount_of == left.run_id
    )
    if not shared:
        status = "CONFIGURATION_ONLY"
    elif "DIFFERENT" in upstream:
        status = "UPSTREAM_DIFFERENCE"
    elif "UNAVAILABLE" in upstream or aligned["context"].status == "UNAVAILABLE":
        status = "UNAVAILABLE"
    elif not matched_index or not controlled:
        status = "UNVERIFIED_CONTROL"
    elif a.context_loss is None or b.context_loss is None:
        status = "UNAVAILABLE"
    elif aligned["context"].status == "MATCH":
        status = "NO_CONTEXT_CHANGE"
    elif a.context_loss > b.context_loss:
        status = "LESS_CONTEXT_LOSS"
    elif a.context_loss < b.context_loss:
        status = "MORE_CONTEXT_LOSS"
    else:
        status = "CONTEXT_CHANGE"
    return {
        "status": status,
        "shared_index_verified": matched_index,
        "stages": [
            {"stage": name, **result.model_dump()} for name, result in aligned.items()
        ],
    }


def summarize(diagnostics: list[dict]) -> dict:
    counts = []
    for i, name in enumerate(STAGES):
        statuses = [d["stages"][i]["status"] for d in diagnostics]
        counts.append(
            {
                "stage": name,
                "matched": statuses.count("MATCH"),
                "different": statuses.count("DIFFERENT"),
                "unavailable": statuses.count("UNAVAILABLE"),
                "comparable": len(statuses) - statuses.count("UNAVAILABLE"),
            }
        )
    statuses = [d["status"] for d in diagnostics]
    restricted = {
        "UPSTREAM_DIFFERENCE",
        "UNAVAILABLE",
        "UNVERIFIED_CONTROL",
        "CONFIGURATION_ONLY",
    }
    return {
        "scope": "CONFIGURATION_ONLY"
        if not statuses or restricted.intersection(statuses)
        else "CONTEXT_STAGE",
        "paired": len(statuses),
        "upstream_differences": statuses.count("UPSTREAM_DIFFERENCE"),
        "unavailable": statuses.count("UNAVAILABLE"),
        "unverified_control": statuses.count("UNVERIFIED_CONTROL"),
        "less_context_loss": statuses.count("LESS_CONTEXT_LOSS"),
        "more_context_loss": statuses.count("MORE_CONTEXT_LOSS"),
        "stages": counts,
    }
