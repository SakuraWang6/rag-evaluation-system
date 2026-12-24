"""Crash-safe immutable publication and scorer-free reading of Artifact 2.0."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from rag_eval.artifact_contract import canonical_artifact_bytes
from rag_eval.contracts.native import IngestionReceiptV2
from rag_eval.contracts.observation import (
    ObservationProfileIdentity,
    RuntimeProfileIdentity,
)
from rag_eval.runs.eligibility import build_artifact_summary, build_case_index
from rag_eval.runs.models import (
    ARTIFACT_V2_DIRECTORY,
    ARTIFACT_V2_MANIFEST,
    ArtifactCaseIndexV2,
    ArtifactCaseReferenceV2,
    ArtifactChecksumGraphV2,
    ArtifactMemberV2,
    BenchmarkIdentityV2,
    RunArtifactCaseV2,
    RunArtifactManifestV2,
    RunArtifactSummaryV2,
    case_artifact_path,
)
from rag_eval.storage.atomic import atomic_write_bytes


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _write_model(path: Path, model) -> str:
    payload = canonical_artifact_bytes(model)
    atomic_write_bytes(path, payload)
    return _sha256_bytes(payload)


def _directory_hashes(
    root: Path, read: Callable[[Path], bytes] = Path.read_bytes
) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise FileNotFoundError(root)
    hashes = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise OSError("Artifact members must not be symbolic links")
        if path.is_file():
            hashes[path.relative_to(root).as_posix()] = _sha256_bytes(read(path))
    return hashes


def _profile_identities(
    cases: tuple[RunArtifactCaseV2, ...],
) -> tuple[
    tuple[RuntimeProfileIdentity, ...],
    tuple[ObservationProfileIdentity, ...],
]:
    runtime_profiles: dict[tuple[str, str], RuntimeProfileIdentity] = {}
    observation_profiles: dict[str, ObservationProfileIdentity] = {}
    for case in cases:
        if case.adapter_result is None:
            continue
        runtime = case.adapter_result.trace.runtime_profile
        runtime_key = (runtime.profile_id, runtime.configuration_digest)
        previous_runtime = runtime_profiles.setdefault(runtime_key, runtime)
        if previous_runtime != runtime:
            raise ValueError(
                "Artifact cases conflict on a RAG runtime profile identity"
            )
        observation = case.adapter_result.trace.observation_profile
        previous_observation = observation_profiles.setdefault(
            observation.profile_digest, observation
        )
        if previous_observation != observation:
            raise ValueError(
                "Artifact cases conflict on an Adapter observation profile identity"
            )
    return (
        tuple(runtime_profiles[key] for key in sorted(runtime_profiles)),
        tuple(observation_profiles[key] for key in sorted(observation_profiles)),
    )


@dataclass(frozen=True, slots=True)
class ArtifactV2Verification:
    valid: bool
    missing: tuple[str, ...] = ()
    unexpected: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()
    invalid_models: tuple[str, ...] = ()


class ArtifactWriter:
    """Publish one immutable, self-contained Artifact 2.0 directory."""

    def __init__(self, run_directory: Path) -> None:
        self.run_directory = run_directory

    @property
    def destination(self) -> Path:
        return self.run_directory / ARTIFACT_V2_DIRECTORY

    def publish(
        self,
        *,
        run_id: str,
        experiment_id: str,
        benchmark_identity: BenchmarkIdentityV2,
        cases: tuple[RunArtifactCaseV2, ...],
        started_at: datetime,
        completed_at: datetime,
        ingestion_receipts: tuple[IngestionReceiptV2, ...] | None = None,
        adapter_field_digests: dict[str, str] | None = None,
        before_commit: Callable[[ArtifactV2Reader], None] | None = None,
        commit_guard: AbstractContextManager[None] | None = None,
    ) -> RunArtifactManifestV2:
        if not cases:
            raise ValueError("Artifact 2.0 requires at least one case execution")
        keys = [(item.case_id, item.repetition) for item in cases]
        if len(keys) != len(set(keys)):
            raise ValueError("Artifact 2.0 repeats a case execution")
        self.run_directory.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=".artifact-v2.", dir=self.run_directory)
        )
        try:
            manifest = self._stage(
                staging,
                run_id=run_id,
                experiment_id=experiment_id,
                benchmark_identity=benchmark_identity,
                cases=cases,
                started_at=started_at,
                completed_at=completed_at,
                ingestion_receipts=ingestion_receipts,
                adapter_field_digests=adapter_field_digests,
            )
            verification = ArtifactV2Reader(staging).verify()
            if not verification.valid:
                raise ValueError(
                    "staged Artifact 2.0 failed self-verification: "
                    f"{verification}"
                )
            if self.destination.exists():
                if _directory_hashes(self.destination) == _directory_hashes(staging):
                    return ArtifactV2Reader(self.destination).manifest()
                raise FileExistsError(
                    f"immutable Artifact 2.0 already exists: {self.destination}"
                )
            if before_commit is not None:
                before_commit(ArtifactV2Reader(staging))
            with commit_guard if commit_guard is not None else nullcontext():
                staging.replace(self.destination)
            return manifest
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def _stage(
        self,
        root: Path,
        *,
        run_id: str,
        experiment_id: str,
        benchmark_identity: BenchmarkIdentityV2,
        cases: tuple[RunArtifactCaseV2, ...],
        started_at: datetime,
        completed_at: datetime,
        ingestion_receipts: tuple[IngestionReceiptV2, ...] | None,
        adapter_field_digests: dict[str, str] | None,
    ) -> RunArtifactManifestV2:
        ordered = tuple(
            sorted(cases, key=lambda item: (item.repetition, item.case_id))
        )
        case_nodes: list[ArtifactMemberV2] = []
        case_references: list[ArtifactCaseReferenceV2] = []
        for case in ordered:
            relative = case_artifact_path(case.case_id, case.repetition)
            digest = _write_model(root / relative, case)
            member_id = f"case:{case.repetition}:{case.case_id}"
            case_nodes.append(
                ArtifactMemberV2(
                    member_id=member_id,
                    path=relative,
                    sha256=digest,
                )
            )
            case_references.append(
                ArtifactCaseReferenceV2(
                    case_id=case.case_id,
                    repetition=case.repetition,
                    path=relative,
                    sha256=digest,
                )
            )
        dependencies = tuple(item.member_id for item in case_nodes)
        index = build_case_index(ordered)
        summary = build_artifact_summary(ordered)
        index_digest = _write_model(root / "case-index.json", index)
        summary_digest = _write_model(root / "summary.json", summary)
        graph = ArtifactChecksumGraphV2.build(
            tuple(case_nodes)
            + (
                ArtifactMemberV2(
                    member_id="case-index",
                    path="case-index.json",
                    sha256=index_digest,
                    depends_on=dependencies,
                ),
                ArtifactMemberV2(
                    member_id="summary",
                    path="summary.json",
                    sha256=summary_digest,
                    depends_on=dependencies,
                ),
            )
        )
        runtime_profiles, observation_profiles = _profile_identities(ordered)
        manifest = RunArtifactManifestV2.build(
            run_id=run_id,
            experiment_id=experiment_id,
            benchmark_identity=benchmark_identity,
            runtime_profiles=runtime_profiles,
            observation_profiles=observation_profiles,
            ingestion_receipts=ingestion_receipts,
            adapter_field_digests=adapter_field_digests,
            cases=tuple(case_references),
            checksum_graph=graph,
            started_at=started_at,
            completed_at=completed_at,
        )
        _write_model(root / ARTIFACT_V2_MANIFEST, manifest)
        return manifest


class ArtifactV2Reader:
    """Read persisted v2 views without invoking runtime, mapping, or scoring."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _read(self, path: Path) -> bytes:
        if self.root.is_symlink() or path.is_symlink():
            raise OSError("Artifact members must not be symbolic links")
        return path.read_bytes()

    def _hashes(self) -> dict[str, str]:
        return _directory_hashes(self.root, self._read)

    def manifest(self) -> RunArtifactManifestV2:
        return RunArtifactManifestV2.model_validate_json(
            self._read(self.root / ARTIFACT_V2_MANIFEST)
        )

    def cases(self) -> tuple[RunArtifactCaseV2, ...]:
        manifest = self.manifest()
        return tuple(self._case_reference(item.path) for item in manifest.cases)

    def case(
        self, case_id: str, *, repetition: int = 1
    ) -> RunArtifactCaseV2:
        manifest = self.manifest()
        reference = next(
            (
                item
                for item in manifest.cases
                if item.case_id == case_id and item.repetition == repetition
            ),
            None,
        )
        if reference is None:
            raise FileNotFoundError(case_id)
        return self._case_reference(reference.path)

    def case_index(self) -> ArtifactCaseIndexV2:
        return ArtifactCaseIndexV2.model_validate_json(
            self._read(self.root / "case-index.json")
        )

    def summary(self) -> RunArtifactSummaryV2:
        return RunArtifactSummaryV2.model_validate_json(
            self._read(self.root / "summary.json")
        )

    def raw_case(self, case_id: str, *, repetition: int = 1) -> dict[str, object]:
        """Read one checksum-protected case without validating unrelated cases."""

        manifest = self.manifest()
        reference = next(
            (
                item
                for item in manifest.cases
                if item.case_id == case_id and item.repetition == repetition
            ),
            None,
        )
        if reference is None:
            raise FileNotFoundError(case_id)
        path = Path(reference.path)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("unsafe Artifact 2.0 case reference")
        payload = json.loads(self._read(self.root / path))
        if not isinstance(payload, dict):
            # Match the ValueError contract for malformed on-disk JSON.
            raise ValueError("Artifact 2.0 case is not an object")  # noqa: TRY004
        return payload

    def verify_integrity(self) -> ArtifactV2Verification:
        """Verify immutable member bytes without reparsing every large case.

        Full model and cross-member validation is the publication/completion
        gate. Presentation reads can safely use the manifest bound into the
        completed RunRecord plus this checksum pass: any changed member is
        rejected, while a changed manifest no longer matches the RunRecord's
        frozen artifact digest.
        """

        try:
            manifest = self.manifest()
        except (OSError, ValueError, ValidationError, json.JSONDecodeError):
            return ArtifactV2Verification(
                valid=False,
                missing=(ARTIFACT_V2_MANIFEST,)
                if not (self.root / ARTIFACT_V2_MANIFEST).is_file()
                else (),
                invalid_models=(ARTIFACT_V2_MANIFEST,),
            )
        expected = {
            item.path: item.sha256 for item in manifest.checksum_graph.nodes
        }
        try:
            actual_all = self._hashes()
        except OSError:
            return ArtifactV2Verification(valid=False, missing=tuple(sorted(expected)))
        actual = {
            path: digest
            for path, digest in actual_all.items()
            if path != ARTIFACT_V2_MANIFEST
        }
        missing = tuple(sorted(set(expected) - set(actual)))
        unexpected = tuple(sorted(set(actual) - set(expected)))
        mismatched = tuple(
            sorted(
                path
                for path in set(expected).intersection(actual)
                if expected[path] != actual[path]
            )
        )
        return ArtifactV2Verification(
            valid=not missing and not unexpected and not mismatched,
            missing=missing,
            unexpected=unexpected,
            mismatched=mismatched,
        )

    def verify(self) -> ArtifactV2Verification:
        return ArtifactReadSnapshot(self.root).verify()

    def _case_reference(self, relative: str) -> RunArtifactCaseV2:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("unsafe Artifact 2.0 case reference")
        return RunArtifactCaseV2.model_validate_json(self._read(self.root / path))


