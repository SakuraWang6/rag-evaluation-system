"""Content-addressed prepared indexes, pinned to a registered build per round.

Workers only see isolated copies in work_dir/storage. The platform owns both
the immutable file trees and the original receipts. A lookup key can have
multiple different artifacts, so there is deliberately no "latest" lookup.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.contracts.native import (
    IndexSnapshotRequestV2,
    IngestionReceiptV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.runs.plans import digest_json
from rag_eval.storage.ids import safe_id


class IndexRegistration(BaseModel):
    """A controlled sharing group for one source Run and its authorized arms."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    group_id: str = Field(min_length=1)
    experiment_ids: tuple[str, ...] = Field(min_length=1)
    source_run_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def validate_members(self) -> IndexRegistration:
        for experiment_id in self.experiment_ids:
            safe_id(experiment_id)
        if len(set(self.experiment_ids)) != len(self.experiment_ids):
            raise ValueError("index registration repeats an experiment")
        return self

    @property
    def digest(self) -> str:
        return digest_json(self.model_dump(mode="json"))


# Include unknown options by default. Adapters must additionally report the
# *effective* build identity (including environment defaults and model locks).
_QUERY_ONLY = frozenset(
    {
        "query_mode",
        "context_policy",
        "protected_text_tokens",
        "max_context_tokens",
        "max_entity_tokens",
        "max_relation_tokens",
        "generation",
        "generation_prompt",
        "generation_options",
        "retrieval_candidate_k",
        "final_context_k",
        "enable_rerank",
        "rerank_model",
        "ranking_strategy",
        "query_timeout_seconds",
    }
)


def _requested_inputs(config: dict[str, Any]) -> dict[str, Any]:
    inputs = {key: value for key, value in config.items() if key not in _QUERY_ONLY}
    if isinstance(inputs.get("model"), dict):
        inputs["model"] = {
            key: value
            for key, value in inputs["model"].items()
            if not key.startswith("query_")
        }
        if not inputs["model"]:
            del inputs["model"]
    return inputs


def index_build_config_digest(
    *,
    source_sha256: str,
    identity: WorkerIdentityV2,
    seed: int,
    adapter_config: dict[str, Any],
    build_inputs: dict[str, Any],
) -> str:
    """Bind requested and measured build inputs, including the round seed."""

    if not build_inputs:
        raise ValueError("snapshot requires measured index build inputs")
    return digest_json(
        {
            "source_sha256": source_sha256,
            "worker": identity.model_dump(mode="json"),
            "seed": seed,
            "requested": _requested_inputs(adapter_config),
            "measured": build_inputs,
        }
    )


def _index_files(root: Path, *, reject_cache: bool = False) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("index storage is absent or a symbolic link")
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("index snapshots require ordinary files and directories")
        relative = path.relative_to(root)
        if any("cache" in part.casefold() for part in relative.parts):
            if reject_cache:
                raise ValueError("a staged index must not contain cache files")
            continue
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise ValueError("index snapshot contains a hard link")
            files.append(relative)
    if not files:
        raise ValueError("cannot snapshot an empty index")
    return files


def index_artifact_digest(root: Path, *, reject_cache: bool = False) -> str:
    """Digest an ordered manifest of relative paths and exact file bytes."""

    manifest = []
    for relative in _index_files(root, reject_cache=reject_cache):
        with (root / relative).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest.append((relative.as_posix(), digest))
    return digest_json(manifest)


def _verify(root: Path, expected: str | None, *, reject_cache: bool = False) -> None:
    if index_artifact_digest(root, reject_cache=reject_cache) != expected:
        raise ValueError("index_artifact_digest differs from the pinned build")


