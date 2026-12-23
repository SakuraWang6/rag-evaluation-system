"""Non-secret, versioned gateway routes shared by the managed Workers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from rag_eval.contracts.research import ModelArtifactIdentity
from rag_eval.managed.gateway import GatewayFailure, gateway_call
from rag_eval.runs.plans import digest_json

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

    def check_response(self, result: dict[str, Any]) -> None:
        if (
            result.get("model") not in (self.model, self.revision)
            or result.get("model_revision", self.revision) != self.revision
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
        if bindings["llm"].dimensions is not None:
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
    if payload.get("model") != binding.model:
        raise GatewayFailure(indeterminate=False)
    if binding.dimensions is not None:
        # The Hybrid Worker sends batches of text. Never ask the upstream
        # to truncate a model's native vectors to fit another plan.
        size = payload.get("dimensions", binding.dimensions)
        texts = payload.get("input")
        if (
            type(size) is not int
            or size != binding.dimensions
            or not isinstance(texts, list)
            or not texts
            or not all(isinstance(item, str) for item in texts)
        ):
            raise GatewayFailure(indeterminate=False)
    result = await gateway_call(route, payload, provider=binding.provider)
    binding.check_response(result)
    if binding.dimensions is not None:
        rows = result.get("data")
        if (
            not isinstance(rows, list)
            or len(rows) != len(payload["input"])
            or any(
                not isinstance(row, dict)
                or not isinstance(row.get("embedding"), list)
                or len(row["embedding"]) != binding.dimensions
                for row in rows
            )
        ):
            raise GatewayFailure(indeterminate=True)
    return result
