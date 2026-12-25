"""Read the DOCX itself. No catalog data enters parsing or chunk boundaries."""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from lxml import etree

PART = "word/document.xml"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_SPECIAL = {
    W + "tab": " ",
    W + "br": " ",
    W + "cr": " ",
    W + "softHyphen": "-",
    W + "noBreakHyphen": "-",
}


@dataclass(frozen=True)
class Paragraph:
    ordinal: int
    text: str
    style_id: str
    style_name: str
    heading_level: int | None


@dataclass(frozen=True)
class Cell:
    row: int
    column: int
    physical_cell_index: int
    grid_span: int
    v_merge: Literal["none", "restart", "continue"]
    origin_row: int
    text: str

    @property
    def rendered(self) -> str:
        # A continued or empty physical cell must have a visible footprint
        # in the actual chunk, including when a boundary precedes it.
        return self.text or ("↑" if self.v_merge == "continue" else "∅")


@dataclass(frozen=True)
class Table:
    ordinal: int
    width: int
    cells: tuple[Cell, ...]
    valid_grid: bool


def _xml(package: zipfile.ZipFile, part: str) -> etree._Element:
    if package.namelist().count(part) != 1:
        raise ValueError(f"missing or non-unique DOCX part {part}")
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with package.open(part) as stream:
        tree = etree.parse(stream, parser)
    if tree.docinfo.doctype:
        raise ValueError("DOCTYPE is not supported in DOCX")
    return tree.getroot()


def _text(paragraph: etree._Element) -> str:
    rendered = "".join(
        (elem.text or "") if elem.tag == W + "t" else _SPECIAL.get(elem.tag, "")
        for elem in paragraph.iter()
    )
    return re.sub(r"[ \t\r\n]+", " ", rendered).strip()


def _table(ordinal: int, table: etree._Element) -> Table:
    grid_width = len(table.findall(f"{W}tblGrid/{W}gridCol"))
    width = grid_width
    valid = table.find(f".//{W}tbl") is None
    cells: list[Cell] = []
    active: dict[int, Cell] = {}
    for row, tr in enumerate(table.findall(W + "tr"), 1):
        if any(
            tr.find(f"{W}trPr/{W}{name}") is not None
            for name in ("gridBefore", "gridAfter")
        ):
            valid = False
        following: dict[int, Cell] = {}
        column = 1
        for index, tc in enumerate(tr.findall(W + "tc"), 1):
            span = tc.find(f"{W}tcPr/{W}gridSpan")
            merge = tc.find(f"{W}tcPr/{W}vMerge")
            kind = merge.get(W + "val", "continue") if merge is not None else "none"
            if merge is not None and kind not in {"restart", "continue"}:
                valid, kind = False, "none"
            origin = active.get(column) if kind == "continue" else None
            width_raw = span.get(W + "val", "") if span is not None else "1"
            if not width_raw.isdecimal() or int(width_raw) < 1:
                valid, width_raw = False, "1"
            size = origin.grid_span if origin and span is None else int(width_raw)
            if not grid_width and (size != 1 or kind != "none"):
                valid = False
            if tc.find(f"{W}tcPr/{W}hMerge") is not None:
                valid = False
            text = " ".join(filter(None, map(_text, tc.findall(W + "p"))))
            if kind == "continue" and (not origin or origin.grid_span != size or text):
                valid = False
            cell = Cell(
                row,
                column,
                index,
                size,
                kind,
                origin.origin_row if origin else row,
                text,
            )
            cells.append(cell)
            if kind != "none":
                following[column] = cell
            column += size
        width = width or column - 1
        if column - 1 != width or column == 1:
            valid = False
        active = following
    return Table(ordinal, width, tuple(cells), valid)


def parse_docx(payload: bytes) -> Iterator[Paragraph | Table]:
    with zipfile.ZipFile(io.BytesIO(payload)) as package:
        document = _xml(package, PART)
        bodies = document.findall(W + "body")
        if document.tag != W + "document" or len(bodies) != 1:
            raise ValueError("missing or non-unique DOCX document body")
        body = bodies[0]
        styles = {}
        if "word/styles.xml" in package.namelist():
            for style in _xml(package, "word/styles.xml").findall(W + "style"):
                key = style.get(W + "styleId")
                name = style.find(W + "name")
                if key and name is not None:
                    if key in styles:
                        raise ValueError("ambiguous DOCX style")
                    styles[key] = name.get(W + "val") or key
        for ordinal, node in enumerate(body):
            if node.tag == W + "p" and (text := _text(node)):
                style = node.find(f"{W}pPr/{W}pStyle")
                key = style.get(W + "val", "") if style is not None else ""
                name = styles.get(key, key or "Normal")
                match = re.search(
                    r"heading([1-9])", (key + name).lower().replace(" ", "")
                )
                yield Paragraph(
                    ordinal, text, key, name, int(match[1]) if match else None
                )
            elif node.tag == W + "tbl":
                yield _table(ordinal, node)


@dataclass(frozen=True)
class Window:
    """Half-open range of code points in prose or physical cells in a table."""

    start: int
    end: int
    text: str


def windows(block: Paragraph | Table, size: int, overlap: int) -> Iterator[Window]:
    if isinstance(block, Paragraph):
        for start in range(0, len(block.text), size - overlap):
            end = min(start + size, len(block.text))
            yield Window(start, end, block.text[start:end])
            if end == len(block.text):
                break
        return

    # Snap boundaries inward to keep cells intact. Retain the longest
    # suffix within the overlap budget that leaves room for the next cell.
    cells = block.cells
    start = 0
    while start < len(cells):
        end = start + 1
        parts = [cells[start].rendered]
        used = len(parts[0])
        while end < len(cells):
            separator = " | " if cells[end].row == cells[end - 1].row else "\n"
            part = separator + cells[end].rendered
            if used + len(part) > size:
                break
            parts.append(part)
            used += len(part)
            end += 1
        yield Window(start, end, "".join(parts))
        if end == len(cells):
            break
        new_start = end
        suffix = 0
        separator_size = 3 if cells[end].row == cells[end - 1].row else 1
        limit = min(overlap, size - len(cells[end].rendered) - separator_size)
        while new_start > start + 1:
            previous = cells[new_start - 1]
            if new_start < end:
                suffix += 3 if cells[new_start].row == previous.row else 1
            suffix += len(previous.rendered)
            if suffix > limit:
                break
            new_start -= 1
        start = new_start
