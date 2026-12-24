"""Detect partial custody restores before opening a family registry for use.

The checkpoint contains only a generation token. SQLite commits it with
the registry in one attached-database transaction. Neither file can be
silently re-created from a remaining import, plan or development copy.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from rag_eval.storage.layout import PlatformPaths

if TYPE_CHECKING:
    from rag_eval.datasets.formal import FormalDatasetReleaseService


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


def connect(path: Path, checkpoint: Path, *, initialize: bool) -> sqlite3.Connection:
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
