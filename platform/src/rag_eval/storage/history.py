"""Rebuildable positions for local history. JSON records remain authoritative."""

from __future__ import annotations

import base64
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from rag_eval.storage.ids import safe_id


def _cursor_position(cursor: str) -> tuple[str, str]:
    try:
        decoded = base64.b64decode(cursor, altchars=b"-_", validate=True).decode(
            "ascii"
        )
        stamp, identifier = decoded.split("|")
        if datetime.fromisoformat(stamp).tzinfo != UTC:
            raise ValueError("expected UTC")
        return stamp, safe_id(identifier)
    except ValueError as exc:
        raise ValueError("invalid history cursor") from exc


@dataclass(frozen=True)
class HistoryEntry:
    identifier: str
    time: datetime
    active_state: str | None = None
    experiment_id: str | None = None

    def row(self) -> tuple[str, str, str | None, str | None]:
        return (
            self.identifier,
            self.time.astimezone(UTC).isoformat(timespec="microseconds"),
            self.active_state,
            self.experiment_id,
        )


class HistoryIndex:
    """Keep only lookup keys under the record store's writer reservation.

    Only mark a generation ready after both the JSON and its index commit.
    A missing marker, an atomic file replacement, or an out-of-band index
    change invalidates even negative lookups. Rows never supply display data.
    """

    def __init__(
        self, root: Path, entries: Callable[[], Iterable[HistoryEntry]]
    ) -> None:
        self.root = root
        self.entries = entries
        self.directory = root / ".history"
        self.database = self.directory / "positions.sqlite3"

    def _generation(self) -> Path:
        stamp = self.database.stat()
        return self.directory / (
            f"positions-v2-{self.root.stat().st_ctime_ns}-{stamp.st_ino}-{stamp.st_ctime_ns}.ready"
        )

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(exist_ok=True)
        if not self.database.is_file() or not self._generation().is_file():
            self._rebuild()
        with closing(sqlite3.connect(self.database)) as db:
            yield db

    def _rebuild(self) -> None:
        for marker in self.directory.glob("positions-v2-*.ready"):
            marker.unlink()
        # A crash may leave SQLite journals alongside a damaged derived file.
        for suffix in ("", "-journal", "-wal", "-shm"):
            self.directory.joinpath(self.database.name + suffix).unlink(missing_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE positions (id TEXT PRIMARY KEY, stamp TEXT NOT NULL, "
                "active_state TEXT, experiment_id TEXT)"
            )
            db.execute(
                "CREATE INDEX current_records ON positions (active_state, stamp, id) "
                "WHERE active_state IS NOT NULL"
            )
            db.execute(
                "CREATE INDEX active_experiments ON positions (experiment_id, stamp, id) "
                "WHERE active_state IS NOT NULL"
            )
            db.execute("CREATE INDEX chronology ON positions (stamp, id)")
            db.executemany(
                "INSERT INTO positions VALUES (?,?,?,?)",
                (entry.row() for entry in self.entries()),
            )
        self._generation().touch()

    @contextmanager
    def publishing(self, entry: HistoryEntry) -> Iterator[None]:
        with self._open() as db:
            self._generation().unlink()
            yield
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO positions VALUES (?,?,?,?)", entry.row()
                )
            self._generation().touch()

    def active_ids(self, *states: str) -> list[str]:
        predicate = "active_state IS NOT NULL"
        if states:
            parameters = ",".join("?" for _ in states)
            predicate = f"active_state IN ({parameters})"
        with self._open() as db:
            rows = db.execute(
                f"SELECT id FROM positions WHERE {predicate} ORDER BY stamp DESC, id DESC",
                states,
            )
            return [row[0] for row in rows]

    def active_for_experiment(self, experiment_id: str) -> str | None:
        with self._open() as db:
            row = db.execute(
                "SELECT id FROM positions WHERE experiment_id = ? AND active_state IS NOT NULL "
                "ORDER BY stamp DESC, id DESC LIMIT 1",
                (experiment_id,),
            ).fetchone()
            return row[0] if row else None

    def page_ids(self, cursor: str | None, limit: int) -> tuple[list[str], str | None]:
        bounds = _cursor_position(cursor) if cursor is not None else ()
        predicate = "WHERE (stamp, id) < (?, ?)" if bounds else ""
        with self._open() as db:
            rows = db.execute(
                f"SELECT stamp, id FROM positions {predicate} ORDER BY stamp DESC, id DESC LIMIT ?",
                (*bounds, limit + 1),
            ).fetchall()
        next_cursor = None
        if len(rows) > limit:
            last = "|".join(rows[limit - 1]).encode("ascii")
            next_cursor = base64.urlsafe_b64encode(last).decode("ascii")
        return [identifier for _, identifier in rows[:limit]], next_cursor

    def oldest(self, state: str) -> str | None:
        with self._open() as db:
            row = db.execute(
                "SELECT id FROM positions WHERE active_state = ? ORDER BY stamp, id LIMIT 1",
                (state,),
            ).fetchone()
            return row[0] if row else None
