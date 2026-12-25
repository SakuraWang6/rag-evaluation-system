"""Compare typed adapter settings with the original, per-field artifact receipts."""

from __future__ import annotations

from itertools import product
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.canonical import digest_json


def adapter_field_digests(
    requested: dict[str, object], effective: dict[str, object]
) -> dict[str, str]:
    """Keep the exact requested and measured JSON types without storing raw settings."""
    return {
        key: digest_json(
            {
                label: config[key]
                for label, config in (
                    ("requested", requested),
                    ("effective", effective),
                )
                if key in config
            }
        )
        for key in sorted(set(requested) | set(effective))
    }


class LightRAGGeneration(BaseModel):
    """LightRAG fixes sampling during prepare, even for per-query overrides."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    user_prompt: str | None = None
    response_type: str | None = None

    @classmethod
    def frozen(
        cls, request: object, overrides: object, *, managed_seed: int | None = None
    ) -> LightRAGGeneration:
        fixed = cls.model_validate(request)
        query = cls.model_validate(overrides)
        if managed_seed is not None and (
            type(managed_seed) is not int
            or fixed.seed != managed_seed
            or fixed.temperature is None
        ):
            raise ValueError("managed LightRAG requires frozen sampling")
        if query.seed not in (None, fixed.seed) or query.temperature not in (
            None,
            fixed.temperature,
        ):
            raise ValueError("query overrides prepared LightRAG sampling")
        return fixed

    def normalized(self) -> dict[str, object]:
        options = self.model_dump(exclude_none=True)
        if self.temperature == 0:
            options["temperature"] = 0.0
        return options

    def observation(self, value: object) -> Literal["verified", "missing", "conflict"]:
        """A supplied observation must include every non-null frozen option."""
        if value is None:
            return "missing"
        try:
            actual = LightRAGGeneration.model_validate(value).normalized()
        except ValueError:
            return "conflict"
        expected = self.normalized()
        if actual == expected:
            return "verified"
        if actual.items() < expected.items():
            return "missing"
        return "conflict"

    def evidence(
        self, request: object, receipt: str | None
    ) -> Literal["verified", "missing", "conflict"]:
        """Match an exact request and only the equivalent Worker JSON encodings.

        A digest of just the request cannot attest to execution. Reconstruct the
        small set of legal receipts instead of weakening the stored digest or
        filling in unobserved values from the plan.
        """
        requested = {"generation": request}

        def matches(effective: dict[str, object]) -> bool:
            return receipt == adapter_field_digests(requested, effective)["generation"]

        if not receipt or matches({}) or matches({"generation": None}):
            return "missing"
        # model_dump may include or omit nulls. Temperature is numeric but
        # seed is an integer. In particular False must never attest to zero.
        variants = []
        for key, value in self.model_dump().items():
            choices = []
            if value is not None:
                choices.append({key: value})
                if key == "temperature" and value.is_integer():
                    choices.append({key: int(value)})
                    if value == 0:
                        choices.append({key: -value})
            # Missing or null is equivalent only for an unset option.
            choices.extend(({}, {key: None}))
            variants.append(choices)
        for fields in product(*variants):
            observed = {k: v for field in fields for k, v in field.items()}
            if matches({"generation": observed}):
                return self.observation(observed)
        return "conflict"
