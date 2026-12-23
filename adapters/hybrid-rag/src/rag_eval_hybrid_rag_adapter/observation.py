"""Expose the actual query pipeline, preserving identities across reordering."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from rag_eval.contracts.native import NativeQueryV2, PreparedSystemV2
from rag_eval.contracts.observation import (
    AdapterCapabilitiesV2,
    ContentObservation,
    ObservationCompleteness,
    ObservationStatus,
    ObservedStageItem,
    StageName,
    StageObservation,
    StageTransitionDeclaration,
    StageTransitionMode,
    UnifiedTrace,
)

from .native import Chunk, Corpus


@dataclass(frozen=True)
class Hit:
    chunk: Chunk
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


def capabilities() -> AdapterCapabilitiesV2:
    return AdapterCapabilitiesV2(
        ingestion_catalog=True,
        candidate_retrieval=True,
        ranked_retrieval=True,
        final_context=True,
        prompt_trace=True,
        answer=True,
        provenance=True,
        transitions=tuple(
            StageTransitionDeclaration(
                source_stage=source,
                target_stage=target,
                mode=StageTransitionMode.IDENTITY_SUBSET,
            )
            for source, target in (
                (StageName.CANDIDATE, StageName.RANKED),
                (StageName.RANKED, StageName.CONTEXT),
            )
        ),
    )


def _content(value: str | None) -> ContentObservation:
    if value is not None:
        return ContentObservation.observed(value)
    return ContentObservation(
        observation_status=ObservationStatus.UNOBSERVED,
        completeness=ObservationCompleteness.UNKNOWN,
        reason="generation_disabled",
    )


def build_trace(
    prepared: PreparedSystemV2,
    request: NativeQueryV2,
    corpus: Corpus,
    *,
    candidates: Sequence[Hit],
    ranked: Sequence[Hit],
    context: Sequence[Hit],
    prompt: str | None,
    answer: str | None,
) -> UnifiedTrace:
    edge_ids: dict[str, list[str]] = defaultdict(list)
    for edge in corpus.edges:
        edge_ids[edge.native_chunk_id].append(edge.edge_id)

    def stage(name: StageName, hits: Sequence[Hit], cutoff: int) -> StageObservation:
        return StageObservation(
            stage=name,
            observation_status=ObservationStatus.OBSERVED,
            completeness=ObservationCompleteness.COMPLETE,
            configured_cutoff=cutoff,
            items=tuple(
                ObservedStageItem(
                    native_chunk_id=hit.chunk.chunk_id,
                    native_rank=rank,
                    content=hit.chunk.text,
                    content_sha256=corpus.catalog.items[hit.chunk.order].content_sha256,
                    runtime_score=hit.score,
                    provenance_edge_ids=tuple(edge_ids[hit.chunk.chunk_id]),
                    metadata=hit.metadata,
                )
                for rank, hit in enumerate(hits, 1)
            ),
        )

    return UnifiedTrace.build(
        case_id=request.case_id,
        source_identity=prepared.source_identity,
        runtime_profile=prepared.runtime_profile,
        observation_profile=prepared.observation_profile,
        ingestion_catalog=corpus.catalog,
        provenance_edges=corpus.edges,
        canonical_mapping_records=corpus.records,
        mapping_diagnostics=corpus.diagnostics,
        raw_retrieval=stage(
            StageName.CANDIDATE, candidates, request.retrieval_candidate_k
        ),
        ranked_retrieval=stage(StageName.RANKED, ranked, request.retrieval_candidate_k),
        final_context=stage(StageName.CONTEXT, context, request.final_context_k),
        # Neither reranking nor budgeted whole-chunk selection derives content.
        transformations=(),
        prompt_trace=_content(prompt),
        answer=_content(answer),
        validation_receipts=(),
    )
