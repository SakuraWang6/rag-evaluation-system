"""Roll forward a validated authoring decision after an interrupted file replace."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from rag_eval.storage.atomic import atomic_write_json


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    previous: str | None
    value: dict[str, Any]


class WorkspaceCommit(BaseModel):
    """The journal is the decision point. Only a dataset writer may install it."""

    model_config = ConfigDict(extra="forbid")
    changes: dict[str, _Change]

    @classmethod
    def prepare(cls, workspace: Path, writes: dict[Path, BaseModel]) -> WorkspaceCommit:
        return cls(
            changes={
                path.relative_to(workspace).as_posix(): _Change(
                    previous=_digest(path), value=model.model_dump(mode="json")
                )
                for path, model in writes.items()
            }
        )

    def install(self, workspace: Path, journal: Path) -> None:
        # Check every preimage before replacing anything. A replay may see an
        # already installed prefix but must never overwrite unrelated changes.
        pending = {}
        for name, change in self.changes.items():
            path = workspace / name
            if (
                Path(name).is_absolute()
                or not path.is_relative_to(workspace)
                or path.resolve() != path
                or path.suffix != ".json"
            ):
                raise ValueError("invalid authoring journal path")
            if _digest(path) == change.previous:
                pending[path] = change.value
            elif not path.is_file() or json.loads(path.read_bytes()) != change.value:
                raise ValueError("interrupted decision conflicts with a workspace file")
        for path, value in pending.items():
            atomic_write_json(path, value)
        journal.unlink()
