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
from rag_eval.contracts.currency import compatible_currencies
from rag_eval.datasets._derivation import (
    POINT_UNITS,
    DimensionConflict,
    NumericLiteral,
    NumericWitness,
    annotation_scale,
    annotation_unit,
    currency_markers,
    currency_name,
    normalize_quantity,
    normalize_witness_signs,
    numeric_literal,
    point_unit,
    verify_count,
    verify_derivation,
    verify_numeric_span,
)
from rag_eval.datasets._public_docx import ImportIssue
from rag_eval.datasets._unit_scope import axis_names, declaration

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
) -> _Objects:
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
    paths = []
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
        paths.append(f"/paragraphs/{matches[0]}/text")
    if "table_uid" in q and q["table_uid"] != record["table"]["uid"]:
        raise ImportIssue("unmappable_evidence")
    for cell in cells:
        if (
            not isinstance(cell, list)
            or len(cell) != 2
            or any(type(v) is not int or v < 0 for v in cell)
        ):
            raise ImportIssue("unmappable_evidence")
        paths.append(f"/table/table/{cell[0]}/{cell[1]}")
    if not cells and (origin in ("table", "table-text") or "table_uid" in q):
        # Native TAT-QA supplies table-level evidence. Never infer cell
        # coordinates by scanning for a matching amount or derivation operand.
        paths.append("/table/table")
    if not paths:
        raise ImportIssue("missing_evidence")
    return {path: _required(objects, path) for path in paths}


def _numeric_witnesses(
    mapped: _Objects, objects: _Objects, record: dict[str, Any]
) -> dict[str, NumericWitness]:
    # A table-wide annotation remains table-wide Gold. Resolve individual
    # cells solely for checking operands and reporting conflicting labels.
    cited = dict(mapped)
    if "/table/table" in cited:
        cited.pop("/table/table")
        cited.update(
            (path, obj)
            for path, obj in objects.items()
            if path.startswith("/table/table/") and obj.canonical_value
        )
    table = record["table"]
    header_rows = table.get("header_rows", 1)
    common = {
        f"/{name}": str(record[name])
        for name in ("currency", "unit", "scale", "title")
        if record.get(name)
    }
    table_defaults = {
        f"/table/{name}": str(table[name])
        for name in ("currency", "unit", "scale", "title")
        if table.get(name)
    }
    # A row or column name can select an exception. The corner is a
    # global declaration and must not also qualify as an axis name.
    names = axis_names(
        str(value)
        for i, row in enumerate(table["table"])
        for value in (row[1:] if i < header_rows else row[:1])
    )
    result = {}
    for path, item in cited.items():
        labels = common.copy()
        subjects = []
        if path.startswith("/table/table/"):
            labels.update(table_defaults)
            row, column = map(int, path.rsplit("/", 2)[-2:])
            # A corner heading applies across columns. Column and row
            # headings apply only at their intersection, including when
            # multiple header rows are declared.
            coordinates = {(row, 0)}
            for i in range(min(header_rows, len(table["table"]))):
                coordinates.update(((i, 0), (i, column)))
            for i, j in coordinates:
                heading = f"/table/table/{i}/{j}"
                if heading != path and heading in objects:
                    labels[heading] = objects[heading].canonical_value
                    if i >= header_rows or j:
                        subjects.append(labels[heading])
        active = axis_names(subjects)
        result[path] = NumericWitness(
            item.canonical_value,
            {key: declaration(label, active, names) for key, label in labels.items()},
        )
    return result


_NUMBER = re.compile(
    r"(?P<currency>(?:(?:us|ca?|au?|hk)?\$|[€£¥￥])?)\s*"
    r"(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?P<percent>%?)",
    re.IGNORECASE,
)


