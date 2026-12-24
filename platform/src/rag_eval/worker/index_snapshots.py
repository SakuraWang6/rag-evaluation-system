"""Verify a private staged index and report only measured Worker inputs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rag_eval.contracts.canonical import digest_json
from rag_eval.contracts.index_snapshots import (
    index_artifact_digest,
    index_build_config_digest,
    requested_build_inputs,
    verify_index,
)
from rag_eval.contracts.native import OriginalDocumentV2, ResolvedAdapterConfigV2
from rag_eval.contracts.wire import WorkerIdentityV2


def verify_staged_index(resolved_config: ResolvedAdapterConfigV2) -> None:
    """Worker check before starting a target against an isolated copy."""

    request = resolved_config.index_snapshot
    if request is None or request.preparation_mode != "snapshot_mount":
        raise ValueError("a pinned index mount is required")
    verify_index(
        Path(resolved_config.work_dir) / "storage",
        request.index_artifact_digest,
        reject_cache=True,
    )


def snapshot_details(
    resolved_config: ResolvedAdapterConfigV2,
    original_docx: OriginalDocumentV2,
    *,
    identity: WorkerIdentityV2,
    build_inputs: dict[str, Any],
) -> dict[str, Any]:
    """Worker-side receipt fields computed from actual inputs and stored bytes."""

    request = resolved_config.index_snapshot
    if request is None:
        raise ValueError("no prepared index was requested")
    build_digest = index_build_config_digest(
        source_sha256=original_docx.source_sha256,
        identity=identity,
        seed=resolved_config.seed,
        adapter_config=resolved_config.adapter_config,
        build_inputs=build_inputs,
    )
    artifact_digest = index_artifact_digest(Path(resolved_config.work_dir) / "storage")
    if request.preparation_mode == "snapshot_mount":
        if build_digest != request.index_build_config_digest:
            raise ValueError(
                "observed index build configuration or target identity changed"
            )
        if artifact_digest != request.index_artifact_digest:
            raise ValueError(
                "mounted index_artifact_digest differs from the pinned build"
            )
    return {
        **request.model_dump(mode="json", exclude_none=True),
        "ingestion_performed": request.preparation_mode == "fresh_build",
        "snapshot_key": {
            "source_sha256": original_docx.source_sha256,
            "index_build_config_digest": build_digest,
        },
        "index_build_config_digest": build_digest,
        "index_artifact_digest": artifact_digest,
        "worker_identity_digest": digest_json(identity.model_dump(mode="json")),
        "requested_build_digest": digest_json(
            requested_build_inputs(resolved_config.adapter_config)
        ),
        "build_seed": resolved_config.seed,
    }
