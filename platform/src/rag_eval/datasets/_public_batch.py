"""Prepare a private import, then publish its ledger before any catalog entry."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from rag_eval.authoring.storage import AuthoringWorkspaceStore
from rag_eval.datasets.formal import FormalDatasetError, FormalDatasetReleaseService


@contextmanager
def staged_import(
    target: FormalDatasetReleaseService,
) -> Iterator[FormalDatasetReleaseService]:
    """Run actual validation and freeze against empty, private sibling stores.

    Each staging directory is on the filesystem of its destination, so a
    document workspace and each immutable file can be installed by rename.
    No writer lock is held during conversion or validation.
    """
    root = target.releases.root
    with (
        TemporaryDirectory(dir=root, prefix=".import-") as releases,
        TemporaryDirectory(
            dir=target.authoring_store.root, prefix=".import-"
        ) as workspaces,
    ):
        staged = FormalDatasetReleaseService(
            authoring_store=AuthoringWorkspaceStore(Path(workspaces)),
            release_root=Path(releases),
        )
        yield staged
        with publication_lock(target):
            _publish(staged, target)


@contextmanager
def publication_lock(target: FormalDatasetReleaseService) -> Iterator[None]:
    """Serialize destination checks and installs across independent CLIs."""
    path = target.releases.root / ".public-import.lock"
    with (
        target.authoring_store.mutation_lock,
        closing(sqlite3.connect(path, timeout=30)) as lock,
        lock,
    ):
        lock.execute("BEGIN IMMEDIATE")
        yield


def _publish(
    staged: FormalDatasetReleaseService, target: FormalDatasetReleaseService
) -> None:
    root = target.releases.root
    staged_root = staged.releases.root
    workspaces = []
    markers = []
    catalog = {
        (r.dataset_id, r.release_version): r
        for r in target.releases.list(include_removed=True)
    }
    for release in staged.releases.list():
        existing = catalog.get((release.dataset_id, release.release_version))
        marker = f"{release.release_id}.json"
        if existing is not None:
            # created_at records publication time, outside the immutable pin.
            if existing.release_digest != release.release_digest:
                raise FormalDatasetError("release version is immutable")
            target.resolve_native_benchmark(existing.release_id)
        elif (root / marker).exists() or target.releases.is_removed(release.release_id):
            raise FormalDatasetError("conflicting or removed public Release")
        else:
            markers.append((staged_root / marker, root / marker))
        destination = target.authoring_store.workspace(release.dataset_id)
        if destination.exists():
            dataset = target.authoring_store.get(release.dataset_id)
            if release.release_id not in dataset.formal_release_ids:
                raise FormalDatasetError("public Authoring workspace identity conflict")
        else:
            workspaces.append(
                (staged.authoring_store.workspace(release.dataset_id), destination)
            )

    snapshots = []
    ledgers = []
    # The read models are derived directories, one per immutable Release.
    # Keep the original on replay, including its publication timestamp.
    for source in sorted(staged_root.glob("read-models/*")):
        destination = root / "read-models" / source.name
        if destination.parent.is_symlink() or destination.is_symlink():
            raise FormalDatasetError("unsafe public read model destination")
        if not destination.exists():
            snapshots.append((source, destination))

    for source in sorted(staged_root.rglob("*")):
        if not source.is_file() or source.parent == staged_root:
            continue
        if source.is_relative_to(staged_root / "read-models"):
            continue
        relative = source.relative_to(staged_root)
        destination = root / relative
        if destination.is_symlink() or not destination.parent.resolve().is_relative_to(
            root.resolve()
        ):
            raise FormalDatasetError("unsafe public import destination")
        if destination.exists():
            if destination.read_bytes() != source.read_bytes():
                raise FormalDatasetError(
                    "immutable public import file differs from its pinned bytes"
                )
            continue
        if relative.parent == Path("public-imports"):
            ledgers.append((source, destination))
        else:
            snapshots.append((source, destination))

    # All snapshots are in place before the ledger, which precedes every
    # new catalog entry. Undo only this writer's renames in reverse order.
    with ExitStack() as undo:
        for source, destination in (*snapshots, *workspaces, *ledgers, *markers):
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_symlink() or destination.exists():
                raise FormalDatasetError("public import destination changed")
            source.rename(destination)
            undo.callback(destination.rename, source)
        undo.pop_all()
