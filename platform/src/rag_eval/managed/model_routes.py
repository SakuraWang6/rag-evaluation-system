"""Non-secret, versioned gateway routes shared by the managed Workers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.contracts.research import ModelArtifactIdentity
from rag_eval.managed.gateway import GatewayFailure, gateway_call
from rag_eval.runs.plans import digest_json


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    model: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    artifact: ModelArtifactIdentity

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
        return GatewayRoutes(
            {role: Binding.model_validate(row) for role, row in raw.items()},
            digest_json(raw),
        )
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
    result = await gateway_call(route, payload, provider=binding.provider)
    binding.check_response(result)
    return result
