"""Frozen algorithm settings. Query cutoffs and budget come from NativeQueryV2."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rag_eval.adapters.generation import GenerationModel, GenerationOptions
from rag_eval.managed.model_routes import EmbeddingDimension


class HybridModels(GenerationModel):
    embedding_binding: Literal["openai", "ollama", "deterministic_hash"] = "ollama"
    embedding_model: str = Field(default="bge-m3:latest", min_length=1)


class HybridConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    query_mode: Literal["hybrid"] = "hybrid"
    connection_mode: Literal["managed_worker"] = "managed_worker"
    embedding_dimension: EmbeddingDimension | None = None
    chunk_size: int = Field(default=512, ge=1)
    chunk_overlap: int = Field(default=32, ge=0)
    rrf_k: int = Field(default=60, ge=0)
    enable_rerank: bool = False
    rerank_binding: Literal["lexical_overlap", "openai", "jina"] = "lexical_overlap"
    rerank_model: str | None = Field(default=None, min_length=1)
    model: HybridModels = Field(default_factory=HybridModels)
    generation: GenerationOptions = Field(default_factory=GenerationOptions)

    @model_validator(mode="after")
    def validate_algorithm(self) -> HybridConfig:
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        if (
            self.enable_rerank
            and self.rerank_binding != "lexical_overlap"
            and not (self.rerank_model or "").strip()
        ):
            raise ValueError("a remote reranker requires rerank_model")
        return self
