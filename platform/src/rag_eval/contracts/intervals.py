"""Shared interval semantics for native mapping and evidence scoring."""

from __future__ import annotations

from collections.abc import Iterable


def merged_intervals(
    intervals: Iterable[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    """Normalize half-open ranges in a single coordinate system."""
    result: list[list[int]] = []
    for start, end in sorted(intervals):
        if not result or start > result[-1][1]:
            result.append([start, end])
        else:
            result[-1][1] = max(result[-1][1], end)
    return tuple((start, end) for start, end in result)
