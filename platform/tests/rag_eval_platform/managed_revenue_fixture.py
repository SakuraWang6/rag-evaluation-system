"""Observe the two revenue cells of a synthetic, rectangular ST-024 table."""

import hashlib
import json

from rag_eval.contracts.canonical import SourceSpan
from rag_eval.contracts.observation import (
    CanonicalExtent,
    CanonicalMappingRecord,
    ExtentUnit,
    MappingTier,
    ProvenanceCoverageStatus,
    ProvenanceEdge,
    ReverseMappingStatus,
)


def record_cells(fields, sidecar, values):
    """Match native DOCX values to the verified sidecar before building the trace."""
    source = fields["source_identity"]
    (chunk,) = fields["ingestion_catalog"].items
    edges = []
    records = []
    for line in sidecar.read_bytes().splitlines():
        cell = json.loads(line)
        if cell["object_type"] != "logical_cell":
            continue
        witness = cell["provenance"]
        span = SourceSpan.model_validate(witness["source_spans"][0])
        row = span.coordinates["row"]
        column = span.coordinates["column"]
        if row != 2 or column not in (2, 3):
            continue
        assert witness["source_sha256"] == source.source_sha256
        assert cell["document_id"] == source.document_id
        assert span.part == "word/document.xml"
        value = values[column - 2]
        assert value == cell["canonical_value"]
        unit = ExtentUnit(
            unit_id=cell["object_id"],
            coordinate_system=span.coordinate_system,
            coordinates={"part": span.part, **span.coordinates},
            start=span.text_start,
            end=span.text_end,
        )
        extent = CanonicalExtent.build(extent_kind="canonical_object", units=(unit,))
        edges.append(
            ProvenanceEdge.build(
                native_chunk_id=chunk.native_chunk_id,
                canonical_object_id=cell["object_id"],
                canonical_locator=span,
                mapping_tier=MappingTier.DETERMINISTIC_CROSSWALK,
                coverage_status=ProvenanceCoverageStatus.COMPLETE,
                expected_extent=extent,
                covered_extent=extent,
                source_sha256=source.source_sha256,
                native_content_sha256=chunk.content_sha256,
                canonical_value_sha256=hashlib.sha256(value.encode()).hexdigest(),
                reason_code="synthetic_table_coordinate_and_value",
            )
        )
        records.append(
            CanonicalMappingRecord.build(
                canonical_object_id=cell["object_id"],
                expected_extent=extent,
                reverse_mapping_status=ReverseMappingStatus.COMPLETE,
                native_chunk_ids=(chunk.native_chunk_id,),
            )
        )
    assert len(edges) == 2
    fields.update(
        provenance_edges=tuple(edges), canonical_mapping_records=tuple(records)
    )
    for name in ("raw_retrieval", "ranked_retrieval", "final_context"):
        stage = fields[name]
        (item,) = stage.items
        linked = item.model_copy(
            update={"provenance_edge_ids": tuple(edge.edge_id for edge in edges)}
        )
        fields[name] = stage.model_copy(update={"items": (linked,)})
