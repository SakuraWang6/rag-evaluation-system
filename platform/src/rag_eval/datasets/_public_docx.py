"""Deterministic DOCX projection and checked source-to-OOXML coordinates."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from lxml import etree
from pydantic import BaseModel, ConfigDict

from rag_eval.contracts.canonical import (
    CanonicalObject,
    CanonicalObjectType,
    SourceSpan,
)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_CONTENT_TYPES = b"""<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""
_RELATIONSHIPS = b"""<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""


class ImportIssue(ValueError):
    """A stable exclusion reason for a source document or individual question."""


def is_utf8_text(value: Any) -> bool:
    # JSON permits lone surrogate escapes that XML and the UTF-8 ledger cannot encode.
    return isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)


class SourceMapping(BaseModel):
    """Pointer relative to the source record, with a Canonical structural witness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_path: str
    source_uid: str | None
    object_id: str
    object_type: CanonicalObjectType
    span: SourceSpan
    witness_sha256: str


@dataclass(frozen=True)
class _Origin:
    path: str
    text: str
    uid: str | None = None


def _compact(text: str) -> str:
    # The DOCX canonicalizer collapses Word whitespace in every paragraph.
    return re.sub(r"[ \t\r\n]+", " ", text).strip()


def _write_text(parent: etree._Element, text: str, *, bold: bool = False) -> None:
    run = etree.SubElement(etree.SubElement(parent, _W + "p"), _W + "r")
    if bold:
        etree.SubElement(etree.SubElement(run, _W + "rPr"), _W + "b")
    node = etree.SubElement(run, _W + "t")
    node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    try:
        node.text = text
    except ValueError as exc:
        raise ImportIssue("invalid_xml_character") from exc


