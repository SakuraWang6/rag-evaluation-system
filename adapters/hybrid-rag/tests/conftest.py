"""DOCX fixtures with sidecars from the platform canonicalizer."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from rag_eval.authoring.canonical import DocxCanonicalizer
from rag_eval.contracts.benchmark import native_canonical_catalog_bytes
from rag_eval.contracts.canonical import CanonicalDocument
from rag_eval.contracts.native import OriginalDocumentV2

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _cell(value: str, properties: str = "") -> str:
    return (
        f"<w:tc><w:tcPr>{properties}</w:tcPr>"
        f"<w:p><w:r><w:t>{value}</w:t></w:r></w:p></w:tc>"
    )


_HEADER = _cell("Revenue", '<w:gridSpan w:val="2"/>')
_ORIGIN = _cell("Asia", '<w:vMerge w:val="restart"/>')
_CONTINUATION = _cell("", "<w:vMerge/>")
_TABLE = f"""
<w:tbl>
  <w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>
  <w:tr><w:trPr><w:tblHeader/></w:trPr>{_HEADER}</w:tr>
  <w:tr>{_ORIGIN}{_cell("99")}</w:tr>
  <w:tr>{_CONTINUATION}{_cell("100")}</w:tr>
</w:tbl>"""
_DUPLICATE = "<w:p><w:r><w:t>重复</w:t><w:tab/><w:t>42</w:t></w:r></w:p>"
_BODY = f"""
<w:p><w:pPr><w:pStyle w:val="H"/></w:pPr><w:r><w:t>Report</w:t></w:r></w:p>
<w:p/>{_DUPLICATE}
{_TABLE}
{_DUPLICATE}
<w:p><w:r><w:t>abcdefghi</w:t></w:r></w:p>"""


def _stage(root: Path, body: str) -> OriginalDocumentV2:
    source = root / "original.docx"
    with zipfile.ZipFile(source, "w") as package:
        package.writestr(
            zipfile.ZipInfo("word/document.xml"),
            f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>',
        )
        package.writestr(
            zipfile.ZipInfo("word/styles.xml"),
            f'<w:styles xmlns:w="{_W}"><w:style w:styleId="H">'
            '<w:name w:val="Heading 1"/></w:style></w:styles>',
        )
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    built = DocxCanonicalizer().canonicalize(
        source_path=source,
        output_root=root / "snapshot",
        source_sha256=digest,
        configuration_digest="b" * 64,
    )
    canonical = CanonicalDocument.model_validate(
        {
            "manifest": json.loads(built.contract_manifest_path.read_bytes()),
            "objects": [
                json.loads(line)
                for line in built.contract_objects_path.read_bytes().splitlines()
            ],
            "relations": [
                json.loads(line)
                for line in built.contract_relations_path.read_bytes().splitlines()
            ],
        }
    )
    catalog = root / "catalog.jsonl"
    catalog.write_bytes(native_canonical_catalog_bytes(canonical))
    return OriginalDocumentV2(
        document_id=canonical.manifest.document_id,
        source_path=source.name,
        original_name=source.name,
        source_sha256=digest,
        canonical_catalog_path=catalog.name,
        canonical_catalog_sha256=hashlib.sha256(catalog.read_bytes()).hexdigest(),
    )


@pytest.fixture
def staged_docx(tmp_path: Path) -> tuple[OriginalDocumentV2, Path]:
    return _stage(tmp_path, _BODY), tmp_path


@pytest.fixture
def orphan_merge(tmp_path: Path) -> tuple[OriginalDocumentV2, Path]:
    return _stage(tmp_path, _TABLE.replace(_ORIGIN, _cell("Asia"))), tmp_path
