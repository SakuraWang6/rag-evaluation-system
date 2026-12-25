"""Local, product-scoped storage for private document authoring."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import threading
import uuid
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

from pydantic import BaseModel

from rag_eval.authoring.canonical import CANONICALIZER_VERSION
from rag_eval.authoring.commit import WorkspaceCommit
from rag_eval.authoring.models import AuthoringDataset, AuthoringState, SourceManifest
from rag_eval.storage.atomic import (
    atomic_write_bytes,
    atomic_write_json,
    exclusive_writer,
)
from rag_eval.storage.ids import safe_id

ModelT = TypeVar("ModelT", bound=BaseModel)


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PARSER_IDENTITY = "rag-eval-authoring-ooxml/1"
# Keep source-manifest provenance and the executable canonicalizer in lockstep.
# This identity participates in the configuration digest and therefore must not
# be copied as a second, independently versioned string.
CANONICALIZER_IDENTITY = CANONICALIZER_VERSION
MAX_DOCX_BYTES = 128 * 1024 * 1024
MAX_DOCX_MEMBERS = 10_000
MAX_DOCX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
WORKSPACE_DIRECTORIES = (
    "source",
    "canonical",
    "analysis-jobs",
    "targets",
    "candidates",
    "reviews",
    "ledger",
    "diagnostics",
    "generation-jobs",
    "discovery-jobs",
    "quality-assessments",
    "quality-jobs",
)


class AuthoringStorageError(ValueError):
    """An invalid input or impossible workspace state."""


def authoring_configuration_digest() -> str:
    """Digest limits and identities that influence interpretation of a source."""

    payload = {
        "canonicalizer": CANONICALIZER_IDENTITY,
        "max_docx_bytes": MAX_DOCX_BYTES,
        "max_docx_members": MAX_DOCX_MEMBERS,
        "max_docx_uncompressed_bytes": MAX_DOCX_UNCOMPRESSED_BYTES,
        "parser": PARSER_IDENTITY,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def inspect_docx_package(payload: bytes) -> dict[str, Any]:
    """Validate the OOXML ZIP envelope without extracting user-controlled paths."""

    if not payload:
        raise AuthoringStorageError("uploaded DOCX is empty")
    if len(payload) > MAX_DOCX_BYTES:
        raise AuthoringStorageError("uploaded DOCX exceeds the 128 MiB limit")
    if not zipfile.is_zipfile(io.BytesIO(payload)):
        raise AuthoringStorageError("uploaded file is not a valid OOXML ZIP package")
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as package:
            infos = package.infolist()
            if len(infos) > MAX_DOCX_MEMBERS:
                raise AuthoringStorageError("DOCX contains too many ZIP members")
            names: list[str] = []
            total_uncompressed = 0
            for info in infos:
                name = info.filename
                normalized = PurePosixPath(name)
                if (
                    normalized.is_absolute()
                    or ".." in normalized.parts
                    or "\\" in name
                    or not name
                ):
                    raise AuthoringStorageError("DOCX contains an unsafe ZIP member path")
                if info.flag_bits & 0x1:
                    raise AuthoringStorageError("encrypted DOCX packages are not supported")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise AuthoringStorageError("DOCX expands beyond the 512 MiB safety limit")
                names.append(name)
            required = {"[Content_Types].xml", "word/document.xml"}
            missing = sorted(required.difference(names))
            if missing:
                raise AuthoringStorageError(
                    "OOXML package is missing required part(s): " + ", ".join(missing)
                )
            return {
                "member_count": len(infos),
                "uncompressed_bytes": total_uncompressed,
                "has_styles": "word/styles.xml" in names,
                "has_document_relationships": "word/_rels/document.xml.rels" in names,
                "parts": sorted(names),
            }
    except zipfile.BadZipFile as exc:
        raise AuthoringStorageError("uploaded file is not a readable OOXML ZIP package") from exc


class _Decision:
    """Keep pending writes and immutable reads local to one locked decision."""

    def __init__(self) -> None:
        self.writes: dict[Path, BaseModel] = {}
        self.directories: dict[Path, set[Path]] = {}
        self.immutable: dict[Path, BaseModel] = {}

    def stage(self, path: Path, value: BaseModel) -> None:
        self.writes[path] = value
        self.directories.setdefault(path.parent, set()).add(path)


class AuthoringWorkspaceStore:
    """Owns editable workspace files; it never reads or writes run inputs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._journals = root / ".pending"
        self._recover_publication: Callable[[str], None] | None = None
        for journal in self._journals.glob("*.json"):
            with self.mutation(journal.stem):
                pass

    def bind_publication_recovery(self, recover: Callable[[str], None]) -> None:
        """Resolve catalog/closure interruptions before admitting a new writer."""
        self._recover_publication = recover

    @contextmanager
    def mutation(self, dataset_id: str) -> Iterator[None]:
        """Complete any interrupted decision before admitting another writer."""
        key = safe_id(dataset_id)
        with exclusive_writer(self.root / ".locks" / f"{key}.sqlite"):
            journal = self._journals / f"{key}.json"
            if journal.is_file():
                WorkspaceCommit.model_validate_json(journal.read_bytes()).install(
                    self.workspace(key), journal
                )
            if self._recover_publication is not None:
                self._recover_publication(key)
            yield

    @contextmanager
    def decision(self, dataset_id: str) -> Iterator[None]:
        """Accumulate a synchronous decision in memory until validation passes."""
        with self.mutation(dataset_id):
            workspace = self.workspace(dataset_id)
            if self._decision is not None:
                raise RuntimeError("cannot nest authoring decisions")
            decision = _Decision()
            self._local.decision = decision
            try:
                yield
            finally:
                del self._local.decision
            if decision.writes:
                commit = WorkspaceCommit.prepare(workspace, decision.writes)
                journal = self._journals / f"{dataset_id}.json"
                atomic_write_json(journal, commit.model_dump(mode="json"))
                commit.install(workspace, journal)

    @property
    def _decision(self) -> _Decision | None:
        return getattr(self._local, "decision", None)

    def workspace(self, authoring_dataset_id: str) -> Path:
        identifier = safe_id(authoring_dataset_id)
        candidate = (self.root / identifier).resolve()
        if candidate.parent != self.root.resolve():
            raise AuthoringStorageError("invalid authoring dataset ID")
        return candidate

    def create(self, *, filename: str, payload: bytes) -> AuthoringDataset:
        self._validate_filename(filename)
        package_inventory = inspect_docx_package(payload)
        identifier = uuid.uuid4().hex
        workspace = self.workspace(identifier)
        workspace.mkdir()
        for directory in WORKSPACE_DIRECTORIES:
            (workspace / directory).mkdir()
        digest = hashlib.sha256(payload).hexdigest()
        now = datetime.now(UTC)
        source = SourceManifest(
            original_filename=filename,
            sha256=digest,
            size_bytes=len(payload),
            ingested_at=now,
            parser_identity=PARSER_IDENTITY,
            canonicalizer_identity=CANONICALIZER_IDENTITY,
            configuration_digest=authoring_configuration_digest(),
            package_inventory=package_inventory,
        )
        dataset = AuthoringDataset(
            authoring_dataset_id=identifier,
            state=AuthoringState.UPLOADED,
            created_at=now,
            updated_at=now,
            source=source,
        )
        try:
            atomic_write_bytes(workspace / "source" / "original.docx", payload)
            atomic_write_json(workspace / "source" / "manifest.json", source.model_dump(mode="json"))
            self.save(dataset)
        except Exception:
            shutil.rmtree(workspace, ignore_errors=True)
            raise
        return dataset

    def get(self, authoring_dataset_id: str) -> AuthoringDataset:
        path = self.workspace(authoring_dataset_id) / "authoring.json"
        if not path.is_file():
            raise FileNotFoundError(authoring_dataset_id)
        return AuthoringDataset.model_validate_json(path.read_text(encoding="utf-8"))

    def list(self) -> list[AuthoringDataset]:
        datasets: list[AuthoringDataset] = []
        for workspace in sorted(self.root.iterdir()):
            if workspace.is_dir() and (workspace / "authoring.json").is_file():
                datasets.append(
                    AuthoringDataset.model_validate_json(
                        (workspace / "authoring.json").read_text(encoding="utf-8")
                    )
                )
        return datasets

    def save(self, dataset: AuthoringDataset) -> AuthoringDataset:
        workspace = self.workspace(dataset.authoring_dataset_id)
        if not workspace.is_dir():
            raise FileNotFoundError(dataset.authoring_dataset_id)
        current = dataset.model_copy(update={"updated_at": datetime.now(UTC)})
        self.save_model(workspace / "authoring.json", current)
        return current

    def mark_formal_released(self, dataset_id: str, release_id: str) -> AuthoringDataset:
        current = self.get(dataset_id)
        if current.state in {AuthoringState.ARCHIVED, AuthoringState.DELETED}:
            raise AuthoringStorageError("an archived workspace cannot be published")
        if release_id in current.formal_release_ids and current.state == AuthoringState.FORMAL_RELEASED:
            return current
        return self.save(current.model_copy(update={
            "state": AuthoringState.FORMAL_RELEASED,
            "formal_release_ids": list(dict.fromkeys([*current.formal_release_ids, release_id])),
        }))

    def delete_archived(self, authoring_dataset_id: str) -> None:
        """Permanently remove one explicitly archived local workspace.

        This deliberately lives beside the filesystem operation so callers
        cannot accidentally bypass the archive gate.  Formal Dataset Releases
        and Bundles are stored elsewhere and are never touched here.
        """

        dataset = self.get(authoring_dataset_id)
        if dataset.state is not AuthoringState.ARCHIVED:
            raise AuthoringStorageError(
                "only an archived authoring dataset can be permanently deleted"
            )
        workspace = self.workspace(authoring_dataset_id)
        # `workspace()` has already resolved and constrained this target to one child.
        shutil.rmtree(workspace)

    def archive(self, authoring_dataset_id: str) -> AuthoringDataset:
        """Retain an authoring workspace while making it read-only in the UI.

        Archiving is deliberately a soft state transition.  Source, canonical
        records, candidates, and review history remain available for audit and
        can never be confused with a deleted workspace.
        """

        dataset = self.get(authoring_dataset_id)
        if dataset.state in {AuthoringState.ARCHIVED, AuthoringState.DELETED}:
            return dataset
        if dataset.state is AuthoringState.REGISTERED:
            raise AuthoringStorageError(
                "a registered authoring dataset cannot be archived; its formal release is immutable"
            )
        return self.save(
            dataset.model_copy(
                update={
                    "state": AuthoringState.ARCHIVED,
                    "archived_at": datetime.now(UTC),
                }
            )
        )

    def source_path(self, authoring_dataset_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "source" / "original.docx"

    def analysis_jobs_root(self, authoring_dataset_id: str) -> Path:
        root = self.workspace(authoring_dataset_id) / "analysis-jobs"
        # Workspaces created before analysis jobs were introduced are upgraded
        # lazily without rewriting their source or canonical artifacts.
        root.mkdir(exist_ok=True)
        return root

    def analysis_job_path(self, authoring_dataset_id: str, job_id: str) -> Path:
        return self.analysis_jobs_root(authoring_dataset_id) / f"{safe_id(job_id)}.json"

    def generation_jobs_root(self, authoring_dataset_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "generation-jobs"

    def generation_job_path(self, authoring_dataset_id: str, job_id: str) -> Path:
        return self.generation_jobs_root(authoring_dataset_id) / f"{safe_id(job_id)}.json"

    def discovery_jobs_root(self, authoring_dataset_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "discovery-jobs"

    def discovery_job_path(self, authoring_dataset_id: str, job_id: str) -> Path:
        return self.discovery_jobs_root(authoring_dataset_id) / f"{safe_id(job_id)}.json"

    def quality_assessments_root(self, authoring_dataset_id: str) -> Path:
        root = self.workspace(authoring_dataset_id) / "quality-assessments"
        root.mkdir(exist_ok=True)
        return root

    def quality_assessment_path(
        self, authoring_dataset_id: str, assessment_id: str
    ) -> Path:
        return self.quality_assessments_root(authoring_dataset_id) / f"{safe_id(assessment_id)}.json"

    def quality_jobs_root(self, authoring_dataset_id: str) -> Path:
        root = self.workspace(authoring_dataset_id) / "quality-jobs"
        root.mkdir(exist_ok=True)
        return root

    def quality_job_path(self, authoring_dataset_id: str, job_id: str) -> Path:
        return self.quality_jobs_root(authoring_dataset_id) / f"{safe_id(job_id)}.json"

    def canonical_path(self, authoring_dataset_id: str, name: str) -> Path:
        return self.workspace(authoring_dataset_id) / "canonical" / safe_id(name)

    def target_path(self, authoring_dataset_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "targets" / "targets.json"

    def candidate_path(self, authoring_dataset_id: str, candidate_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "candidates" / f"{safe_id(candidate_id)}.json"

    def representability_profile_path(
        self, authoring_dataset_id: str, profile_id: str
    ) -> Path:
        root = self.workspace(authoring_dataset_id) / "diagnostics" / "representability"
        root.mkdir(exist_ok=True)
        return root / f"{safe_id(profile_id)}.json"

    def review_path(self, authoring_dataset_id: str, review_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "reviews" / f"{safe_id(review_id)}.json"

    def approved_path(self, authoring_dataset_id: str, case_id: str) -> Path:
        return self.workspace(authoring_dataset_id) / "ledger" / "approved" / f"{safe_id(case_id)}.json"

    def exists(self, path: Path) -> bool:
        decision = self._decision
        return (decision is not None and path in decision.writes) or path.exists()

    def models(self, root: Path, model: type[ModelT]) -> Iterator[ModelT]:
        """Include validated, not-yet-installed revisions in an active decision."""
        paths = set(root.glob("*.json"))
        if decision := self._decision:
            paths.update(decision.directories.get(root, ()))
        for path in sorted(paths):
            yield self.load_model(path, model)

    def save_model(self, path: Path, value: BaseModel) -> None:
        workspace = self.workspace_from_path(path)
        if not workspace.is_dir():
            raise FileNotFoundError(workspace.name)
        if decision := self._decision:
            decision.stage(path, value)
        else:
            atomic_write_json(path, value.model_dump(mode="json"))

    def load_model(self, path: Path, model: type[ModelT]) -> ModelT:
        decision = self._decision
        if decision is not None:
            if path in decision.writes:
                return model.model_validate(decision.writes[path])
            cached = decision.immutable.get(path)
            if isinstance(cached, model):
                return cached
        if not path.is_file():
            raise FileNotFoundError(path.name)
        value = model.model_validate_json(path.read_text(encoding="utf-8"))
        if decision is not None and model.model_config.get("frozen"):
            decision.immutable[path] = value
        return value

    def workspace_from_path(self, path: Path) -> Path:
        """Return the direct workspace child that owns a known authoring path."""

        resolved = path.resolve()
        root = self.root.resolve()
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise AuthoringStorageError("path is outside authoring storage") from exc
        if len(relative.parts) < 2:
            raise AuthoringStorageError("path is not inside an authoring workspace")
        return root / relative.parts[0]

    @staticmethod
    def _validate_filename(filename: str) -> None:
        if not filename or Path(filename).name != filename:
            raise AuthoringStorageError("DOCX filename must not contain a path")
        if not filename.lower().endswith(".docx"):
            raise AuthoringStorageError("authoring upload must be one .docx file")
