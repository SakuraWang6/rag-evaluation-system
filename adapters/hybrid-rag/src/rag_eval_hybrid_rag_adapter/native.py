"""Run-scoped native DOCX ingestion and content-addressed chunk catalog."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path

from rag_eval.contracts.canonical import canonical_json
from rag_eval.contracts.native import OriginalDocumentV2
from rag_eval.contracts.observation import (
    CanonicalMappingRecord,
    IngestionCatalogObservation,
    MappingDiagnostic,
    NativeLineage,
    NativeSpan,
    ObservationCompleteness,
    ObservationStatus,
    ProvenanceEdge,
    RuntimeChunkRecord,
    SourceIdentity,
)

from .crosswalk import Crosswalk
from .ooxml import PART, Paragraph, Table, Window, parse_docx, windows


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    order: int
    text: str


@dataclass(frozen=True)
class Corpus:
    source_identity: SourceIdentity
    chunks: tuple[Chunk, ...]
    catalog: IngestionCatalogObservation
    edges: tuple[ProvenanceEdge, ...]
    records: tuple[CanonicalMappingRecord, ...]
    diagnostics: tuple[MappingDiagnostic, ...]


def _verified(root: Path, filename: str, digest: str) -> bytes:
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("missing or unsafe staged file")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError(f"staged file SHA-256 mismatch: {filename}")
    return payload


def _record(
    source: SourceIdentity, block: Paragraph | Table, window: Window, order: int
) -> RuntimeChunkRecord:
    span = NativeSpan(
        schema_version="1",
        coordinate_system="ooxml-structural-v1",
        coordinates={
            "part": PART,
            "body_ordinal": block.ordinal,
            "unit": "code_point" if isinstance(block, Paragraph) else "physical_cell",
            "start": window.start,
            "end": window.end,
        },
    )
    if isinstance(block, Paragraph):
        detail = {"style_id": block.style_id, "heading_level": block.heading_level}
    else:
        detail = {
            "grid_verified": block.valid_grid,
            "cells": [asdict(cell) for cell in block.cells[window.start : window.end]],
        }
    lineage = NativeLineage.build(
        schema_version="hybrid-ooxml/1",
        source_sha256=source.source_sha256,
        payload={"span": span.model_dump(), **detail},
    )
    content_digest = hashlib.sha256(window.text.encode()).hexdigest()
    metadata = {
        "order": order,
        "lineage": lineage.lineage_sha256,
        "content": content_digest,
    }
    digest = hashlib.sha256(canonical_json(metadata).encode()).hexdigest()
    return RuntimeChunkRecord(
        native_document_id=source.document_id,
        native_chunk_id=f"chunk:{digest}",
        content=window.text,
        content_sha256=content_digest,
        native_span=span,
        native_lineage=lineage,
        parser_identity="hybrid-ooxml/1",
        chunker_identity="hybrid-character-cell/1",
        persisted_metadata_digest=digest,
    )


def ingest(
    original: OriginalDocumentV2,
    source_dir: str | Path,
    *,
    chunk_size: int,
    chunk_overlap: int,
) -> Corpus:
    if not 0 <= chunk_overlap < chunk_size:
        raise ValueError("require 0 <= chunk_overlap < chunk_size")
    root = Path(source_dir).resolve()
    docx = _verified(root, original.source_path, original.source_sha256)
    sidecar = _verified(
        root, original.canonical_catalog_path, original.canonical_catalog_sha256
    )
    identity = SourceIdentity(
        document_id=original.document_id,
        source_sha256=original.source_sha256,
        media_type=original.media_type,
        source_coordinate_schema="ooxml-structural-v1",
        canonical_catalog_sha256=original.canonical_catalog_sha256,
    )
    crosswalk = Crosswalk(identity, sidecar)
    items: list[RuntimeChunkRecord] = []
    chunks: list[Chunk] = []
    for block in parse_docx(docx):
        mapped = []
        for window in windows(block, chunk_size, chunk_overlap):
            record = _record(identity, block, window, len(chunks))
            chunks.append(Chunk(record.native_chunk_id, len(chunks), window.text))
            items.append(record)
            mapped.append((window, record))
        crosswalk.observe(block, mapped)
    records, diagnostics = crosswalk.reverse_records()
    return Corpus(
        source_identity=identity,
        chunks=tuple(chunks),
        catalog=IngestionCatalogObservation(
            observation_status=ObservationStatus.OBSERVED,
            completeness=ObservationCompleteness.COMPLETE,
            items=tuple(items),
        ),
        edges=tuple(crosswalk.edges),
        records=records,
        diagnostics=diagnostics,
    )
