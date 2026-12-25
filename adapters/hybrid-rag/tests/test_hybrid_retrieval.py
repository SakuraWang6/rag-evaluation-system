"""Ranking arithmetic, context boundaries and failure handling at model APIs."""

from __future__ import annotations

import math
from functools import partial

import httpx
import pytest
from rag_eval.adapters.generation import model_endpoint, post_model
from rag_eval_hybrid_rag_adapter.config import HybridConfig, HybridModels
from rag_eval_hybrid_rag_adapter.models import embed, rerank
from rag_eval_hybrid_rag_adapter.native import Chunk
from rag_eval_hybrid_rag_adapter.observation import Hit
from rag_eval_hybrid_rag_adapter.retrieval import (
    BM25,
    cosine,
    fuse,
    select_context,
    terms,
    token_count,
)


def _chunks(*texts: str) -> list[Chunk]:
    return [Chunk(f"chunk-{i}", i, text) for i, text in enumerate(texts)]


def test_bm25_saturates_and_normalizes_by_document_length() -> None:
    index = BM25(_chunks("river river", "river water supply cost", "sea"))
    idf = math.log(1 + 1.5 / 2.5)
    assert index.scores("River") == pytest.approx(
        [
            idf * 2 * 2.2 / (2 + 1.2 * (0.25 + 0.75 * 2 / (7 / 3))),
            idf * 2.2 / (1 + 1.2 * (0.25 + 0.75 * 4 / (7 / 3))),
            0.0,
        ]
    )
    assert index.scores("ocean") == [0.0] * 3
    assert BM25(_chunks("↑", "∅")).scores("river") == [0.0, 0.0]
    assert terms("Q4收入+25%") == ["q4", "收", "入", "25"]


@pytest.mark.parametrize("k", [0, 60])
def test_fusion_uses_both_ranks_and_breaks_ties_by_source_position(k) -> None:
    chunks = [Chunk("z", 2, "c"), Chunk("x", 0, "a"), Chunk("y", 1, "b")]
    hits = fuse(chunks, [0, 1, 10], [0.1, 0.9, 0.2], rrf_k=k, limit=2)
    assert [h.chunk.chunk_id for h in hits] == ["x", "y"]
    assert hits[0].score == hits[1].score == pytest.approx(1 / (k + 1) + 1 / (k + 2))
    assert hits[0].metadata["bm25_rank"] == 2
    assert hits[0].metadata["cosine_rank"] == 1
    tied = [Chunk("z", 0, "c"), Chunk("a", 0, "d")]
    assert fuse(tied, [1, 0], [0, 1], rrf_k=k, limit=1)[0].chunk.chunk_id == "a"


def test_whole_chunks_obey_count_and_token_cutoffs() -> None:
    chunks = _chunks("Q4收入+25%", "a | b", "c", "d")
    assert token_count(chunks[0].text) == 6
    hits = [Hit(chunk, 1.0) for chunk in chunks]
    assert select_context(hits, limit=2, budget=4) == hits[1:3]
    assert select_context(hits, limit=1, budget=20) == hits[:1]
    assert select_context(hits, limit=3, budget=2) == hits[-2:]


@pytest.mark.asyncio
async def test_hash_vectors_are_normalized_and_reproducible() -> None:
    model = HybridModels(embedding_binding="deterministic_hash")
    texts = ["river water", "Water RIVER", "river", "↑"]
    vectors = await embed(model, texts)
    assert vectors == await embed(model, texts)
    assert cosine(vectors[0], vectors[1]) == pytest.approx(1)
    assert cosine(vectors[0], vectors[2]) == pytest.approx(1 / math.sqrt(2))
    assert all(math.hypot(*v) == pytest.approx(1) for v in vectors)
    with pytest.raises(ValueError, match="dimension"):
        cosine(vectors[0], (1.0,))