_SCALES = {
    "ones",
    "percent",
    "thousand",
    "million",
    "billion",
    "trillion",
    "万",
    "千万",
    "亿",
}
# In a "how many" / "number of" clause the countable head is plural, even
# when the answer is one. A singular noun before it is a modifier. In
# particular a following "work" or "offer" does not prove a verb boundary.
_COUNT_HEAD = (
    r"years|quarters|months|weeks|days|periods|employees|branches|stores|customers|"
    r"subsidiaries|companies|countries|segments|plans|programs|orders|permits|"
    r"letters|visas|schedules|agreements|contracts|policies|transactions|awards"
)
_COUNT_MODIFIER = (
    r"(?!(?:and|or|of|are|were|have|had|did|do|will|can|that|which)\b)"
    r"[a-z]+(?:-[a-z]+)*(?<!s) "
)
_COUNT_NOUN = re.compile(
    r"\b(?:how many|number of) "
    rf"((?:{_COUNT_MODIFIER}){{0,5}}(?:{_COUNT_HEAD}))\b"
    r"(?=[?.!]*$| (?:are|is|were|was|has|have|had|did|does|do|will|can|"
    r"in|on|at|for|from|between|with|that|which|during|before|after|"
    r"appears?|shows?|shown|includes?|included|represented|listed|reported|"
    r"work|exist|participate|cover|provide|remain|qualify|receive|offer)(?=\s|[?.!]|$))"
)


def _singular_count(label: str) -> str:
    if label.endswith("ies"):
        return label[:-3] + "y"
    if label.endswith("ches"):
        return label[:-2]
    return label.removesuffix("s")


def _count_aliases(
    q: dict[str, Any], number: NumericLiteral, unit: str
) -> tuple[str, ...]:
    value = number.value
    if value < 0 or value != value.to_integral_value():
        raise ImportIssue("invalid_count")
    # Freeze the counted noun from the question. Unknown phrasing still
    # supports the bare integer.
    matches = _COUNT_NOUN.findall(_normalized(q["question"]))
    labels = set()
    if len(matches) == 1:
        phrase = matches[0]
        head = phrase.split()[-1]
        labels.update((phrase, head))
    singular = {_singular_count(label) for label in labels}
    if (
        number.unit
        or number.scale
        or q.get("currency")
        or _normalized(unit) not in {"", "count", *labels, *singular}
    ):
        raise ImportIssue("invalid_count_unit")
    return tuple(
        f"{number.number} {label}"
        for label in sorted(singular if value == 1 else labels)
    )


def _check_corroboration(unit: str, mapped: _Objects) -> None:
    """Check even the paragraphs that only corroborate a table answer."""
    expected = currency_name(unit)
    if expected in {"percent", "count", *POINT_UNITS}:
        return
    # Rounded corroboration can have a different scale, but not a different
    # currency. Table declarations are checked only at the cited positions.
    for path, obj in mapped.items():
        if path.startswith("/paragraphs/") and not compatible_currencies(
            {expected, *currency_markers(obj.canonical_value, prose=True)}
        ):
            raise DimensionConflict("conflicting_annotations", (path,))


def _supports_span(
    text: str, span: str, *, numeric: bool, monetary: bool = False
) -> bool:
    # A part of a year, decimal or thousands group is not a quoted amount.
    # CJK answers may touch other characters without whitespace.
    if numeric:
        normalize = normalize_quantity if monetary else normalize_witness_signs
        text = normalize(text)
        span = normalize(span)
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