class ArtifactReadSnapshot(ArtifactV2Reader):
    """Reuse verified bytes only inside one presentation request.

    Large Runs can exceed the buffer. Any later reread must still match the
    checksum observed in the same request. Nothing survives into the next read.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._remaining = 4 * 1024 * 1024
        self._payloads: dict[Path, bytes] = {}
        self._digests: dict[str, str] | None = None
        self._manifest: RunArtifactManifestV2 | None = None
        self._cases: tuple[RunArtifactCaseV2, ...] | None = None

    def _read(self, path: Path) -> bytes:
        if path in self._payloads:
            return self._payloads[path]
        payload = super()._read(path)
        if self._digests is not None:
            relative = path.relative_to(self.root).as_posix()
            if self._digests.get(relative) != _sha256_bytes(payload):
                raise ValueError("Artifact member changed during presentation")
        if len(payload) <= self._remaining:
            self._payloads[path] = payload
            self._remaining -= len(payload)
        return payload

    def _hashes(self) -> dict[str, str]:
        if self._digests is None:
            self._digests = super()._hashes()
        return self._digests

    def manifest(self) -> RunArtifactManifestV2:
        if self._manifest is None:
            self._manifest = super().manifest()
        return self._manifest

    def cases(self) -> tuple[RunArtifactCaseV2, ...]:
        return self._cases if self._cases is not None else super().cases()

    def verify(self) -> ArtifactV2Verification:
        integrity = self.verify_integrity()
        if not integrity.valid:
            return integrity
        manifest = self.manifest()
        invalid: set[str] = set()
        cases = []
        snapshots = {}
        for reference in manifest.cases:
            try:
                case = self._case_reference(reference.path)
            except (OSError, ValueError):
                invalid.add(reference.path)
                continue
            cases.append(case)
            snapshot = case.benchmark_case
            if snapshots.setdefault(case.case_id, snapshot) != snapshot:
                invalid.add(ARTIFACT_V2_MANIFEST)
            if snapshot.gold.source_identity != manifest.benchmark_identity.source_identity:
                invalid.add(reference.path)
        if set(snapshots) != {item.case_id for item in manifest.cases}:
            invalid.add(ARTIFACT_V2_MANIFEST)
        loaded = tuple(cases)
        try:
            runtime, observation = _profile_identities(loaded)
            if runtime != manifest.runtime_profiles or observation != manifest.observation_profiles:
                invalid.add(ARTIFACT_V2_MANIFEST)
            if self.summary() != build_artifact_summary(loaded):
                invalid.add("summary.json")
            if self.case_index() != build_case_index(loaded):
                invalid.add("case-index.json")
        except (OSError, ValueError):
            invalid.update(("summary.json", "case-index.json"))
        if not invalid:
            self._cases = loaded
        return ArtifactV2Verification(valid=not invalid, invalid_models=tuple(sorted(invalid)))


__all__ = [
    "ArtifactV2Reader",
    "ArtifactV2Verification",
    "ArtifactWriter",
]
