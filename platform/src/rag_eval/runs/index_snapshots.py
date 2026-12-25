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

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.contracts.canonical import digest_json
from rag_eval.contracts.index_snapshots import (
    index_files,
    requested_build_inputs,
    verify_index,
)
from rag_eval.contracts.native import (
    IndexSnapshotRequestV2,
    IngestionReceiptV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.wire import WorkerIdentityV2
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
    verify_index(source, digest, reject_cache=mounting)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / "index"
        for relative in index_files(source):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target, follow_symlinks=False)
        verify_index(staging, digest, reject_cache=True)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("refusing to replace an existing index")
        staging.rename(destination)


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
                requested_build_inputs(config.adapter_config)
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
                requested_build_inputs(config.adapter_config)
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
            verify_index(storage, request.index_artifact_digest)
            return
        destination = self.artifact_path(receipt)
        if destination.exists():
            verify_index(storage, receipt.index_artifact_digest)
            verify_index(destination, receipt.index_artifact_digest, reject_cache=True)
        else:
            _copy_verified(storage, destination, receipt.index_artifact_digest)
        pin = self._pin_path(registration, config.repetition)
        _publish_once(pin, receipt.model_dump_json().encode())
        _publish_once(
            self._source_lock(registration, config.repetition),
            receipt.receipt_digest.encode(),
        )
