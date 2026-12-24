"""Non-secret, versioned gateway routes shared by the managed Workers."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from rag_eval.contracts.canonical import digest_json
from rag_eval.contracts.research import ModelArtifactIdentity
from rag_eval.managed.gateway import GatewayFailure, gateway_call

EmbeddingDimension = Annotated[int, Field(strict=True, gt=0, le=65536)]
validate_dimension = TypeAdapter(EmbeddingDimension).validate_python


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    model: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    artifact: ModelArtifactIdentity
    dimensions: EmbeddingDimension | None = None

    @model_validator(mode="after")
    def verified(self):
        if (
            not self.artifact.verified
            or self.model != self.artifact.requested_ref
            or self.revision != self.artifact.identity
        ):
            raise ValueError("model binding differs from frozen artifact")
        return self

    def check_request(self, payload: dict[str, Any]) -> None:
        if payload.get("model") != self.model:
            raise GatewayFailure(indeterminate=False)
        if self.dimensions is None:
            if "dimensions" in payload:
                raise GatewayFailure(indeterminate=False)
            return
        # A caller may omit the request parameter and use the model's native width.
        # The frozen route still determines the only acceptable result size.
        size = payload.get("dimensions", self.dimensions)
        texts = payload.get("input")
        if (
            type(size) is not int
            or size != self.dimensions
            or not isinstance(texts, list)
            or not texts
            or not all(isinstance(item, str) for item in texts)
        ):
            raise GatewayFailure(indeterminate=False)

    def check_response(self, payload: dict[str, Any], result: dict[str, Any]) -> None:
        if (
            result.get("model") not in (self.model, self.revision)
            or result.get("model_revision", self.revision) != self.revision
        ):
            raise GatewayFailure(indeterminate=True)
        if self.dimensions is None:
            return
        rows = result.get("data")
        if (
            not isinstance(rows, list)
            or not rows
            or len(rows) != len(payload["input"])
            or any(
                not isinstance(row, dict)
                or type(row.get("index")) is not int
                or row["index"] != index
                or not isinstance(row.get("embedding"), list)
                or len(row["embedding"]) != self.dimensions
                or any(
                    type(value) not in (int, float) or not math.isfinite(value)
                    for value in row["embedding"]
                )
                for index, row in enumerate(rows)
            )
        ):
            raise GatewayFailure(indeterminate=True)


@dataclass(frozen=True)
class GatewayRoutes:
    bindings: dict[str, Binding]
    digest: str

    @classmethod
    def load(cls, *, retrieval: bool) -> GatewayRoutes:
        routes = _parse(os.getenv("RAG_EVAL_MANAGED_MODELS", ""))
        if ("embedding" in routes.bindings) != retrieval:
            raise ValueError("managed roles differ from Worker capabilities")
        return routes

    @property
    def details(self) -> dict[str, str]:
        return {"model_transport": "gateway", "managed_models_digest": self.digest}

    def observe(self, config: BaseModel) -> dict[str, Any]:
        values = config.model_dump()
        if values.get("enable_rerank") or values.get("rerank_model") is not None:
            raise ValueError("no registered reranker")
        embedding = self.bindings.get("embedding")
        if values.get("embedding_dimension") != (
            embedding.dimensions if embedding else None
        ):
            raise ValueError("embedding dimension differs from the managed route")
        model = values["model"]
        for role, binding in {
            **self.bindings,
            "query_llm": self.bindings["llm"],
        }.items():
            if (
                model[role + "_binding"] != "openai"
                or model[role + "_model"] != binding.model
            ):
                raise ValueError("Worker model differs from the managed plan")
        return {
            **self.details,
            "model_artifacts": {
                role: binding.artifact.model_dump(mode="json")
                for role, binding in self.bindings.items()
            },
        }


@lru_cache(maxsize=1)
def _parse(serialized: str) -> GatewayRoutes:
    try:
        raw = json.loads(serialized)
        if not isinstance(raw, dict) or raw.keys() not in (
            {"llm"},
            {"llm", "embedding"},
        ):
            raise ValueError
        bindings = {role: Binding.model_validate(row) for role, row in raw.items()}
        if "dimensions" in bindings["llm"].model_fields_set or (
            "embedding" in bindings and bindings["embedding"].dimensions is None
        ):
            raise ValueError
        return GatewayRoutes(bindings, digest_json(raw))
    except (ValueError, TypeError):
        raise ValueError("verified managed model bindings required") from None


async def dispatch(route: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Reject missing roles and drift before submitting a billable request."""
    if os.getenv("RAG_EVAL_MANAGED_WORKER") != "1":
        return await gateway_call(route, payload)
    try:
        routes = _parse(os.getenv("RAG_EVAL_MANAGED_MODELS", ""))
        role = {"/v1/chat/completions": "llm", "/v1/embeddings": "embedding"}[route]
        binding = routes.bindings[role]
    except (ValueError, KeyError):
        raise GatewayFailure(indeterminate=False) from None
    binding.check_request(payload)
    result = await gateway_call(route, payload, provider=binding.provider)
    binding.check_response(payload, result)
    return result
