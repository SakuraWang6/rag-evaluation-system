"""Batch document embeddings, single question embedding and optional reranking."""

from __future__ import annotations

import hashlib
import math
import os
from typing import Any

from rag_eval.adapters.generation import post_model

from .config import HybridConfig, HybridModels
from .observation import Hit
from .retrieval import Vector, hit_order, terms

BATCH_SIZE = 32
HASH_DIMENSION = 512


def _hash_features(text: str) -> list[float]:
    """Fixed feature hashing for offline tests, independent of PYTHONHASHSEED."""
    values = [0.0] * HASH_DIMENSION
    for term in terms(text) or [text]:
        digest = hashlib.sha256(term.encode()).digest()
        values[int.from_bytes(digest[:4], "big") % HASH_DIMENSION] += 1
    return values


def _unit_vector(row: Any) -> Vector:
    if (
        not isinstance(row, list)
        or not row
        or any(type(x) not in (float, int) or not math.isfinite(x) for x in row)
    ):
        raise ValueError("expected a non-empty finite embedding vector")
    norm = math.hypot(*row)
    if not norm or not math.isfinite(norm):
        raise ValueError("embedding has invalid norm")
    return tuple(x / norm for x in row)


def _indexed(rows: Any, count: int, field: str) -> list[Any]:
    """Restore input order. Reject duplicate, missing and out-of-range indices."""
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(f"expected {count} {field} results")
    values = {}
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        if type(index) is not int or not 0 <= index < count or index in values:
            raise ValueError(f"invalid {field} index")
        values[index] = row.get(field)
    return [values[i] for i in range(count)]


async def _batch(model: HybridModels, texts: list[str]) -> list[Any]:
    if model.embedding_binding == "deterministic_hash":
        return [_hash_features(text) for text in texts]
    host = os.getenv("EMBEDDING_BINDING_HOST")
    key = os.getenv("EMBEDDING_BINDING_API_KEY")
    payload = {"model": model.embedding_model, "input": texts}
    if model.embedding_binding == "openai":
        data = await post_model(host or "", "/embeddings", payload, key)
        return _indexed(data.get("data"), len(texts), "embedding")
    data = await post_model(
        host or os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434"),
        "/api/embed",
        {**payload, "truncate": False},
        key,
    )
    rows = data.get("embeddings")
    if not isinstance(rows, list) or len(rows) != len(texts):
        raise ValueError("Ollama embedding count mismatch")
    return rows


async def embed(model: HybridModels, texts: list[str]) -> tuple[Vector, ...]:
    vectors: list[Vector] = []
    for start in range(0, len(texts), BATCH_SIZE):
        batch = await _batch(model, texts[start : start + BATCH_SIZE])
        for row in batch:
            vector = _unit_vector(row)
            if vectors and len(vectors[0]) != len(vector):
                raise ValueError("inconsistent embedding dimension")
            vectors.append(vector)
    return tuple(vectors)


async def rerank(
    config: HybridConfig, question: str, candidates: list[Hit]
) -> list[Hit]:
    if not config.enable_rerank or not candidates:
        return candidates
    if config.rerank_binding == "lexical_overlap":
        query = set(terms(question))
        scores = [len(query.intersection(terms(hit.chunk.text))) for hit in candidates]
    else:
        data = await post_model(
            os.getenv("RERANK_BINDING_HOST") or os.getenv("EMBEDDING_BINDING_HOST", ""),
            "/rerank",
            {
                "model": config.rerank_model,
                "query": question,
                "documents": [hit.chunk.text for hit in candidates],
                "top_n": len(candidates),
            },
            os.getenv("RERANK_BINDING_API_KEY"),
        )
        scores = _indexed(data.get("results"), len(candidates), "relevance_score")
        if any(type(x) not in (float, int) or not math.isfinite(x) for x in scores):
            raise ValueError("invalid rerank score")
    hits = [
        Hit(
            hit.chunk, float(score), {**hit.metadata, "reranker": config.rerank_binding}
        )
        for hit, score in zip(candidates, scores, strict=True)
    ]
    return sorted(hits, key=hit_order)
