"""Atomic visibility of a complete set of controlled suite plans."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.runs.plans import digest_json


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    suite_key: str
    revision: int = Field(ge=1)
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    deployment_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scorer_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    owner_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.@-]{1,128}$")
    seed: int = Field(ge=0, le=2**31 - 1)
    repetitions: int = Field(ge=1, le=2**31 - 1)


class Batch(PlanRequest):
    member_count: int = Field(gt=0)
    arm_codes: tuple[str, ...] = Field(min_length=1)

    @property
    def digest(self) -> str:
        return digest_json(self.model_dump(mode="json"))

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
    matrix_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @classmethod
    def from_plans(cls, batch: Batch, plans: dict[str, str]) -> Publication:
        payload = {"batch": batch.model_dump(mode="json"), "plans": plans}
        return cls(batch=batch, plans=plans, matrix_digest=digest_json(payload))

    @model_validator(mode="after")
    def complete(self) -> Publication:
        codes = self.batch.arm_codes
        prefix = self.batch.digest[7:]
        if (
            codes != tuple(sorted(set(codes)))
            or len(self.plans) != self.batch.member_count * len(codes)
            or any(
                not re.fullmatch(
                    r"sha256:[0-9a-f]{64}",
                    self.plans.get(f"mp-{prefix}-{i}-{code}", ""),
                )
                for i in range(self.batch.member_count)
                for code in codes
            )
            or self.matrix_digest
            != digest_json(self.model_dump(mode="json", exclude={"matrix_digest"}))
        ):
            raise ValueError("incomplete or changed frozen batch")
        return self


@dataclass(frozen=True)
class BoundPlan:
    batch: Batch
    ordinal: int
    code: str
    matrix_digest: str

    def metadata(self) -> dict:
        return {
            **self.batch.model_dump(
                mode="json",
                include={
                    "suite_key",
                    "revision",
                    "manifest_digest",
                    "deployment_digest",
                    "owner_id",
                },
            ),
            "batch_digest": self.matrix_digest,
            "plan_count": self.batch.member_count * len(self.batch.arm_codes),
            "arm_code": self.code,
        }


def binding(
    home: Path,
    experiment_id: str,
    plan_digest: str,
    scorer_digest: str,
    *,
    seed: int,
    repetitions: int,
) -> BoundPlan | None:
    match = re.fullmatch(r"mp-([0-9a-f]{64})-(\d+)-([A-Za-z0-9_]+)", experiment_id)
    if not match:
        return None
    key, ordinal, code = match.groups()
    path = _marker(home, key)
    if path.is_symlink():
        raise ValueError("invalid plan batch")
    publication = Publication.model_validate_json(path.read_bytes())
    batch = publication.batch
    if (
        batch.digest[7:] != key
        or publication.plans.get(experiment_id) != plan_digest
        or batch.scorer_digest != scorer_digest
        or batch.seed != seed
        or batch.repetitions != repetitions
    ):
        raise ValueError("plan differs from its frozen batch")
    return BoundPlan(batch, int(ordinal), code, publication.matrix_digest)