class DocxProjection:
    """Build the positional index while writing, never by searching document text."""

    def __init__(self) -> None:
        self.document = etree.Element(_W + "document", nsmap={"w": _W[1:-1]})
        self.body = etree.SubElement(self.document, _W + "body")
        # Direct body objects have row = column = 0. Logical cells are one-based.
        self.origins: dict[tuple[int, int, int], _Origin] = {}
        self.paragraphs: dict[str, str] = {}

    def paragraph(
        self, path: str, text: str, uid: str | None = None, *, bold: bool = False
    ) -> None:
        if not isinstance(text, str):
            raise ImportIssue("invalid_paragraph")
        if text.strip():
            self.origins[len(self.body), 0, 0] = _Origin(path, _compact(text), uid)
            self.paragraphs[path] = text
            _write_text(self.body, text, bold=bold)

    def table(self, data: dict[str, Any]) -> None:
        rows = data.get("table")
        if (
            not isinstance(rows, list)
            or not rows
            or not isinstance(rows[0], list)
            or not rows[0]
        ):
            raise ImportIssue("missing_table")
        width = len(rows[0])
        if any(not isinstance(row, list) or len(row) != width for row in rows):
            raise ImportIssue("irregular_table")
        if any(type(value) not in (str, int, Decimal) for row in rows for value in row):
            raise ImportIssue("invalid_cell")
        headers = data.get("header_rows", 1)
        if type(headers) is not int or not 1 <= headers < len(rows):
            raise ImportIssue("missing_header")
        if not any(str(value).strip() for row in rows[:headers] for value in row):
            raise ImportIssue("missing_header")
        uid = data["uid"]
        ordinal = len(self.body)
        table = etree.SubElement(self.body, _W + "tbl")
        etree.SubElement(table, _W + "tblPr")
        grid = etree.SubElement(table, _W + "tblGrid")
        for _ in range(width):
            etree.SubElement(
                grid, _W + "gridCol", {_W + "w": str(max(1, 9000 // width))}
            )
        values = [[_compact(str(value)) for value in row] for row in rows]
        self.origins[ordinal, 0, 0] = _Origin(
            "/table/table", "\n".join(" | ".join(row) for row in values), uid
        )
        for r, row in enumerate(rows):
            tr = etree.SubElement(table, _W + "tr")
            if r < headers:
                etree.SubElement(etree.SubElement(tr, _W + "trPr"), _W + "tblHeader")
            for c, value in enumerate(row):
                self.origins[ordinal, r + 1, c + 1] = _Origin(
                    f"/table/table/{r}/{c}", values[r][c], uid
                )
                _write_text(
                    etree.SubElement(tr, _W + "tc"), str(value), bold=r < headers
                )

    @property
    def content(self) -> str:
        # Family evidence consists of prose and table rows. Keep headings in
        # the DOCX and crosswalk, but an empty section after a quotation is
        # removed must not change the fingerprint of the remaining prose.
        return "\n".join(
            origin.text
            for (_, row, _), origin in self.origins.items()
            if not row and "section_name" not in origin.path.split("/")
        )

    def package(self) -> bytes:
        members = {
            "[Content_Types].xml": _CONTENT_TYPES,
            "_rels/.rels": _RELATIONSHIPS,
            "word/document.xml": etree.tostring(
                self.document, encoding="UTF-8", xml_declaration=True
            ),
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, payload in sorted(members.items()):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, payload, compress_type=zipfile.ZIP_STORED)
        return buffer.getvalue()

    def crosswalk(
        self, objects: Iterable[CanonicalObject]
    ) -> tuple[tuple[SourceMapping, ...], dict[str, CanonicalObject]]:
        mappings = []
        by_path = {}
        for item in objects:
            if item.object_type not in (
                CanonicalObjectType.PARAGRAPH,
                CanonicalObjectType.CAPTION,
                CanonicalObjectType.TABLE,
                CanonicalObjectType.LOGICAL_CELL,
            ):
                continue
            span = item.provenance.source_spans[0]
            loc = span.coordinates
            key = (loc["body_ordinal"], loc.get("row", 0), loc.get("column", 0))
            origin = self.origins.get(key)
            if (
                origin is None
                or origin.path in by_path
                or span.part != "word/document.xml"
                or item.canonical_value != origin.text
            ):
                raise ImportIssue("crosswalk_mismatch")
            by_path[origin.path] = item
            mappings.append(
                SourceMapping(
                    source_path=origin.path,
                    source_uid=origin.uid,
                    object_id=item.object_id,
                    object_type=item.object_type,
                    span=span,
                    witness_sha256=hashlib.sha256(origin.text.encode()).hexdigest(),
                )
            )
        if len(self.origins) != len(by_path):
            raise ImportIssue("crosswalk_mismatch")
        return tuple(mappings), by_path


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _surviving_text(record: dict[str, Any], dataset: str) -> Iterable[Any]:
    """Read known source fields independently. Never traverse questions or Gold."""
    yield record.get("title")
    if dataset == "qasper":
        yield record.get("abstract")
        sections = record.get("full_text")
        if isinstance(sections, dict):
            for texts in _items(sections.get("paragraphs")):
                yield from _items(texts)
        else:
            for section in _items(sections):
                if isinstance(section, dict):
                    yield from _items(section.get("paragraphs"))
        return

    table = record["table"]
    for obj in (record, table):
        for field in ("title", "unit", "scale", "currency", "period"):
            if obj is record and field == "title":
                continue
            value = obj.get(field)
            if value and type(value) in (str, int, Decimal):
                yield str(value)
    for row in _items(table.get("table")):
        if isinstance(row, list) and all(type(v) in (str, int, Decimal) for v in row):
            yield " | ".join(_compact(str(v)) for v in row)
    for paragraph in _items(record.get("paragraphs")):
        if isinstance(paragraph, dict):
            yield paragraph.get("text")


def recovered_text(record: dict[str, Any], dataset: str) -> str:
    return "\n".join(
        _compact(text)
        for text in _surviving_text(record, dataset)
        if is_utf8_text(text) and text.strip()
    )


def project(record: dict[str, Any], dataset: str) -> DocxProjection:
    doc = DocxProjection()
    if record.get("title"):
        doc.paragraph("/title", record["title"], bold=True)
    if dataset == "qasper":
        if record.get("abstract"):
            doc.paragraph("/abstract", record["abstract"])
        sections = record.get("full_text", [])
        columnar = isinstance(sections, dict)
        if columnar:
            names, texts = sections.get("section_name"), sections.get("paragraphs")
            if (
                not isinstance(names, list)
                or not isinstance(texts, list)
                or len(names) != len(texts)
            ):
                raise ImportIssue("invalid_sections")
            sections = [
                {"section_name": name, "paragraphs": paragraphs}
                for name, paragraphs in zip(names, texts, strict=True)
            ]
        if not isinstance(sections, list):
            raise ImportIssue("invalid_sections")
        for i, section in enumerate(sections):
            if not isinstance(section, dict) or not isinstance(
                section.get("paragraphs"), list
            ):
                raise ImportIssue("invalid_sections")
            prefix = f"/full_text/{i}"
            if section.get("section_name"):
                path = (
                    f"/full_text/section_name/{i}"
                    if columnar
                    else f"{prefix}/section_name"
                )
                doc.paragraph(path, section["section_name"], bold=True)
            for j, text in enumerate(section["paragraphs"]):
                path = (
                    f"/full_text/paragraphs/{i}/{j}"
                    if columnar
                    else f"{prefix}/paragraphs/{j}"
                )
                doc.paragraph(path, text)
    else:
        # Context metadata is visible. Question-specific scales and derivations
        # belong exclusively to the answer side.
        for prefix, obj in (("", record), ("/table", record["table"])):
            for field in ("title", "unit", "scale", "currency", "period"):
                if obj.get(field) and (prefix or field != "title"):
                    if type(obj[field]) not in (str, int, Decimal):
                        raise ImportIssue("invalid_context_label")
                    doc.paragraph(f"{prefix}/{field}", str(obj[field]))
        doc.table(record["table"])
        paragraphs = record.get("paragraphs", [])
        if not isinstance(paragraphs, list):
            raise ImportIssue("invalid_paragraph")
        for i, paragraph in enumerate(paragraphs):
            if not isinstance(paragraph, dict):
                raise ImportIssue("invalid_paragraph")
            uid = paragraph.get("uid")
            if uid is not None and not isinstance(uid, str):
                raise ImportIssue("invalid_paragraph")
            doc.paragraph(f"/paragraphs/{i}/text", paragraph.get("text"), uid)
    if not doc.origins:
        raise ImportIssue("empty_document")
    return doc
