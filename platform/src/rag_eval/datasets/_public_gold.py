"""Map reviewed public annotations onto exact, eligible Canonical witnesses."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from rag_eval.authoring.ledger import (
    EvidenceDependency,
    EvidenceRole,
    GoldAnswer,
    GoldEvidence,
    GoldPayload,
    MsesClause,
    MsesPath,
)
from rag_eval.contracts.canonical import CanonicalObject, canonical_json
from rag_eval.datasets._derivation import normalize_witness_signs, verify_derivation
from rag_eval.datasets._public_docx import ImportIssue

_Objects = dict[str, CanonicalObject]


def _required(objects: _Objects, path: str) -> CanonicalObject:
    item = objects.get(path)
    if item is None or not item.gold_evidence_eligible or not item.canonical_value:
        raise ImportIssue("unmappable_evidence")
    return item


def _payload(
    answer: GoldAnswer,
    paths: list[list[CanonicalObject]],
    dependencies: tuple[EvidenceDependency, ...] = (),
) -> GoldPayload:
    # Each annotator contributes a separate sufficient path. Combining those
    # paths as required clauses would make alternative evidence mandatory.
    unique_paths = list(
        dict.fromkeys(tuple(sorted({obj.object_id for obj in path})) for path in paths)
    )
    if not unique_paths or not all(unique_paths):
        raise ImportIssue("missing_evidence")
    ids = sorted({key for path in unique_paths for key in path})
    names = {key: f"ev-{i}" for i, key in enumerate(ids)}
    negative = answer.kind == "abstain"
    evidence = tuple(
        GoldEvidence(
            evidence_id=names[key],
            canonical_object_id=key,
            role=EvidenceRole.NEGATIVE_SCOPE if negative else EvidenceRole.REQUIRED,
        )
        for key in ids
    )
    if negative:
        return GoldPayload(
            answer=answer,
            evidence=evidence,
            negative_scope_object_ids=tuple(ids),
            negative_rationale="QASPER annotators marked the question unanswerable in this paper.",
        )
    return GoldPayload(
        answer=answer,
        evidence=evidence,
        dependencies=dependencies,
        mses_paths=tuple(
            MsesPath(
                path_id=f"path-{i}",
                clauses=tuple(
                    MsesClause(clause_id=f"clause-{j}", alternatives=(names[key],))
                    for j, key in enumerate(path)
                ),
            )
            for i, path in enumerate(unique_paths)
        ),
    )


def _qasper_pointer(
    pointer: Any, paragraphs: dict[str, str], objects: _Objects
) -> CanonicalObject:
    if isinstance(pointer, str):
        matches = [path for path, text in paragraphs.items() if text == pointer]
        if not matches or pointer.startswith("FLOAT SELECTED"):
            raise ImportIssue("unmappable_evidence")
        if len(matches) != 1:
            raise ImportIssue("ambiguous_evidence")
        return _required(objects, matches[0])
    if not isinstance(pointer, dict):
        raise ImportIssue("unmappable_evidence")
    section, para = pointer.get("section"), pointer.get("paragraph")
    if type(section) is not int or type(para) is not int:
        raise ImportIssue("unmappable_evidence")
    path = f"/full_text/{section}/paragraphs/{para}"
    if path not in paragraphs:
        path = f"/full_text/paragraphs/{section}/{para}"
    if "text" in pointer and paragraphs.get(path) != pointer["text"]:
        raise ImportIssue("unmappable_evidence")
    return _required(objects, path)


def _span_answer(values: list[str]) -> GoldAnswer:
    if not values or not all(isinstance(v, str) and v.strip() for v in values):
        raise ImportIssue("missing_gold")
    if len(values) == 1:
        return GoldAnswer(kind="text", canonical=values[0])
    if len({v.strip() for v in values}) != len(values):
        raise ImportIssue("ambiguous_gold")
    return GoldAnswer(kind="set", canonical=tuple(values))


def _qasper_answer(annotation: dict[str, Any]) -> GoldAnswer:
    spans = annotation.get("extractive_spans") or []
    free = annotation.get("free_form_answer")
    binary = annotation.get("yes_no")
    abstain = annotation.get("unanswerable", False)
    if (
        not isinstance(spans, list)
        or (free is not None and not isinstance(free, str))
        or (binary is not None and type(binary) is not bool)
        or type(abstain) is not bool
    ):
        raise ImportIssue("invalid_gold")
    kinds = [abstain, bool(spans), binary is not None, bool(free and free.strip())]
    if not any(kinds):
        raise ImportIssue("missing_gold")
    if sum(kinds) > 1:
        raise ImportIssue("conflicting_annotations")
    if abstain:
        return GoldAnswer(kind="abstain")
    if binary is not None:
        return GoldAnswer(kind="text", canonical="yes" if binary else "no")
    return _span_answer(spans or [free])


def _normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def _consensus(answers: list[GoldAnswer], accepted: list[str]) -> GoldAnswer:
    first = answers[0]
    if not isinstance(accepted, list) or any(
        not isinstance(a, str) or not a.strip() for a in accepted
    ):
        raise ImportIssue("invalid_gold")
    if any(a.kind != first.kind for a in answers):
        raise ImportIssue("conflicting_annotations")
    if first.kind != "text":
        if accepted or any(
            set(a.canonical or ()) != set(first.canonical or ()) for a in answers
        ):
            raise ImportIssue("conflicting_annotations")
        return first
    # Only the reviewer's explicit equivalence class can resolve distinct texts.
    reviewed = {_normalized(a): a for a in accepted}
    observed = {_normalized(str(a.canonical)) for a in answers}
    if (len(observed) > 1 or reviewed) and not observed.issubset(reviewed):
        raise ImportIssue("conflicting_annotations")
    if {"yes", "no"} <= (observed | reviewed.keys()):
        raise ImportIssue("conflicting_annotations")
    reviewed.pop(_normalized(str(first.canonical)), None)
    return GoldAnswer(
        kind="text", canonical=first.canonical, accepted_values=tuple(reviewed.values())
    )


def _qasper(
    q: dict[str, Any], paragraphs: dict[str, str], objects: _Objects
) -> GoldPayload:
    entries = q.get("answers")
    if isinstance(entries, dict):
        annotations = entries.get("answer")
    elif isinstance(entries, list):
        annotations = [
            a.get("answer") if isinstance(a, dict) else None for a in entries
        ]
    else:
        annotations = None
    if (
        not isinstance(annotations, list)
        or not annotations
        or not all(isinstance(a, dict) for a in annotations)
    ):
        raise ImportIssue("missing_gold")
    answers = [_qasper_answer(a) for a in annotations]
    answer = _consensus(answers, q.get("accepted_answers", []))
    paths = []
    for annotation in annotations:
        pointers = annotation.get("evidence", [])
        if not isinstance(pointers, list):
            raise ImportIssue("unmappable_evidence")
        path = [_qasper_pointer(p, paragraphs, objects) for p in pointers]
        if answer.kind == "abstain":
            # The scope of an unanswerable paper-level question is the full
            # projected paper. A narrower selected paragraph cannot prove it.
            continue
        if not path:
            raise ImportIssue("missing_evidence")
        for span in annotation.get("extractive_spans") or []:
            numeric = bool(_NUMBER.fullmatch(span.strip()))
            if not any(
                _supports_span(item.canonical_value, span, numeric=numeric)
                for item in path
            ):
                raise ImportIssue("unmappable_evidence")
        paths.append(path)
    if answer.kind == "abstain":
        paths = [[_required(objects, path) for path in paragraphs]]
    return _payload(answer, paths)


def _tatqa_evidence(
    q: dict[str, Any], record: dict[str, Any], objects: _Objects
) -> list[CanonicalObject]:
    cells = q.get("table_cells", [])
    refs = q.get("rel_paragraphs", [])
    if not isinstance(cells, list) or not isinstance(refs, list):
        raise ImportIssue("unmappable_evidence")
    origin = q.get("answer_from")
    if origin not in (None, "text", "table", "table-text"):
        raise ImportIssue("unmappable_evidence")
    if (origin == "text" and (cells or "table_uid" in q)) or (
        origin == "table" and refs
    ):
        raise ImportIssue("conflicting_evidence")
    if origin in ("text", "table-text") and not refs:
        raise ImportIssue("missing_evidence")
    evidence = []
    for ref in refs:
        matches = [
            i
            for i, p in enumerate(record.get("paragraphs", []))
            if "order" in p and str(p["order"]) == str(ref)
        ]
        if not matches:
            raise ImportIssue("unmappable_evidence")
        if len(matches) > 1:
            raise ImportIssue("ambiguous_evidence")
        evidence.append(_required(objects, f"/paragraphs/{matches[0]}/text"))
    if "table_uid" in q and q["table_uid"] != record["table"]["uid"]:
        raise ImportIssue("unmappable_evidence")
    for cell in cells:
        if (
            not isinstance(cell, list)
            or len(cell) != 2
            or any(type(v) is not int or v < 0 for v in cell)
        ):
            raise ImportIssue("unmappable_evidence")
        evidence.append(_required(objects, f"/table/table/{cell[0]}/{cell[1]}"))
    if not cells and (origin in ("table", "table-text") or "table_uid" in q):
        # Native TAT-QA supplies table-level evidence. Never infer cell
        # coordinates by scanning for a matching amount or derivation operand.
        evidence.append(_required(objects, "/table/table"))
    if not evidence:
        raise ImportIssue("missing_evidence")
    return evidence


_NUMBER = re.compile(
    r"(?P<currency>[$€£¥]?)\s*(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?P<percent>%?)"
)


_CURRENCY_NAMES = {"$": "USD", "€": "EUR", "£": "GBP", "%": "percent"}
_CURRENCY_TOKEN = re.compile(
    r"(?<![A-Za-z])(?:USD|EUR|GBP|JPY|CNY|CAD|AUD|HKD|INR|CHF|USDT|USDC)(?![A-Za-z])|[$€£¥]",
    re.IGNORECASE,
)
_SCALE_WORD = re.compile(r"\b(thousand|million|billion|trillion)s?\b", re.IGNORECASE)
_SCALES = {"ones", "percent", "thousand", "million", "billion", "trillion"}


def _currency(name: str) -> str:
    value = name.strip()
    return _CURRENCY_NAMES.get(value, value).casefold()


def _check_amount(
    unit: str,
    scale: str,
    amount: re.Match[str],
    q: dict[str, Any],
    record: dict[str, Any],
    evidence: list[CanonicalObject],
) -> None:
    expected = _currency(unit)
    symbol = amount["currency"]
    if (
        symbol
        and _currency(symbol) != expected
        and not (symbol == "¥" and expected in {"cny", "jpy"})
    ):
        raise ImportIssue("conflicting_annotations")
    if expected in {"percent", "count"}:
        return
    # Do not derive a missing unit from the surrounding document. These
    # declarations can disprove, but cannot supply, an annotation.
    declarations = [record.get("scale")]
    context = [q["question"], str(record.get("currency") or "")]
    if (
        q.get("answer_from") in ("table", "table-text")
        or q.get("table_cells")
        or "table_uid" in q
    ):
        table = record["table"]
        declarations.append(table.get("scale"))
        context.append(str(table.get("currency") or ""))
        rows = table.get("header_rows", 1)
        if type(rows) is int and rows > 0:
            context.extend(str(c) for row in table["table"][:rows] for c in row)
    # A table may give exact amounts in thousands while accompanying
    # paragraphs quote rounded amounts in millions. Only an actual span
    # witness constrains a quoted value. Headers still apply to all cells.
    for declared in declarations:
        if declared not in (None, "", scale):
            raise ImportIssue("conflicting_annotations")
    for text in [*context, *(item.canonical_value for item in evidence)]:
        check_scale = (
            text in context
            or q["answer_type"] != "span"
            or _supports_span(text, amount[0], numeric=True)
        )
        if check_scale and any(
            word.casefold() != scale for word in _SCALE_WORD.findall(text)
        ):
            raise ImportIssue("conflicting_annotations")
        for marker in _CURRENCY_TOKEN.findall(text):
            if marker == "¥" and expected in {"cny", "jpy"}:
                continue
            if _currency(marker) != expected:
                raise ImportIssue("conflicting_annotations")


def _supports_span(
    text: str, span: str, *, numeric: bool, monetary: bool = False
) -> bool:
    # A part of a year, decimal or thousands group is not a quoted amount.
    # CJK answers may touch other characters without whitespace.
    if numeric:
        text = normalize_witness_signs(text)
    before = (
        r"(?<![a-z0-9_.+-])(?<!\d,)"
        if numeric
        else (r"(?<![a-z0-9_])" if span[0].isascii() and span[0].isalnum() else "")
    )
    after = (
        r"(?![a-z0-9_]|[.,]\d)"
        if numeric
        else (r"(?![a-z0-9_])" if span[-1].isascii() and span[-1].isalnum() else "")
    )
    if monetary:
        after += r"(?!\s*(?:[%％]|percent(?:age)?\b|per\s+cent\b))"
    return (
        re.search(before + re.escape(_normalized(span)) + after, _normalized(text))
        is not None
    )


def _tatqa(q: dict[str, Any], record: dict[str, Any], objects: _Objects) -> GoldPayload:
    kind = q.get("answer_type")
    raw = q.get("answer")
    values = raw if isinstance(raw, list) else [raw]
    if not values or any(
        type(v) not in (int, Decimal, str) or not str(v).strip() for v in values
    ):
        raise ImportIssue("missing_gold")
    if kind not in ("span", "multi-span", "arithmetic", "count"):
        raise ImportIssue("invalid_gold")
    spans = [str(v).strip() for v in values]
    number = _NUMBER.fullmatch(spans[0]) if len(spans) == 1 else None
    if kind in ("arithmetic", "count") and not number:
        raise ImportIssue("invalid_gold")
    unit = q.get("unit") or q.get("currency")
    scale = q.get("scale")
    derivation = q.get("derivation") or ""
    if any(
        v is not None and not isinstance(v, str)
        for v in (unit, scale, derivation, q.get("currency"))
    ):
        raise ImportIssue("invalid_gold")
    if number:
        unit = (unit or number["currency"] or number["percent"]).strip()
        scale = (scale or "").strip()
        if kind == "count":
            unit, scale = unit or "count", scale or "ones"
        elif scale == "percent":
            unit = unit or "%"
        if not unit:
            raise ImportIssue("missing_unit")
        if not scale:
            raise ImportIssue("missing_scale")
        if scale not in _SCALES:
            raise ImportIssue("invalid_scale")
        if (
            (unit in ("%", "percent")) != (scale == "percent")
            or (number["percent"] and scale != "percent")
            or (scale == "percent" and (number["currency"] or q.get("currency")))
            or (q.get("currency") and _currency(q["currency"]) != _currency(unit))
        ):
            raise ImportIssue("conflicting_annotations")
        if kind == "arithmetic" and not derivation.strip():
            raise ImportIssue("missing_derivation")
        typed_unit = unit if scale in ("ones", "percent") else f"{scale} {unit}"
        answer = GoldAnswer(kind="numeric", canonical=number["number"], unit=typed_unit)
    else:
        if any(_NUMBER.fullmatch(s) for s in spans):
            raise ImportIssue("ambiguous_gold")
        answer = _span_answer(spans)
    evidence = _tatqa_evidence(q, record, objects)
    if number:
        _check_amount(unit, scale, number, q, record, evidence)
    if kind == "arithmetic":
        verify_derivation(
            derivation,
            Decimal(number["number"].replace(",", "")),
            [item.canonical_value for item in evidence],
            percent=scale == "percent",
        )
    elif kind in ("span", "multi-span"):
        for span in spans:
            if not any(
                _supports_span(
                    item.canonical_value,
                    span,
                    numeric=number is not None,
                    monetary=number is not None and scale != "percent",
                )
                for item in evidence
            ):
                raise ImportIssue("unmappable_evidence")
    dependency = EvidenceDependency(
        dependency_id="tatqa-annotation",
        description=canonical_json(
            {
                "answer_type": kind,
                "unit": unit,
                "scale": scale,
                "currency": q.get("currency"),
                "derivation": derivation,
            }
        ),
    )
    return _payload(answer, [evidence], (dependency,))


def project_gold(
    dataset: str,
    question: dict[str, Any],
    record: dict[str, Any],
    paragraphs: dict[str, str],
    objects: _Objects,
) -> GoldPayload:
    if dataset == "qasper":
        return _qasper(question, paragraphs, objects)
    return _tatqa(question, record, objects)