def _answer_units(
    number: NumericLiteral, unit: str, scale: str, currency: str, mapped: _Objects
) -> tuple[str, str]:
    """Resolve explicit point denominations before applying ordinary amount scales."""
    unit, magnitude = annotation_unit(unit, mapped)
    currency, currency_scale = annotation_unit(currency, mapped)
    # A full unit such as 万元 supplies its own scale exactly once.
    for declared_scale in (magnitude, currency_scale):
        if declared_scale:
            if scale not in {"", "ones", declared_scale}:
                raise DimensionConflict("conflicting_annotations", mapped)
            scale = declared_scale
    if denomination := point_unit(scale):
        if unit and unit != denomination:
            raise DimensionConflict("conflicting_annotations", mapped)
        unit, scale = denomination, "ones"
    if unit in POINT_UNITS:
        scale = scale or "ones"
        if scale != "ones":
            raise DimensionConflict("conflicting_annotations", mapped)
    if scale == "percent":
        unit = unit or "%"
    if not unit:
        raise DimensionConflict("missing_unit", mapped)
    if not scale:
        raise DimensionConflict("missing_scale", mapped)
    if scale not in _SCALES:
        raise DimensionConflict("invalid_scale", mapped)
    declarations = {currency_name(u) for u in (unit, number.unit, currency) if u}
    if (
        (currency_name(unit) == "percent") != (scale == "percent")
        or (number.scale and number.scale != scale)
        or ((scale == "percent" or unit in POINT_UNITS) and currency)
        or not compatible_currencies(declarations)
    ):
        raise DimensionConflict("conflicting_annotations", mapped)
    if currency_name(unit) == "¥":
        # A shared symbol alone would give the scorer an ambiguous currency.
        if declarations == {"¥"}:
            raise DimensionConflict("ambiguous_gold", mapped)
        unit = next(iter(declarations - {"¥"})).upper()
    return unit, scale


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
    unit = q.get("unit") or q.get("currency")
    scale = q.get("scale")
    derivation = q.get("derivation") or ""
    if any(
        v is not None and not isinstance(v, str)
        for v in (q.get("unit"), scale, q.get("derivation"), q.get("currency"))
    ):
        raise ImportIssue("invalid_gold")
    mapped = _tatqa_evidence(q, record, objects)
    evidence = list(mapped.values())
    declared = bool((unit or "").strip() or (scale or "").strip())
    quantities = [
        numeric_literal(s, declared=declared, paths=mapped, question=q["question"])
        for s in spans
    ]
    number = quantities[0] if len(spans) == 1 else None
    if kind in ("arithmetic", "count") and not number:
        raise ImportIssue("invalid_gold")
    if number:
        unit = (unit or "").strip() or number.unit
        scale = annotation_scale(scale or "") or number.scale
        aliases = ()
        if kind == "count":
            verify_count(
                _numeric_witnesses(mapped, objects, record),
                question=q["question"],
                scale=scale,
            )
            aliases = _count_aliases(q, number, unit)
            unit = "count"
            scale = "ones"
        else:
            unit, scale = _answer_units(
                number, unit, scale, q.get("currency") or "", mapped
            )
        if kind == "arithmetic" and not derivation.strip():
            raise ImportIssue("missing_derivation")
        typed_unit = unit if scale in ("ones", "percent") else f"{scale} {unit}"
        answer = GoldAnswer(
            kind="numeric",
            canonical=number.number,
            unit=typed_unit,
            accepted_values=aliases,
        )
    else:
        if any(quantities):
            raise DimensionConflict("ambiguous_gold", mapped)
        answer = _span_answer(spans)
    if kind == "arithmetic":
        verify_derivation(
            derivation,
            number.value,
            _numeric_witnesses(mapped, objects, record),
            unit=unit,
            question=q["question"],
            scale=scale,
        )
    elif kind in ("span", "multi-span"):
        for span in spans:
            if not any(
                _supports_span(
                    item.canonical_value,
                    span,
                    numeric=number is not None,
                    monetary=number is not None
                    and scale != "percent"
                    and unit not in POINT_UNITS,
                )
                for item in evidence
            ):
                raise ImportIssue("unmappable_evidence")
        if number:
            verify_numeric_span(
                number.value,
                _numeric_witnesses(mapped, objects, record),
                unit=unit,
                scale=scale,
                question=q["question"],
            )
    if number:
        _check_corroboration(unit, mapped)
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
