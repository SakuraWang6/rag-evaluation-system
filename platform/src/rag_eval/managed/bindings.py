"""Atomic visibility of a complete set of controlled suite plans."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.runs.plans import digest_json


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    suite_key: str
    revision: int = Field(ge=1)
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    deployment_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scorer_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    owner_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.@-]{1,128}$")
    seed: int = Field(ge=0, le=2**31 - 1)
    repetitions: int = Field(ge=1, le=2**31 - 1)

    @property
    def digest(self) -> str:
        fields = self.model_dump(mode="json")
        if self.scorer_digest is None:
            # Pre-upgrade markers omitted this key but included a null owner.
            fields.pop("scorer_digest")
        return digest_json(fields)

    def experiment_id(self, ordinal: int, code: str) -> str:
        return f"mp-{self.digest[7:]}-{ordinal}-{code}"

    def path(self, home: Path) -> Path:
        return _marker(home, self.digest[7:])


def _marker(home: Path, key: str) -> Path:
    return home / "managed/plan-batches" / f"{key}.json"


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    batch: Batch
    plans: dict[str, str] = Field(min_length=1)


def binding(
    home: Path, experiment_id: str, plan_digest: str, scorer_digest: str
) -> dict | None:
    match = re.fullmatch(r"mp-([0-9a-f]{64})-(\d+)-([A-Za-z0-9_]+)", experiment_id)
    if not match:
        return None
    key, _, code = match.groups()
    path = _marker(home, key)
    if path.is_symlink():
        raise ValueError("invalid plan batch")
    publication = Publication.model_validate_json(path.read_bytes())
    batch = publication.batch
    if (
        batch.digest[7:] != key
        or publication.plans.get(experiment_id) != plan_digest
        or batch.scorer_digest not in (None, scorer_digest)
    ):
        raise ValueError("plan differs from its frozen batch")
    return {
        **batch.model_dump(
            mode="json", exclude={"seed", "repetitions", "scorer_digest"}
        ),
        "batch_digest": batch.digest,
        "arm_code": code,
    }
