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

    def row(self) -> tuple[str, str, str | None]:
        return (
            self.identifier,
            self.time.astimezone(UTC).isoformat(timespec="microseconds"),
            self.active_state,
        )


class HistoryIndex:
    """Keep only lookup keys under the record store's writer reservation.

    The dirty marker survives a process exit between atomic JSON installation
    and index commit. A cold or externally replaced directory also rebuilds
    from the original files. Never use index rows as displayed records.
    """

    def __init__(
        self, root: Path, entries: Callable[[], Iterable[HistoryEntry]]
    ) -> None:
        self.root = root
        self.entries = entries
        self.directory = root / ".history"
        self.dirty = self.directory / "dirty"

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        self.directory.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.directory / "positions.sqlite3")) as db:
            db.execute("CREATE TABLE IF NOT EXISTS generation (stamp INTEGER)")
            last = db.execute("SELECT stamp FROM generation").fetchone()
            if last != (self.root.stat().st_ctime_ns,) or self.dirty.exists():
                with db:
                    db.execute("DROP TABLE IF EXISTS positions")
                    db.execute(
                        "CREATE TABLE positions (id TEXT PRIMARY KEY, stamp TEXT NOT NULL, active_state TEXT)"
                    )
                    db.execute(
                        "CREATE INDEX current_records ON positions (active_state, stamp, id) WHERE active_state IS NOT NULL"
                    )
                    db.execute("CREATE INDEX chronology ON positions (stamp, id)")
                    db.executemany(
                        "INSERT INTO positions VALUES (?,?,?)",
                        (entry.row() for entry in self.entries()),
                    )
                    self._record_generation(db)
                self.dirty.unlink(missing_ok=True)
            yield db

    def _record_generation(self, db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM generation")
        db.execute("INSERT INTO generation VALUES (?)", (self.root.stat().st_ctime_ns,))

    @contextmanager
    def publishing(self, entry: HistoryEntry) -> Iterator[None]:
        with self._open() as db:
            self.dirty.touch()
            yield
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO positions VALUES (?,?,?)", entry.row()
                )
                self._record_generation(db)
            self.dirty.unlink()

    def active_ids(self) -> list[str]:
        with self._open() as db:
            rows = db.execute(
                "SELECT id FROM positions WHERE active_state IS NOT NULL ORDER BY stamp DESC, id DESC"
            )
            return [row[0] for row in rows]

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
