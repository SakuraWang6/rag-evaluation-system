"""Exact BM25 and cosine search, RRF and whole-chunk context selection."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

from .native import Chunk
from .observation import Hit

# Keep individual Han ideographs searchable without a dictionary or a tokenizer
# download. Punctuation counts towards the context budget, including table marks.
_TOKEN = re.compile(r"[\u3400-\u9fff]|(?:(?![\u3400-\u9fff])\w)+|[^\w\s]")
TOKENIZER = "unicode-word-han-punctuation/1"
K1 = 1.2
B = 0.75
Vector = tuple[float, ...]


def terms(text: str) -> list[str]:
    return [t.casefold() for t in _TOKEN.findall(text) if t[0].isalnum()]


def token_count(text: str) -> int:
    return len(_TOKEN.findall(text))


class BM25:
    def __init__(self, chunks: Sequence[Chunk]) -> None:
        self.counts = [Counter(terms(chunk.text)) for chunk in chunks]
        self.lengths = [row.total() for row in self.counts]
        self.average_length = sum(self.lengths) / len(chunks) if chunks else 0
        df = Counter(term for row in self.counts for term in row)
        self.idf = {
            term: math.log1p((len(chunks) - n + 0.5) / (n + 0.5))
            for term, n in df.items()
        }

    def scores(self, question: str) -> list[float]:
        query = sorted(set(terms(question)).intersection(self.idf))
        if not query:
            return [0.0] * len(self.counts)
        scores = []
        for row, length in zip(self.counts, self.lengths, strict=True):
            penalty = K1 * (1 - B + B * length / self.average_length)
            scores.append(
                math.fsum(
                    self.idf[t] * row[t] * (K1 + 1) / (row[t] + penalty)
                    for t in query
                    if t in row
                )
            )
        return scores


def _rank(chunks: Sequence[Chunk], scores: Sequence[float]) -> dict[int, int]:
    positions = sorted(
        range(len(chunks)),
        key=lambda i: (-scores[i], chunks[i].order, chunks[i].chunk_id),
    )
    return {i: rank for rank, i in enumerate(positions, 1)}


def fuse(
    chunks: Sequence[Chunk],
    lexical: Sequence[float],
    dense: Sequence[float],
    *,
    rrf_k: int,
    limit: int,
) -> list[Hit]:
    """Fuse both complete rankings before applying the candidate cutoff."""
    bm25_ranks = _rank(chunks, lexical)
    cosine_ranks = _rank(chunks, dense)
    hits = []
    for i, chunk in enumerate(chunks):
        score = 1 / (rrf_k + bm25_ranks[i]) + 1 / (rrf_k + cosine_ranks[i])
        hits.append(
            Hit(
                chunk,
                score,
                {
                    "bm25_score": lexical[i],
                    "bm25_rank": bm25_ranks[i],
                    "cosine_score": dense[i],
                    "cosine_rank": cosine_ranks[i],
                    "rrf_score": score,
                },
            )
        )
    return sorted(hits, key=hit_order)[:limit]


def hit_order(hit: Hit) -> tuple[float, int, str]:
    return (-hit.score, hit.chunk.order, hit.chunk.chunk_id)


def cosine(left: Vector, right: Vector) -> float:
    """Both operands have unit norm, validated at the model boundary."""
    if len(left) != len(right):
        raise ValueError("embedding dimension changed after indexing")
    return math.fsum(x * y for x, y in zip(left, right, strict=True))


def select_context(ranked: Sequence[Hit], *, limit: int, budget: int) -> list[Hit]:
    selected = []
    for hit in ranked:
        cost = token_count(hit.chunk.text)
        if cost <= budget:
            selected.append(hit)
            budget -= cost
            if len(selected) == limit:
                break
    return selected
