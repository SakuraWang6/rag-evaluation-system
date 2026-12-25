"""Join native source coordinates to canonical objects, then verify witnesses."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterator

from rag_eval.contracts.canonical import CanonicalObject, SourceSpan, canonical_json
from rag_eval.contracts.observation import (
    CanonicalExtent,
    CanonicalMappingRecord,
    ExtentUnit,
    MappingDiagnostic,
    MappingDiagnosticStatus,
    MappingTier,
    PhysicalCellFootprint,
    ProvenanceCoverageStatus,
    ProvenanceEdge,
    ReverseMappingStatus,
    RuntimeChunkRecord,
    SourceIdentity,
)

from .ooxml import PART, Paragraph, Table, Window

Windows = list[tuple[Window, RuntimeChunkRecord]]
Position = tuple[int, int]


def _objects(source: SourceIdentity, sidecar: bytes) -> Iterator[CanonicalObject]:
    seen = set()
    for line in sidecar.splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        if not isinstance(raw, dict) or not isinstance(raw.get("attributes", {}), dict):
            raise TypeError("expected a canonical object")
        # Direct Wire mirrors a few coordinates outside the Canonical contract.
        for key in ("table_id", "row", "column", "page", "x0", "y0", "x1", "y1"):
            if key in raw and raw.pop(key) != raw.get("attributes", {}).get(key):
                raise ValueError("inconsistent mirrored canonical coordinate")
        item = CanonicalObject.model_validate(raw)
        if item.object_id in seen:
            raise ValueError("duplicate canonical object identity")
        if (
            item.document_id != source.document_id
            or item.provenance.source_sha256 != source.source_sha256
        ):
            raise ValueError("canonical object has a different source identity")
        seen.add(item.object_id)
        yield item
    if not seen:
        raise ValueError("empty canonical catalog")


def _locator(item: CanonicalObject) -> SourceSpan:
    return item.provenance.source_spans[0]


def _object_extent(item: CanonicalObject) -> CanonicalExtent:
    span = _locator(item) if item.provenance.source_spans else None
    unit = ExtentUnit(
        unit_id=item.object_id,
        coordinate_system=span.coordinate_system if span else "canonical-object-id",
        coordinates={"part": span.part, **span.coordinates} if span else {},
        start=span.text_start if span else None,
        end=span.text_end if span else None,
    )
    return CanonicalExtent.build(extent_kind="canonical_object", units=(unit,))


def _matches(
    item: CanonicalObject | None, text: str, **coordinates: str | int | bool
) -> bool:
    if not item or item.representation_status != "complete":
        return False
    span = _locator(item)
    # The sidecar folds Unicode whitespace. OOXML text offsets still refer
    # to the original compacted value (including table separators/newlines).
    return (
        span.part == PART
        and item.canonical_value == " ".join(text.split())
        and (span.text_start, span.text_end)
        == ((0, len(text)) if text else (None, None))
        and all(
            type(span.coordinates.get(key)) is type(value)
            and span.coordinates[key] == value
            for key, value in coordinates.items()
        )
        and (
            item.object_type == "logical_cell" or len(item.provenance.source_spans) == 1
        )
    )


class Crosswalk:
    def __init__(self, source: SourceIdentity, sidecar: bytes) -> None:
        self.objects = tuple(_objects(source, sidecar))
        self.lookup = defaultdict(list)
        for item in self.objects:
            if not item.provenance.source_spans:
                continue
            coords = _locator(item).coordinates
            role = item.object_type
            if role in {"paragraph", "heading", "caption"}:
                role = "block"
            if "body_ordinal" not in coords or role not in {
                "block",
                "text_span",
                "table",
                "row",
                "logical_row",
                "cell",
                "logical_cell",
            }:
                continue
            is_cell = role in {"cell", "logical_cell"}
            key = (
                coords["body_ordinal"],
                role,
                coords.get("row")
                if is_cell or role in {"row", "logical_row"}
                else None,
                coords.get("column") if is_cell else None,
            )
            self.lookup[key].append(item)
        self.edges: list[ProvenanceEdge] = []

    def _unique(
        self, ordinal: int, role: str, row: int | None = None, column: int | None = None
    ) -> CanonicalObject | None:
        matches = self.lookup.get((ordinal, role, row, column), ())
        return matches[0] if len(matches) == 1 else None

    def observe(self, block: Paragraph | Table, mapped: Windows) -> None:
        if isinstance(block, Table):
            self._table(block, mapped)
            return
        parent = self._unique(block.ordinal, "block")
        if not parent or (parent.object_type == "heading") != bool(block.heading_level):
            return
        if not _matches(
            parent, block.text, style_id=block.style_id, style_name=block.style_name
        ):
            return
        self._prose(parent, mapped, MappingTier.NATIVE_LINEAGE)
        child = self._unique(block.ordinal, "text_span")
        if (
            child
            and child.attributes.get("block_id") == parent.object_id
            and _matches(child, block.text, block_id=parent.object_id, span_ordinal=1)
        ):
            self._prose(child, mapped, MappingTier.DETERMINISTIC_CROSSWALK)

    def _prose(self, item: CanonicalObject, mapped: Windows, tier: MappingTier) -> None:
        expected = _object_extent(item)
        for window, record in mapped:
            unit = expected.units[0].model_copy(
                update={"start": window.start, "end": window.end}
            )
            covered = CanonicalExtent.build(
                extent_kind=expected.extent_kind, units=(unit,)
            )
            self._edge(record, item, expected, covered, tier)

    def _table(self, block: Table, mapped: Windows) -> None:
        if not block.valid_grid or not block.cells:
            return
        table = self._unique(block.ordinal, "table")
        values = [[""] * block.width for _ in range(block.cells[-1].row)]
        for cell in block.cells:
            if cell.v_merge != "continue":
                values[cell.row - 1][cell.column - 1] = cell.text
        rows = [" | ".join(row) for row in values]
        if not table or not _matches(table, "\n".join(rows), nested=False):
            return
        if (
            table.attributes.get("row_count") != len(rows)
            or table.attributes.get("column_count") != block.width
            or table.attributes.get("physical_cell_count") != len(block.cells)
        ):
            return

        # Prove a one-to-one physical grid before projecting any logical
        # identity. In particular, a continuation cannot pick its own origin.
        objects: list[CanonicalObject] = []
        footprints: list[PhysicalCellFootprint] = []
        groups: dict[Position, list[int]] = defaultdict(list)
        by_row: dict[int, list[int]] = defaultdict(list)
        for i, cell in enumerate(block.cells):
            obj = self._unique(block.ordinal, "cell", cell.row, cell.column)
            coords = {
                "table_id": table.object_id,
                "row": cell.row,
                "column": cell.column,
                "physical_cell_index": cell.physical_cell_index,
                "grid_span": cell.grid_span,
                "v_merge": cell.v_merge,
            }
            if not obj or not _matches(obj, cell.text, **coords):
                return
            group = groups[cell.origin_row, cell.column]
            group.append(i)
            by_row[cell.row].append(i)
            objects.append(obj)
            origin_id = objects[group[0]].object_id
            if any(
                type(obj.attributes.get(k)) is not type(v) or obj.attributes[k] != v
                for k, v in coords.items()
            ):
                return
            if obj.attributes.get("merged_cell_origin_physical_id") != origin_id:
                return
            footprints.append(
                PhysicalCellFootprint(
                    physical_cell_id=obj.object_id,
                    table_id=table.object_id,
                    row=cell.row,
                    column=cell.column,
                    grid_span=cell.grid_span,
                    v_merge=cell.v_merge,
                    merge_origin_physical_cell_id=origin_id
                    if cell.v_merge != "none"
                    else None,
                )
            )

        units = [
            ExtentUnit(
                unit_id=obj.object_id,
                coordinate_system="ooxml-physical-cell-v1",
                coordinates=_locator(obj).coordinates,
            )
            for obj in objects
        ]

        def project(item: CanonicalObject, indices: list[int]) -> None:
            expected = CanonicalExtent.build(
                extent_kind="physical_cell_union",
                units=tuple(units[i] for i in indices),
            )
            for window, record in mapped:
                if window.end <= indices[0] or window.start > indices[-1]:
                    continue
                present = [i for i in indices if window.start <= i < window.end]
                if present:
                    covered = CanonicalExtent.build(
                        extent_kind=expected.extent_kind,
                        units=tuple(units[i] for i in present),
                    )
                    self._edge(
                        record,
                        item,
                        expected,
                        covered,
                        MappingTier.NATIVE_LINEAGE
                        if item.object_type == "cell"
                        else MappingTier.DETERMINISTIC_CROSSWALK,
                        tuple(footprints[i] for i in present),
                    )

        project(table, list(range(len(objects))))
        for i, obj in enumerate(objects):
            project(obj, [i])
        for row, indices in by_row.items():
            for kind, role in (("physical", "row"), ("logical", "logical_row")):
                obj = self._unique(block.ordinal, role, row)
                if obj and _matches(
                    obj, rows[row - 1], table_id=table.object_id, row=row, row_kind=kind
                ):
                    project(obj, indices)
        for (row, column), indices in groups.items():
            obj = self._unique(block.ordinal, "logical_cell", row, column)
            if (
                obj
                and _matches(
                    obj,
                    block.cells[indices[0]].text,
                    table_id=table.object_id,
                    row=row,
                    column=column,
                    logical=True,
                )
                and _verified_group(obj, [objects[i] for i in indices])
            ):
                project(obj, indices)

    def _edge(
        self,
        record: RuntimeChunkRecord,
        item: CanonicalObject,
        expected: CanonicalExtent,
        covered: CanonicalExtent,
        tier: MappingTier,
        footprints: tuple[PhysicalCellFootprint, ...] = (),
    ) -> None:
        assert record.native_lineage is not None and item.canonical_value is not None
        self.edges.append(
            ProvenanceEdge.build(
                native_chunk_id=record.native_chunk_id,
                canonical_object_id=item.object_id,
                canonical_locator=_locator(item),
                mapping_tier=tier,
                expected_extent=expected,
                covered_extent=covered,
                coverage_status=(
                    ProvenanceCoverageStatus.COMPLETE
                    if expected.extent_digest == covered.extent_digest
                    else ProvenanceCoverageStatus.PARTIAL
                ),
                source_sha256=record.native_lineage.source_sha256,
                native_content_sha256=record.content_sha256,
                native_lineage_sha256=record.native_lineage.lineage_sha256,
                canonical_value_sha256=hashlib.sha256(
                    item.canonical_value.encode()
                ).hexdigest(),
                physical_cell_footprint=footprints,
                reason_code="verified_ooxml_coordinate_and_witness",
            )
        )

    def reverse_records(
        self,
    ) -> tuple[tuple[CanonicalMappingRecord, ...], tuple[MappingDiagnostic, ...]]:
        by_object = defaultdict(list)
        for edge in self.edges:
            by_object[edge.canonical_object_id].append(edge)
        ambiguous = {
            obj.object_id
            for candidates in self.lookup.values()
            if len(candidates) > 1
            for obj in candidates
        }
        records = []
        diagnostics = []
        for item in self.objects:
            edges = by_object[item.object_id]
            # Native windows exhaust each admitted block. Unsupported proof
            # is unknown, not proof that an item is absent from the index.
            if not edges:
                diagnostics.append(
                    MappingDiagnostic(
                        canonical_object_id=item.object_id,
                        status=MappingDiagnosticStatus.UNSUPPORTED,
                        mapping_tier_attempted=MappingTier.DETERMINISTIC_CROSSWALK,
                        reason_code=(
                            "ambiguous_ooxml_locator"
                            if item.object_id in ambiguous
                            else "unverified_ooxml_extent"
                        ),
                        diagnostics={"object_type": item.object_type.value},
                    )
                )
            records.append(
                CanonicalMappingRecord.build(
                    canonical_object_id=item.object_id,
                    expected_extent=edges[0].expected_extent
                    if edges
                    else _object_extent(item),
                    reverse_mapping_status=(
                        ReverseMappingStatus.COMPLETE
                        if edges
                        else ReverseMappingStatus.UNSUPPORTED
                    ),
                    native_chunk_ids=tuple(edge.native_chunk_id for edge in edges),
                )
            )
        return tuple(records), tuple(diagnostics)


def _verified_group(logical: CanonicalObject, physical: list[CanonicalObject]) -> bool:
    origin = physical[0]
    row = origin.attributes["row"]
    column = origin.attributes["column"]
    width = origin.attributes["grid_span"]
    expected_cells = [
        {"row": r, "column": c}
        for r in range(row, row + len(physical))
        for c in range(column, column + width)
    ]
    if (
        logical.provenance.derived_from_object_ids
        != tuple(obj.object_id for obj in physical)
        or logical.attributes.get("origin_physical_cell_id") != origin.object_id
        or logical.attributes.get("table_id") != origin.attributes["table_id"]
        or logical.attributes.get("logical_row_start") != row
        or logical.attributes.get("logical_row_end") != row + len(physical) - 1
        or logical.attributes.get("logical_column_start") != column
        or logical.attributes.get("logical_column_end") != column + width - 1
        or len(logical.provenance.source_spans) != len(physical)
        or any(
            obj.attributes.get("logical_cell_id") != logical.object_id
            for obj in physical
        )
    ):
        return False
    for obj in [logical, *physical]:
        if (
            obj.attributes.get("column_span") != width
            or obj.attributes.get("row_span") != len(physical)
            or obj.attributes.get("covered_logical_coordinates") != expected_cells
        ):
            return False
    for span, obj in zip(
        logical.provenance.source_spans[1:], physical[1:], strict=True
    ):
        coords = _locator(obj).coordinates
        expected = {
            key: coords[key]
            for key in (
                "body_ordinal",
                "table_id",
                "row",
                "column",
                "physical_cell_index",
            )
        }
        if canonical_json(span) != canonical_json(
            SourceSpan(part=PART, coordinates=expected)
        ):
            return False
    return True
