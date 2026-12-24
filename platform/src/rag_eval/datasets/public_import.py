"""Import reviewed QASPER and TAT-QA JSON into immutable one-DOCX Releases.

These are platform projections. The source bytes, conversion policy, coordinates,
custodian and losses remain auditable independently of any suite partition.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
)

from rag_eval.authoring.canonical import DocxCanonicalizer
from rag_eval.canonical.conformance import CanonicalConformanceSuite
from rag_eval.contracts.canonical import CanonicalObject, canonical_json
from rag_eval.datasets._derivation import DimensionConflict
from rag_eval.datasets._public_batch import staged_import
from rag_eval.datasets._public_docx import (
    DocxProjection,
    ImportIssue,
    SourceMapping,
    is_utf8_text,
    project,
    recovered_text,
)
from rag_eval.datasets._public_gold import project_gold
from rag_eval.datasets.families import has_document_family
from rag_eval.datasets.formal import FormalDatasetReleaseService, benchmark_answer
from rag_eval.datasets.projection_policy import PUBLIC_PROJECTION_VERSION
from rag_eval.datasets.public_release import (
    PublicCase,
    projection_dataset_id,
    publish_public_release,
)
from rag_eval.storage.atomic import atomic_write_bytes

_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _ImportModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class PublicSourceMetadata(_ImportModel):
    dataset: Literal["qasper", "tatqa"]
    revision: _RequiredText
    source_sha256: _Digest
    license: _RequiredText
    distribution_terms: _RequiredText
    source_split: _RequiredText
    annotations_available: StrictBool
    reviewer: _RequiredText
    synthetic: StrictBool


class ImportExclusionRecord(_ImportModel):
    source_id: str
    question_id: str | None
    reason: str
    evidence_paths: tuple[str, ...] = ()


class ProjectedSource(_ImportModel):
    """Grouping evidence survives the exclusion of every question in a source."""

    source_id: str
    family_id: str | None
    aliases: tuple[str, ...]
    title: str
    content: str
    paragraph_uids: tuple[str, ...]

    @property
    def observed_content(self) -> str:
        return self.content


class IncompleteSource(ProjectedSource):
    """Recoverable links cannot stand in for a complete document projection."""

    content: Literal[""] = ""
    recovered_text: str

    @property
    def observed_content(self) -> str:
        return self.recovered_text


class ImportedDocument(ProjectedSource):
    document_id: str
    release_id: str
    release_digest: _Digest
    source_digest: _Digest
    canonical_digest: _Digest
    conformance_digest: _Digest
    conversion_digest: _Digest
    mapping: tuple[SourceMapping, ...]
    mapping_digest: _Digest
    question_ids: dict[str, str]
    case_count: int = Field(gt=0)


class PublicImportResult(_ImportModel):
    converter: Literal[PUBLIC_PROJECTION_VERSION]
    metadata: PublicSourceMetadata
    documents: tuple[ImportedDocument, ...]
    excluded_sources: tuple[IncompleteSource | ProjectedSource, ...]
    exclusions: tuple[ImportExclusionRecord, ...]
    exclusion_counts: dict[str, int]
    needs_review: tuple[ImportExclusionRecord, ...]
    document_count: int
    case_count: int
    digest: _Digest


def _digest(payload: object) -> str:
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def _conversion_digest(metadata: PublicSourceMetadata, source_id: str) -> str:
    return _digest(
        [PUBLIC_PROJECTION_VERSION, metadata.model_dump(mode="json"), source_id]
    )


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate source JSON key")
    return result


def _records(
    source: bytes, metadata: PublicSourceMetadata
) -> dict[str, dict[str, Any]]:
    if hashlib.sha256(source).hexdigest() != metadata.source_sha256:
        raise ValueError("public dataset source checksum mismatch")
    data = json.loads(source, parse_float=Decimal, object_pairs_hook=_unique_keys)
    if metadata.dataset == "qasper" and isinstance(data, dict):
        if "qas" in data and "id" in data:
            data = [data]
        else:
            if any(
                not isinstance(record, dict) or record.get("id", key) != key
                for key, record in data.items()
            ):
                raise ValueError("invalid or conflicting QASPER paper identity")
            data = [dict(record, id=key) for key, record in data.items()]
    if (
        not isinstance(data, list)
        or not data
        or any(not isinstance(item, dict) for item in data)
    ):
        raise ValueError("expected non-empty public dataset records")
    records = {}
    for record in data:
        table = record.get("table")
        if (
            "qas" in record
            and "questions" in record
            and isinstance(table, dict)
            and "uid" in table
        ):
            raise ValueError(
                "ambiguous public dataset identity: mixed QASPER and TAT-QA record"
            )
        if metadata.dataset == "qasper":
            source_id = record.get("id")
        else:
            source_id = table.get("uid") if isinstance(table, dict) else None
        if not is_utf8_text(source_id) or not source_id.strip() or source_id in records:
            raise ValueError("missing or duplicate source document ID")
        records[source_id] = record
    return records


def _questions(record: dict[str, Any], dataset: str) -> list[dict[str, Any]]:
    items = record.get("qas" if dataset == "qasper" else "questions", [])
    if dataset == "qasper" and isinstance(items, dict):
        # Hugging Face's columnar variant has one list per field.
        if not isinstance(items.get("question"), list):
            raise ImportIssue("missing_question_column")
        size = len(items["question"])
        if any(not isinstance(col, list) or len(col) != size for col in items.values()):
            raise ImportIssue("misaligned_question_fields")
        items = [{k: v[i] for k, v in items.items()} for i in range(size)]
    if not isinstance(items, list) or any(not isinstance(q, dict) for q in items):
        raise ImportIssue("invalid_question_list")
    return items


class _QuestionBatch(NamedTuple):
    questions: dict[str, list[dict[str, Any]]]
    exclusions: tuple[ImportExclusionRecord, ...]
    case_count: int


def _question_batch(records: dict[str, dict[str, Any]], dataset: str) -> _QuestionBatch:
    """Check every container before publishing even the first private Release."""
    parsed = {}
    damaged = {}
    for source_id, record in sorted(records.items()):
        try:
            if not is_utf8_text(json.dumps(record, ensure_ascii=False, default=str)):
                raise ImportIssue("invalid_source_encoding")
            parsed[source_id] = _questions(record, dataset)
        except ImportIssue as exc:
            damaged[source_id] = str(exc)
    # Only readable containers have an auditable number of questions. A
    # broken one is a source-level loss, never a guessed set of case IDs.
    count = sum(map(len, parsed.values()))
    if not damaged:
        return _QuestionBatch(parsed, (), count)

    losses = []
    for source_id in sorted(records):
        if questions := parsed.get(source_id):
            losses.extend(
                ImportExclusionRecord(
                    source_id=source_id,
                    question_id=f"index:{i}",
                    reason="batch_rejected",
                )
                for i in range(len(questions))
            )
        else:
            losses.append(
                ImportExclusionRecord(
                    source_id=source_id,
                    question_id=None,
                    reason=damaged.get(source_id, "missing_questions"),
                )
            )
    return _QuestionBatch({}, tuple(losses), count)


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def _disclosed(question: str, value: str) -> bool:
    candidate = _normalized(value)
    if not candidate:
        return False
    if len(candidate) >= 3:
        return candidate in _normalized(question)
    # Short answers such as "no" or "17" can occur inside words or years.
    tokens = unicodedata.normalize("NFKC", question).casefold()
    return (
        re.search(r"(?<![a-z0-9])" + re.escape(candidate) + r"(?![a-z0-9])", tokens)
        is not None
    )


def _paragraph_uids(record: dict[str, Any], dataset: str) -> tuple[str, ...]:
    paragraphs = record.get("paragraphs")
    if dataset != "tatqa" or not isinstance(paragraphs, list):
        return ()
    return tuple(
        p["uid"]
        for p in paragraphs
        if isinstance(p, dict) and is_utf8_text(p.get("uid")) and p["uid"].strip()
    )


def _source_record(
    record: dict[str, Any], source_id: str, dataset: str, projection: DocxProjection
) -> ProjectedSource:
    family_id = source_id if dataset == "qasper" else record.get("report_id")
    aliases = record.get("family_aliases", [])
    if not isinstance(aliases, list) or any(
        not is_utf8_text(a) or not a.strip() for a in aliases
    ):
        raise ImportIssue("invalid_family_aliases")
    if family_id is not None and not is_utf8_text(family_id):
        raise ImportIssue("invalid_family_id")
    return ProjectedSource(
        source_id=source_id,
        family_id=family_id,
        aliases=tuple(sorted(set(aliases))),
        title=record.get("title") or "",
        content=projection.content,
        paragraph_uids=_paragraph_uids(record, dataset),
    )


def _case_id(qid: str) -> str:
    return qid if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", qid) else "q-" + _digest(qid)


def _cases(
    metadata: PublicSourceMetadata,
    source_id: str,
    record: dict[str, Any],
    questions: list[dict[str, Any]],
    projection: DocxProjection,
    objects: dict[str, CanonicalObject],
    exclusions: list[ImportExclusionRecord],
) -> tuple[tuple[PublicCase, ...], dict[str, str]]:
    cases = []
    question_ids = {}
    id_field = "question_id" if metadata.dataset == "qasper" else "uid"
    ids = [str(q.get(id_field) or "") for q in questions]
    id_counts = Counter(map(_case_id, ids))
    texts = [_normalized(str(q.get("question") or "")) for q in questions]
    text_counts = Counter(texts)
    for index, (q, qid, text) in enumerate(zip(questions, ids, texts, strict=True)):
        try:
            if not metadata.annotations_available:
                raise ImportIssue("missing_gold")
            if (
                not isinstance(q.get(id_field), str)
                or not qid.strip()
                or not text
                or not isinstance(q["question"], str)
            ):
                raise ImportIssue("invalid_question")
            case_id = _case_id(qid)
            if id_counts[case_id] > 1 or text_counts[text] > 1:
                raise ImportIssue("duplicate_question")
            gold = project_gold(
                metadata.dataset, q, record, projection.paragraphs, objects
            )
            value = gold.answer.canonical
            values = value if isinstance(value, tuple) else (value,)
            if any(
                v and _disclosed(q["question"], v)
                for v in (*values, *gold.answer.accepted_values)
            ):
                raise ImportIssue("answer_leakage")
            cases.append(PublicCase(case_id=case_id, question=q["question"], gold=gold))
            question_ids[case_id] = qid
        except ImportIssue as exc:
            exclusions.append(
                ImportExclusionRecord(
                    source_id=source_id,
                    question_id=qid or f"index:{index}",
                    reason=str(exc),
                    evidence_paths=exc.paths
                    if isinstance(exc, DimensionConflict)
                    else (),
                )
            )
    return tuple(cases), question_ids


def _convert(
    service: FormalDatasetReleaseService,
    metadata: PublicSourceMetadata,
    source_id: str,
    record: dict[str, Any],
    questions: list[dict[str, Any]],
    exclusions: list[ImportExclusionRecord],
) -> ImportedDocument | None:
    projection = project(record, metadata.dataset)
    source = projection.package()
    docx_digest = hashlib.sha256(source).hexdigest()
    conversion_digest = _conversion_digest(metadata, source_id)
    identity = _source_record(record, source_id, metadata.dataset, projection)
    with TemporaryDirectory() as temp:
        path = Path(temp) / "source.docx"
        path.write_bytes(source)
        canonical = DocxCanonicalizer().canonicalize(
            source_path=path,
            output_root=path.parent,
            source_sha256=docx_digest,
            configuration_digest=conversion_digest,
        )
        with canonical.contract_objects_path.open("rb") as stream:
            mapping, objects = projection.crosswalk(
                CanonicalObject.model_validate_json(line) for line in stream
            )
        cases, question_ids = _cases(
            metadata, source_id, record, questions, projection, objects, exclusions
        )
        if not cases:
            return None
        release = publish_public_release(
            service,
            source=source,
            canonical=canonical,
            cases=cases,
            dataset_name=metadata.dataset,
            source_id=source_id,
            display_name=identity.title or source_id,
            release_version=metadata.revision,
            reviewer=metadata.reviewer,
        )
    return ImportedDocument(
        **identity.model_dump(),
        document_id=canonical.document_id,
        release_id=release.release_id,
        release_digest=release.release_digest,
        source_digest=docx_digest,
        canonical_digest=canonical.canonical_contract_digest,
        conformance_digest=canonical.conformance_digest,
        conversion_digest=conversion_digest,
        mapping=mapping,
        mapping_digest=_digest([item.model_dump(mode="json") for item in mapping]),
        question_ids=question_ids,
        case_count=len(cases),
    )


def _excluded_sources(
    records: dict[str, dict[str, Any]],
    dataset: str,
    admitted: tuple[ImportedDocument, ...],
) -> tuple[ProjectedSource, ...]:
    # Missing Gold does not erase an excerpt, alias or development exposure.
    excluded = []
    for source_id in sorted(records.keys() - {doc.source_id for doc in admitted}):
        record = records[source_id]
        try:
            excluded.append(
                _source_record(record, source_id, dataset, project(record, dataset))
            )
        except ImportIssue:
            # Preserve identity even when the DOCX cannot be projected.
            # Empty content is deliberately ineligible for family grouping.
            family = source_id if dataset == "qasper" else record.get("report_id")
            aliases = record.get("family_aliases")
            excluded.append(
                IncompleteSource(
                    source_id=source_id,
                    family_id=family if is_utf8_text(family) else None,
                    aliases=tuple(
                        sorted({a for a in aliases if is_utf8_text(a) and a.strip()})
                    )
                    if isinstance(aliases, list)
                    else (),
                    title=record["title"] if is_utf8_text(record.get("title")) else "",
                    recovered_text=recovered_text(record, dataset),
                    paragraph_uids=_paragraph_uids(record, dataset),
                )
            )
    return tuple(excluded)


def _review(
    dataset: str,
    documents: tuple[ProjectedSource, ...],
    exclusions: tuple[ImportExclusionRecord, ...],
) -> tuple[ImportExclusionRecord, ...]:
    return tuple(
        ImportExclusionRecord(
            source_id=doc.source_id,
            question_id=None,
            reason="unknown_document_family"
            if doc.content.strip()
            else "incomplete_source_projection",
        )
        for doc in documents
        if not doc.content.strip() or not has_document_family(dataset, doc)
    ) + tuple(
        e
        for e in exclusions
        if e.reason == "unverifiable_derivation"
        or (e.question_id is None and e.reason != "missing_questions")
    )


def import_public_dataset(
    service: FormalDatasetReleaseService,
    *,
    source: bytes,
    metadata: PublicSourceMetadata,
    review_digest: str | None = None,
) -> PublicImportResult:
    """Publish a complete reviewed batch. Even an excluded batch keeps its ledger."""
    metadata = PublicSourceMetadata.model_validate(metadata.model_dump())
    with staged_import(service) as staged:
        result = _prepare_import(staged, source, metadata)
        if review_digest is not None and result.digest != review_digest:
            raise ValueError(
                "review digest mismatch, review this source projection again"
            )
    return result


def _prepare_import(
    service: FormalDatasetReleaseService, source: bytes, metadata: PublicSourceMetadata
) -> PublicImportResult:
    records = _records(source, metadata)
    root = service.releases.root / "public-imports"
    atomic_write_bytes(root / "sources" / f"{metadata.source_sha256}.json", source)
    batch = _question_batch(records, metadata.dataset)
    documents = []
    exclusions = list(batch.exclusions)
    for source_id, questions in batch.questions.items():
        record = records[source_id]
        if not questions:
            exclusions.append(
                ImportExclusionRecord(
                    source_id=source_id, question_id=None, reason="missing_questions"
                )
            )
            continue
        try:
            doc = _convert(service, metadata, source_id, record, questions, exclusions)
        except ImportIssue as exc:
            for i, q in enumerate(questions):
                exclusions.append(
                    ImportExclusionRecord(
                        source_id=source_id,
                        question_id=str(
                            q.get("question_id") or q.get("uid") or f"index:{i}"
                        ),
                        reason=str(exc),
                    )
                )
        else:
            if doc:
                documents.append(doc)
    excluded_sources = _excluded_sources(records, metadata.dataset, tuple(documents))
    result = PublicImportResult(
        converter=PUBLIC_PROJECTION_VERSION,
        metadata=metadata,
        excluded_sources=excluded_sources,
        documents=tuple(documents),
        exclusions=tuple(exclusions),
        exclusion_counts=dict(Counter(item.reason for item in exclusions)),
        needs_review=_review(
            metadata.dataset, (*documents, *excluded_sources), tuple(exclusions)
        ),
        document_count=len(records),
        case_count=batch.case_count,
        digest="0" * 64,
    )
    digest = _digest(result.model_dump(mode="json", exclude={"digest"}))
    result = result.model_copy(update={"digest": digest})
    atomic_write_bytes(root / f"{digest}.json", result.model_dump_json().encode())
    return result


def load_pinned_import(
    service: FormalDatasetReleaseService, digest: str
) -> PublicImportResult:
    """Authenticate the import ledger alone for historical family recovery."""
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid public import digest")
    root = service.releases.root / "public-imports"
    try:
        result = PublicImportResult.model_validate_json(
            (root / f"{digest}.json").read_bytes()
        )
    except ValidationError:
        # Validation errors may include private source content.
        raise ValueError(
            f"invalid public import, review and reimport with {PUBLIC_PROJECTION_VERSION}"
        ) from None
    if (
        result.digest != digest
        or _digest(result.model_dump(mode="json", exclude={"digest"})) != digest
    ):
        raise ValueError("public import digest mismatch")
    return result


def verify_source_checksum(service: FormalDatasetReleaseService, checksum: str) -> None:
    """Stream the pinned source without decoding records from other partitions."""
    source = service.releases.root / "public-imports" / "sources" / f"{checksum}.json"
    if source.is_symlink() or not source.is_file():
        raise ValueError("missing or unsafe public dataset source")
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
            raise ValueError("public dataset source checksum mismatch")


def verify_public_import(
    service: FormalDatasetReleaseService, digest: str
) -> PublicImportResult:
    """Re-open the ledger, raw source and every formal Release before partitioning."""
    result = load_pinned_import(service, digest)
    root = service.releases.root / "public-imports"
    source = (root / "sources" / f"{result.metadata.source_sha256}.json").read_bytes()
    records = _records(source, result.metadata)
    dataset = result.metadata.dataset
    batch = _question_batch(records, dataset)
    if (
        result.document_count != len(records)
        or (
            batch.exclusions
            and (result.documents or result.exclusions != batch.exclusions)
        )
        or result.excluded_sources
        != _excluded_sources(records, dataset, result.documents)
        or result.needs_review
        != _review(
            dataset, (*result.documents, *result.excluded_sources), result.exclusions
        )
        or result.case_count != batch.case_count
        or result.case_count
        != sum(d.case_count for d in result.documents)
        + sum(e.question_id is not None for e in result.exclusions)
        or result.exclusion_counts != Counter(e.reason for e in result.exclusions)
        or len({d.source_id for d in result.documents}) != len(result.documents)
        or {d.source_id for d in result.documents}
        | {e.source_id for e in result.exclusions}
        != records.keys()
    ):
        raise ValueError("inconsistent public import counts or source identities")
    for doc in result.documents:
        benchmark = service.resolve_native_benchmark(doc.release_id)
        canonical = benchmark.canonical_snapshot
        record = records[doc.source_id]
        projection = project(record, dataset)
        mapping, objects = projection.crosswalk(canonical.objects)
        # Recompute eligibility and the full reviewed payload from source.
        losses: list[ImportExclusionRecord] = []
        cases, ids = _cases(
            result.metadata,
            doc.source_id,
            record,
            batch.questions[doc.source_id],
            projection,
            objects,
            losses,
        )
        by_id = {case.case_id: case for case in cases}
        admitted = set(doc.question_ids.values())
        for loss in losses:
            if loss.question_id in admitted:
                raise ValueError(
                    f"formerly admitted Gold {loss.question_id} is now ineligible "
                    f"({loss.reason}); review and reimport"
                )
        if benchmark.dataset_id != projection_dataset_id(
            dataset, doc.conversion_digest, cases
        ):
            raise ValueError("reviewed question or Gold changed, review and reimport")
        if (
            ProjectedSource.model_validate(
                doc.model_dump(include=set(ProjectedSource.model_fields))
            )
            != _source_record(record, doc.source_id, dataset, projection)
            or doc.release_digest != benchmark.release_digest
            or ids != doc.question_ids
            or losses != [e for e in result.exclusions if e.source_id == doc.source_id]
            or set(doc.question_ids) != set(benchmark.case_ids)
            or any(_case_id(qid) != key for key, qid in doc.question_ids.items())
            or any(
                by_id[c.case_id].question != c.question
                or benchmark_answer(
                    by_id[c.case_id].gold.answer, by_id[c.case_id].question
                )
                != c.gold.answer
                for c in benchmark.cases
            )
            or doc.case_count != len(benchmark.cases)
            or doc.document_id != canonical.manifest.document_id
            or doc.source_digest != canonical.manifest.source_sha256
            or doc.source_digest != hashlib.sha256(projection.package()).hexdigest()
            or doc.canonical_digest != canonical.manifest.canonical_digest
            or doc.conformance_digest
            != CanonicalConformanceSuite().evaluate(canonical).report_digest
            or doc.conversion_digest != canonical.manifest.configuration_digest
            or doc.conversion_digest
            != _conversion_digest(result.metadata, doc.source_id)
            or doc.mapping != mapping
            or doc.mapping_digest
            != _digest([item.model_dump(mode="json") for item in mapping])
        ):
            raise ValueError("public import and formal Release bindings differ")
    return result
