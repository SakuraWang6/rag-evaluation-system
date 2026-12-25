"""Proof-level tests using real staged Wire 2.0 sidecars and real OOXML."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from rag_eval.contracts.native import OriginalDocumentV2
from rag_eval.contracts.observation import (
    MappingTier,
    ObservationCompleteness,
    ProvenanceCoverageStatus,
    ReverseMappingStatus,
)
from rag_eval.evaluation.unified.extent import extent_coverage
from rag_eval_hybrid_rag_adapter.native import ingest


def test_native_order_empty_paragraph_heading_and_repeated_text(
    staged_docx: tuple[OriginalDocumentV2, Path],
) -> None:
    doc, tmp_path = staged_docx
    corpus = ingest(doc, tmp_path, chunk_size=80, chunk_overlap=0)
    assert corpus == ingest(doc, tmp_path, chunk_size=80, chunk_overlap=0)
    assert corpus.catalog.completeness == ObservationCompleteness.COMPLETE
    assert [chunk.text for chunk in corpus.chunks] == [
        "Report",
        "重复 42",
        "Revenue\nAsia | 99\n↑ | 100",
        "重复 42",
        "abcdefghi",
    ]
    assert [
        item.native_span.coordinates["body_ordinal"] for item in corpus.catalog.items
    ] == [0, 2, 3, 4, 5]
    assert corpus.catalog.items[0].native_lineage.payload["heading_level"] == 1
    assert corpus.chunks[1].chunk_id != corpus.chunks[3].chunk_id
    for index, ordinal in ((0, 0), (1, 2), (3, 4)):
        edges = [
            edge
            for edge in corpus.edges
            if edge.native_chunk_id == corpus.chunks[index].chunk_id
        ]
        assert [edge.mapping_tier for edge in edges] == [
            MappingTier.NATIVE_LINEAGE,
            MappingTier.DETERMINISTIC_CROSSWALK,
        ]
        assert {
            edge.canonical_locator.coordinates["body_ordinal"] for edge in edges
        } == {ordinal}


def test_overlapping_text_windows_prove_ranges_without_double_counting(
    staged_docx: tuple[OriginalDocumentV2, Path],
) -> None:
    corpus = ingest(*staged_docx, chunk_size=5, chunk_overlap=2)
    assert [chunk.text for chunk in corpus.chunks[-3:]] == ["abcde", "defgh", "ghi"]
    edges = [
        edge
        for edge in corpus.edges
        if edge.canonical_locator.coordinates["body_ordinal"] == 5
        and edge.mapping_tier == MappingTier.NATIVE_LINEAGE
    ]
    assert [
        (edge.covered_extent.units[0].start, edge.covered_extent.units[0].end)
        for edge in edges
    ] == [(0, 5), (3, 8), (6, 9)]
    expected = edges[0].expected_extent
    assert extent_coverage(
        expected, edges[:2], all_object_edges=edges
    ).fraction == pytest.approx(8 / 9)
    assert extent_coverage(expected, edges, all_object_edges=edges).fraction == 1


def test_split_vertical_merge_requires_each_physical_footprint(
    staged_docx: tuple[OriginalDocumentV2, Path],
) -> None:
    corpus = ingest(*staged_docx, chunk_size=4, chunk_overlap=0)
    edges = [
        edge
        for edge in corpus.edges
        if edge.canonical_locator.coordinates.get("logical")
        and len(edge.expected_extent.units) == 2
    ]
    assert len(edges) == 2
    assert edges[0].canonical_object_id == edges[1].canonical_object_id
    assert all(
        edge.coverage_status == ProvenanceCoverageStatus.PARTIAL for edge in edges
    )
    origin, continuation = [edge.physical_cell_footprint[0] for edge in edges]
    assert (origin.v_merge, continuation.v_merge) == ("restart", "continue")
    assert continuation.merge_origin_physical_cell_id == origin.physical_cell_id
    reverse = next(
        r
        for r in corpus.records
        if r.canonical_object_id == edges[0].canonical_object_id
    )
    assert reverse.reverse_mapping_status == ReverseMappingStatus.COMPLETE
    assert set(reverse.native_chunk_ids) == {edge.native_chunk_id for edge in edges}
    assert len(reverse.native_chunk_ids) == 2
    for edge in edges:
        assert (
            extent_coverage(
                reverse.expected_extent, [edge], all_object_edges=edges
            ).fraction
            == 0
        )
    assert (
        extent_coverage(reverse.expected_extent, edges, all_object_edges=edges).fraction
        == 1
    )
    table = [edge for edge in corpus.edges if ":table:" in edge.canonical_object_id]
    coverage = extent_coverage(table[0].expected_extent, table, all_object_edges=table)
    assert coverage.fraction == 1
    assert len(coverage.expected_atoms) == 4
    assert table[0].physical_cell_footprint[0].grid_span == 2
    assert "Revenue" in [chunk.text for chunk in corpus.chunks]


def test_table_overlap_uses_whole_cells_and_counts_each_once(
    staged_docx: tuple[OriginalDocumentV2, Path],
) -> None:
    corpus = ingest(*staged_docx, chunk_size=14, chunk_overlap=4)
    table_chunks = [
        item.content
        for item in corpus.catalog.items
        if item.native_span.coordinates["body_ordinal"] == 3
    ]
    assert table_chunks == ["Revenue\nAsia", "Asia | 99\n↑", "99\n↑ | 100"]
    edges = [edge for edge in corpus.edges if ":table:" in edge.canonical_object_id]
    expected = edges[0].expected_extent
    assert extent_coverage(expected, edges[:2], all_object_edges=edges).fraction == 0.75
    assert extent_coverage(expected, edges, all_object_edges=edges).fraction == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "ambiguous",
        "witness",
        "offset",
        "wrong_part",
        "crossed_merge",
        "ambiguous_logical",
        "missing_footprint",
        "wrong_grid",
        "incomplete",
    ],
)
def test_unproved_sidecar_never_changes_chunks_or_earns_coverage(
    staged_docx: tuple[OriginalDocumentV2, Path], mutation: str
) -> None:
    doc, tmp_path = staged_docx
    original = ingest(doc, tmp_path, chunk_size=8, chunk_overlap=1)
    sidecar = tmp_path / doc.canonical_catalog_path
    items = [json.loads(line) for line in sidecar.read_bytes().splitlines()]
    target = next(item for item in items if item["object_type"] == "paragraph")
    if mutation == "ambiguous":
        items.append(dict(target, object_id="other-id"))
    elif mutation == "witness":
        target["canonical_value"] = "INJECTED"
    elif mutation == "offset":
        target["provenance"]["source_spans"][0]["text_end"] += 1
    elif mutation == "wrong_part":
        target["provenance"]["source_spans"][0]["part"] = "word/header1.xml"
    else:
        target = next(
            item
            for item in items
            if item["object_type"] == "logical_cell"
            and item["canonical_value"] == "Asia"
        )
        if mutation == "crossed_merge":
            target["provenance"]["source_spans"][1]["coordinates"]["column"] += 1
        elif mutation == "ambiguous_logical":
            items.append(dict(target, object_id="other-id"))
        elif mutation == "missing_footprint":
            target["provenance"]["source_spans"].pop()
        elif mutation == "wrong_grid":
            target["attributes"]["covered_logical_coordinates"].pop()
        else:
            target["representation_status"] = "partial"
    sidecar.write_text("".join(json.dumps(item) + "\n" for item in items))
    updated = doc.model_copy(
        update={
            "canonical_catalog_sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest()
        }
    )
    corpus = ingest(updated, tmp_path, chunk_size=8, chunk_overlap=1)
    assert original.chunks == corpus.chunks
    assert not any(
        edge.canonical_object_id in {target["object_id"], "other-id"}
        for edge in corpus.edges
    )
    record = next(
        r for r in corpus.records if r.canonical_object_id == target["object_id"]
    )
    assert record.reverse_mapping_status == ReverseMappingStatus.UNSUPPORTED
    diagnostic = next(
        d for d in corpus.diagnostics if d.canonical_object_id == target["object_id"]
    )
    if mutation.startswith("ambiguous"):
        assert diagnostic.reason_code == "ambiguous_ooxml_locator"


@pytest.mark.parametrize("name", ["original.docx", "catalog.jsonl"])
def test_staged_identity_is_checked_before_parsing(
    staged_docx: tuple[OriginalDocumentV2, Path], name: str
) -> None:
    doc, tmp_path = staged_docx
    (tmp_path / name).write_bytes(b"substitution")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        ingest(doc, tmp_path, chunk_size=20, chunk_overlap=0)


def test_orphan_vertical_merge_is_unproven(
    orphan_merge: tuple[OriginalDocumentV2, Path],
) -> None:
    doc, tmp_path = orphan_merge
    corpus = ingest(doc, tmp_path, chunk_size=64, chunk_overlap=0)
    assert "Asia" in corpus.chunks[0].text
    assert not corpus.edges
    assert all(
        record.reverse_mapping_status == ReverseMappingStatus.UNSUPPORTED
        for record in corpus.records
    )
