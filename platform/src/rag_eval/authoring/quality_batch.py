"""A semantic review may commit only against its original working set."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rag_eval.authoring.ledger import CaseRevision, CurrentGold
from rag_eval.authoring.models import (
    AuthoringDataset,
    BenchmarkTargetCandidate,
    QuestionCandidate,
)


def _identity(path: Path) -> tuple[int, ...]:
    state = path.stat()
    return (
        state.st_dev,
        state.st_ino,
        state.st_size,
        state.st_mtime_ns,
        state.st_ctime_ns,
    )


def _inputs(workspace: Path) -> Iterator[Path]:
    yield workspace / "authoring.json"
    yield workspace / "targets/targets.json"
    for name in ("candidates", "ledger/supersessions", "canonical"):
        root = workspace / name
        yield root
        yield from (
            path
            for path in root.rglob("*")
            if path.is_dir() or path.suffix in {".json", ".jsonl"}
        )
    for name in ("ledger/cases", "ledger/gold"):
        root = workspace / name
        yield root
        for entity in root.iterdir():
            if entity.is_dir():
                yield entity
                latest = max(entity.glob("*.json"), default=None)
                if latest is not None:
                    yield latest


@dataclass(frozen=True)
class QualityInputVersions:
    """Capture once under the dataset writer. Recheck without walking history.

    Revisions are append-only. Their directories detect new members and
    successor revisions. The current files also detect in-place changes.
    Quality results and job progress are outputs and cannot invalidate peers.
    """

    entries: tuple[tuple[Path, tuple[int, ...]], ...]

    @classmethod
    def capture(cls, workspace: Path) -> QualityInputVersions:
        return cls(tuple((path, _identity(path)) for path in _inputs(workspace)))

    def current(self) -> bool:
        try:
            return all(_identity(path) == identity for path, identity in self.entries)
        except FileNotFoundError:
            return False


class EvidenceRelations:
    """Keep only the bidirectional edges used to find alternative evidence."""

    def __init__(self, rows: Iterable[dict[str, Any]] = ()):
        self._edges: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("expected a canonical relation object")
            source = str(row.get("source_object_id") or "")
            target = str(row.get("target_object_id") or "")
            kind = str(row.get("relation_type") or "unknown")
            self._edges[source].append((target, kind))
            self._edges[target].append((source, kind))

    def neighbours(self, registered: set[str]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = defaultdict(set)
        for source in registered:
            for target, kind in self._edges.get(source, ()):
                if target not in registered:
                    result[target].add(kind)
        return result


@dataclass(frozen=True)
class QualityIndex:
    """Revision bindings for one assessment request or one job."""

    candidates: Mapping[str, QuestionCandidate]
    cases: Mapping[str, CaseRevision]
    gold: CurrentGold
    targets: Mapping[str, BenchmarkTargetCandidate]


@dataclass(frozen=True)
class QualityBatch:
    """One job's read-only inputs. Do not share them across jobs or retries."""

    dataset: AuthoringDataset
    versions: QualityInputVersions
    index: QualityIndex
    records: Mapping[str, dict[str, Any]]
    relations: EvidenceRelations
    peers: tuple[dict[str, Any], ...]