def _publish_once(path: Path, payload: bytes) -> None:
    """Publish atomically without allowing a racing writer to replace a pin."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(payload)
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, path)


def _copy_verified(
    source: Path, destination: Path, digest: str | None, *, mounting: bool = False
) -> None:
    _verify(source, digest, reject_cache=mounting)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / "index"
        for relative in _index_files(source):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target, follow_symlinks=False)
        _verify(staging, digest, reject_cache=True)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("refusing to replace an existing index")
        staging.rename(destination)


def verify_staged_index(resolved_config: ResolvedAdapterConfigV2) -> None:
    """Worker check before starting a target against an isolated copy."""

    request = resolved_config.index_snapshot
    if request is None or request.preparation_mode != "snapshot_mount":
        raise ValueError("a pinned index mount is required")
    _verify(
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
            _requested_inputs(resolved_config.adapter_config)
        ),
        "build_seed": resolved_config.seed,
    }


class PreparedIndexStore:
    """Publish once. A registered round can only reuse its own source receipt."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def bind_run(
        self,
        registration: IndexRegistration,
        *,
        run_id: str,
        experiment_id: str,
        plan_digest: str,
        resume: bool,
        pending: bool = False,
    ) -> Path:
        """Check the original authorization before any recovery work starts."""

        if experiment_id not in registration.experiment_ids:
            raise ValueError("experiment is outside the index registration")
        directory = self.root / "checkpoints" / safe_id(run_id)
        binding = directory / "registration"
        digest = digest_json(
            {
                "registration": registration.digest,
                "plan": plan_digest,
                "experiment": experiment_id,
            }
        ).encode()
        # A managed process can disappear after binding but before starting
        # its first Worker. A pending Run may only continue the same scope.
        if not resume and not (pending and binding.exists()):
            _publish_once(binding, digest)
        elif binding.is_symlink() or not binding.is_file() or binding.read_bytes() != digest:
            raise ValueError("index registration changed during recovery")
        return directory

    def _source_lock(self, registration: IndexRegistration, repetition: int) -> Path:
        return (
            self.root
            / "checkpoints"
            / registration.source_run_id
            / f"source-receipt-{repetition}.digest"
        )

    def _pin_path(self, registration: IndexRegistration, repetition: int) -> Path:
        # Group IDs are never interpreted as paths. Re-registering additional
        # participants under an existing name cannot grant access to its pins.
        group = hashlib.sha256(registration.group_id.encode()).hexdigest()
        return self.root / "pins" / group / f"{repetition}.json"

    def _source_receipt(
        self, registration: IndexRegistration, repetition: int
    ) -> IngestionReceiptV2:
        pin = self._pin_path(registration, repetition)
        lock = self._source_lock(registration, repetition)
        if not pin.is_file() or pin.is_symlink():
            raise ValueError("original index build receipt is unavailable")
        receipt = IngestionReceiptV2.model_validate_json(pin.read_bytes())
        if (
            lock.is_symlink()
            or not lock.is_file()
            or lock.read_text() != receipt.receipt_digest
        ):
            raise ValueError(
                "original index receipt digest differs from the pinned build"
            )
        return receipt

    def artifact_path(self, receipt: IngestionReceiptV2) -> Path:
        key = receipt.details["snapshot_key"]
        if not receipt.index_artifact_digest:
            raise ValueError("index receipt lacks an artifact digest")
        return (
            self.root
            / "objects"
            / receipt.source_sha256
            / key["index_build_config_digest"].removeprefix("sha256:")
            / receipt.index_artifact_digest.removeprefix("sha256:")
        )

    def stage(
        self,
        registration: IndexRegistration,
        *,
        run_id: str,
        experiment_id: str,
        original: OriginalDocumentV2,
        config: ResolvedAdapterConfigV2,
        identity: WorkerIdentityV2,
        resume: bool = False,
    ) -> IndexSnapshotRequestV2:
        if experiment_id not in registration.experiment_ids:
            raise ValueError("experiment is outside the index registration")
        if config.adapter_config.get("connection_mode") == "direct_service":
            raise ValueError("external indexes cannot participate in snapshot reuse")
        pin = self._pin_path(registration, config.repetition)
        lock = self._source_lock(registration, config.repetition)
        scope = self.root / "registrations" / f"{pin.parent.name}.json"
        if run_id == registration.source_run_id and not resume and not scope.exists():
            _publish_once(scope, registration.model_dump_json().encode())
        if (
            not scope.is_file()
            or scope.is_symlink()
            or IndexRegistration.model_validate_json(scope.read_bytes()) != registration
        ):
            raise ValueError("index registration, source or group membership changed")
        common = {
            "registration_digest": registration.digest,
            "source_run_id": registration.source_run_id,
            "source_round": config.repetition,
        }
        if run_id == registration.source_run_id:
            # A worker's scratch directory can disappear entirely after a
            # crash. Only this controlled marker distinguishes an untouched
            # future round from a round that already attempted graph creation.
            intent = lock.with_suffix(".started")
            if (
                not intent.exists()
                and not pin.exists()
                and not lock.exists()
                and (not resume or config.repetition > 1)
            ):
                _publish_once(intent, registration.digest.encode())
                return IndexSnapshotRequestV2(preparation_mode="fresh_build", **common)
            if not resume:
                raise ValueError("registered index round already has a pinned build")

        receipt = self._source_receipt(registration, config.repetition)
        expected = {
            **common,
            "preparation_mode": "fresh_build",
            "worker_identity_digest": digest_json(identity.model_dump(mode="json")),
            "requested_build_digest": digest_json(
                _requested_inputs(config.adapter_config)
            ),
            "build_seed": config.seed,
        }
        if (
            receipt.document_id != original.document_id
            or receipt.source_sha256 != original.source_sha256
            or any(receipt.details.get(k) != v for k, v in expected.items())
        ):
            raise ValueError(
                "index registration, source, build configuration or target identity changed"
            )
        document = Path(config.source_dir) / original.source_path
        with document.open("rb") as stream:
            if (
                hashlib.file_digest(stream, "sha256").hexdigest()
                != receipt.source_sha256
            ):
                raise ValueError("staged source bytes differ from the index receipt")
        request = IndexSnapshotRequestV2(
            preparation_mode="snapshot_mount",
            **common,
            source_receipt_digest=receipt.receipt_digest,
            index_build_config_digest=receipt.details["index_build_config_digest"],
            index_artifact_digest=receipt.index_artifact_digest,
        )
        _copy_verified(
            self.artifact_path(receipt),
            Path(config.work_dir) / "storage",
            receipt.index_artifact_digest,
            mounting=True,
        )
        return request

    def verify_prepared(
        self,
        registration: IndexRegistration,
        *,
        config: ResolvedAdapterConfigV2,
        original: OriginalDocumentV2,
        identity: WorkerIdentityV2,
        prepared: PreparedSystemV2,
    ) -> None:
        """Check and pin the actual files before a Worker may issue any query."""

        request = config.index_snapshot
        if request is None or request.registration_digest != registration.digest:
            raise ValueError("absent or mismatched index registration")
        receipt = prepared.ingestion_receipt
        expected = {
            **request.model_dump(mode="json", exclude_none=True),
            "worker_identity_digest": digest_json(identity.model_dump(mode="json")),
            "requested_build_digest": digest_json(
                _requested_inputs(config.adapter_config)
            ),
            "build_seed": config.seed,
        }
        if (
            receipt.document_id != original.document_id
            or receipt.source_sha256 != original.source_sha256
            or any(receipt.details.get(k) != v for k, v in expected.items())
        ):
            raise ValueError("Worker did not verify the requested index snapshot")
        storage = Path(config.work_dir) / "storage"
        if request.preparation_mode == "snapshot_mount":
            source = self._source_receipt(registration, config.repetition)
            if (
                request.source_receipt_digest != source.receipt_digest
                or receipt.index_fingerprint != source.index_fingerprint
            ):
                raise ValueError("mounted index fingerprint or source receipt changed")
            _verify(storage, request.index_artifact_digest)
            return
        destination = self.artifact_path(receipt)
        if destination.exists():
            _verify(storage, receipt.index_artifact_digest)
            _verify(destination, receipt.index_artifact_digest, reject_cache=True)
        else:
            _copy_verified(storage, destination, receipt.index_artifact_digest)
        pin = self._pin_path(registration, config.repetition)
        _publish_once(pin, receipt.model_dump_json().encode())
        _publish_once(
            self._source_lock(registration, config.repetition),
            receipt.receipt_digest.encode(),
        )
