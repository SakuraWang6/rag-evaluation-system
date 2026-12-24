"""Detect partial custody restores before opening a family registry for use.

The checkpoint contains only a generation token. SQLite commits it with
the registry in one attached-database transaction. Neither file can be
silently re-created from a remaining import, plan or development copy.
"""

from __future__ import annotations

import sqlite3
import stat
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from rag_eval.datasets.formal import DatasetRelease, FormalDatasetReleaseService
from rag_eval.managed.bindings import Batch
from rag_eval.storage.layout import PlatformPaths

_COLUMNS = (
    "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL)"
)
CHECKPOINT_SCHEMA = f"CREATE TABLE registry_checkpoint{_COLUMNS};"
_RECONCILE = (
    "missing or mismatched suite registry checkpoint; restore the verified "
    "registry and reconcile contact, pool and access history before use"
)


def checkpoint_path(paths: PlatformPaths) -> Path:
    return paths.product / "curation-checkpoint.sqlite3"


def has_history(paths: PlatformPaths) -> bool:
    """Recognize custody even if the entire private registry directory is lost."""
    marker = checkpoint_path(paths)
    return (
        marker.is_symlink()
        or marker.exists()
        or (paths.product / "curation" / "releases" / "public-imports").exists()
        or (paths.formal_dataset_releases / "public-imports").exists()
        or any((paths.home / "managed" / "plan-batches").glob("*.json"))
        or any((paths.product / "curation" / "workspaces").glob("*"))
        or any(paths.authoring_datasets.glob("qasper-*"))
        or any(paths.authoring_datasets.glob("tatqa-*"))
    )


def is_projection(formal: FormalDatasetReleaseService | None, release_id: str) -> bool:
    if formal is None:
        return False
    try:
        return formal.releases.get(release_id).quality_profile == "public_projection"
    except FileNotFoundError:
        return False


def install(db: sqlite3.Connection) -> None:
    db.execute(f"CREATE TABLE custody.registry_checkpoint{_COLUMNS}")
    advance(db)


def advance(db: sqlite3.Connection, previous_changes: int | None = None) -> None:
    if db.total_changes == previous_changes:
        return
    token = uuid4().hex
    for schema in ("main", "custody"):
        db.execute(
            f"INSERT OR REPLACE INTO {schema}.registry_checkpoint VALUES(1,?)",
            (token,),
        )


class _PublishedSuite(BaseModel):
    # The binding layer checks the full matrix on use. Only the small batch
    # header is needed to detect a registry predating an existing publication.
    batch: Batch


def _identity(marker: Path) -> tuple[int, ...]:
    entry = marker.lstat()
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError(_RECONCILE)
    return (
        entry.st_dev,
        entry.st_ino,
        entry.st_size,
        entry.st_mtime_ns,
        entry.st_ctime_ns,
    )


@lru_cache(maxsize=512)
def _published_pin(marker: Path, identity: tuple[int, ...]) -> tuple[str, int, str]:
    """Cache only an immutable reference. Never cache a registry decision."""
    batch = _PublishedSuite.model_validate_json(marker.read_bytes()).batch
    if marker.name != batch.digest[7:] + ".json" or _identity(marker) != identity:
        raise ValueError(_RECONCILE)
    return batch.suite_key, batch.revision, batch.manifest_digest


def _check_batches(db: sqlite3.Connection, paths: PlatformPaths) -> None:
    directory = paths.home / "managed" / "plan-batches"
    if directory.is_symlink():
        raise ValueError(_RECONCILE)
    if not directory.exists():
        return
    for marker in directory.iterdir():
        # Only atomic publication of the final name commits a batch.
        if marker.suffix != ".json":
            continue
        pin = _published_pin(marker, _identity(marker))
        if not db.execute(
            "SELECT 1 FROM benchmark_suites "
            "WHERE suite_key=? AND revision=? AND manifest_digest=?",
            pin,
        ).fetchone():
            raise ValueError(_RECONCILE)


@lru_cache(maxsize=4096)
def _projection_pin(marker: Path, identity: tuple[int, ...]) -> tuple[str, str] | None:
    release = DatasetRelease.model_validate_json(marker.read_bytes())
    if _identity(marker) != identity:
        raise ValueError(_RECONCILE)
    if (
        release.quality_profile == "public_projection"
        and release.release_id == marker.stem
    ):
        return release.release_id, release.release_digest
    return None


def _check_development_copies(db: sqlite3.Connection, paths: PlatformPaths) -> None:
    # A draft in the curator's private store proves no publication. Only
    # matching immutable pins in both catalogs identify a development copy.
    private = paths.product / "curation" / "releases"
    if not private.is_dir():
        return
    published = set()
    for copy in paths.formal_dataset_releases.glob("dataset-release-*.json"):
        source = private / copy.name
        if source.exists():
            pin = _projection_pin(copy, _identity(copy))
            if pin and pin == _projection_pin(source, _identity(source)):
                published.add(pin)
    if published and not published.issubset(
        db.execute(
            """SELECT m.release_id, m.release_digest FROM suite_members AS m
            JOIN benchmark_suites AS b USING(manifest_digest)
            JOIN document_families AS f USING(family_key)
            WHERE b.split='dev' AND f.split='dev'"""
        )
    ):
        raise ValueError(_RECONCILE)


def _check_publications(db: sqlite3.Connection, paths: PlatformPaths) -> None:
    # A matched pair of SQLite files can still be from another home or from
    # before a known publication. Check on every open, before any import can
    # re-create that suite. A complete rollback still requires external audit.
    try:
        _check_batches(db, paths)
        _check_development_copies(db, paths)
    except (OSError, OverflowError, ValueError, sqlite3.DatabaseError) as exc:
        raise ValueError(_RECONCILE) from exc


def connect(
    path: Path, checkpoint: Path, *, paths: PlatformPaths, initialize: bool
) -> sqlite3.Connection:
    """Open existing files without sqlite3's default create-if-missing behavior."""
    for file in (path, checkpoint):
        if file.is_symlink() or (not initialize and not file.is_file()):
            raise ValueError(_RECONCILE)
    mode = "?mode=rwc" if initialize else "?mode=rw"
    db = sqlite3.connect(path.absolute().as_uri() + mode, timeout=60, uri=True)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute(
            "ATTACH DATABASE ? AS custody", (checkpoint.absolute().as_uri() + mode,)
        )
        if not initialize:
            check_generation(db)
            _check_publications(db, paths)
        return db
    except BaseException:
        db.close()
        raise


def check_generation(db: sqlite3.Connection) -> None:
    try:
        matched = db.execute("""
            SELECT 1 FROM main.registry_checkpoint AS m
            JOIN custody.registry_checkpoint AS c USING(singleton, generation)
            WHERE m.singleton=1
        """).fetchone()
    except sqlite3.DatabaseError as exc:
        raise ValueError(_RECONCILE) from exc
    if matched is None:
        raise ValueError(_RECONCILE)