@pytest.mark.asyncio
async def test_lexical_reranking_changes_order_without_mutating_candidates() -> None:
    candidates = [Hit(chunk, 1.0) for chunk in _chunks("a", "a b", "b b")]
    ranked = await rerank(HybridConfig(enable_rerank=True), "b a", candidates)
    assert [hit.chunk.order for hit in ranked] == [1, 0, 2]
    assert [hit.score for hit in ranked] == [2, 1, 1]
    assert [hit.chunk.order for hit in candidates] == [0, 1, 2]
    assert await rerank(HybridConfig(), "b a", candidates) == candidates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [
        [],
        [[0, 0]],
        [[1, 2], [1]],
        [[True]],
        [[float("nan")]],
        [[float("inf")]],
        [["0.4"]],
    ],
)
async def test_invalid_ollama_vectors_fail_closed(monkeypatch, rows) -> None:
    async def respond(*args):
        return {"embeddings": rows}

    monkeypatch.setattr("rag_eval_hybrid_rag_adapter.models.post_model", respond)
    with pytest.raises(ValueError, match="embedding"):
        await embed(HybridModels(), ["question"] * max(1, len(rows)))


@pytest.mark.asyncio
@pytest.mark.parametrize("indices", [[0, 0], [1], [2, 0], [-1, 0], [False, 1]])
async def test_rejects_ambiguous_indices_for_embeddings_and_rerank(
    monkeypatch, indices
) -> None:
    async def respond(*args):
        return {
            "data": [{"index": i, "embedding": [1]} for i in indices],
            "results": [{"index": i, "relevance_score": 0.5} for i in indices],
        }

    monkeypatch.setattr("rag_eval_hybrid_rag_adapter.models.post_model", respond)
    with pytest.raises(ValueError, match="embedding"):
        await embed(HybridModels(embedding_binding="openai"), ["one", "two"])
    with pytest.raises(ValueError, match="relevance_score"):
        await rerank(
            HybridConfig(
                enable_rerank=True, rerank_binding="openai", rerank_model="rank"
            ),
            "one",
            [Hit(chunk, 0.5) for chunk in _chunks("one", "two")],
        )


@pytest.mark.asyncio
async def test_batches_keep_their_own_indices_and_validate_cross_batch_shape(
    monkeypatch,
) -> None:
    calls = []

    async def respond(host, route, payload, key):
        calls.append(payload["input"])
        return {
            "data": [
                {"index": i, "embedding": [int(text), 1]}
                for i, text in reversed(list(enumerate(payload["input"])))
            ]
        }

    monkeypatch.setattr("rag_eval_hybrid_rag_adapter.models.post_model", respond)
    model = HybridModels(embedding_binding="openai")
    vectors = await embed(model, [str(i) for i in range(33)])
    assert [len(call) for call in calls] == [32, 1]
    assert vectors[0] == (0.0, 1.0)
    assert vectors[-1][0] / vectors[-1][1] == pytest.approx(32)

    async def drift(host, route, payload, key):
        if len(payload["input"]) == 1:
            return {"data": [{"index": 0, "embedding": [1.0]}]}
        return await respond(host, route, payload, key)

    monkeypatch.setattr("rag_eval_hybrid_rag_adapter.models.post_model", drift)
    with pytest.raises(ValueError, match="dimension"):
        await embed(model, [str(i) for i in range(33)])


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("https://llmapi.isrc.ac.cn/v1/", "https://llmapi.isrc.ac.cn/v1/embeddings"),
        ("https://gateway.invalid", "https://gateway.invalid/v1/embeddings"),
        (
            "https://gateway.invalid/ai/v1/chat/completions",
            "https://gateway.invalid/ai/v1/embeddings",
        ),
    ],
)
def test_openai_gateway_base_url(host, expected) -> None:
    assert model_endpoint(host, "/embeddings") == expected


@pytest.mark.asyncio
async def test_http_failure_does_not_leak_or_retry(monkeypatch) -> None:
    calls = []

    def fail(request):
        calls.append(request)
        return httpx.Response(503, text="private-upstream-body")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(fail)),
    )
    with pytest.raises(RuntimeError, match=r"^/embeddings returned HTTP 503$"):
        await post_model(
            "https://internal.invalid/v1", "/embeddings", {"input": "private"}, "secret"
        )
    assert len(calls) == 1
