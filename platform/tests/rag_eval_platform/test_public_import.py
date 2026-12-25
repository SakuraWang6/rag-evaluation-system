"""T01. Reviewed public source projections and fail-closed exclusion accounting."""

from __future__ import annotations

import hashlib
import json
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest

from rag_eval.contracts.canonical import CanonicalObjectType, canonical_json
from rag_eval.datasets import public_import
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.datasets.public_import import (
    PublicSourceMetadata,
    import_public_dataset,
    verify_public_import,
)
from rag_eval.evaluation.answers import score_answer
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


@pytest.fixture
def formal(tmp_path: Path) -> FormalDatasetReleaseService:
    service = PlatformService(PlatformPaths(tmp_path))
    assert service.formal_datasets is not None
    return service.formal_datasets


def _fixture(dataset: str):
    return json.loads(
        files("rag_eval")
        .joinpath("resources", "quick-demo", f"{dataset}.json")
        .read_bytes()
    )


def _metadata(
    source: bytes, dataset: str = "qasper", **overrides
) -> PublicSourceMetadata:
    defaults = {
        "dataset": dataset,
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "revision": "test-projection-1",
        "license": "original synthetic example",
        "distribution_terms": "redistributable",
        "source_split": "train",
        "annotations_available": True,
        "synthetic": True,
        "reviewer": "fixture-custodian",
    }
    return PublicSourceMetadata(**(defaults | overrides))


def _import(formal: FormalDatasetReleaseService, dataset: str, records, **metadata):
    source = json.dumps(records, ensure_ascii=False).encode()
    result = import_public_dataset(
        formal, source=source, metadata=_metadata(source, dataset, **metadata)
    )
    assert verify_public_import(formal, result.digest) == result
    assert result.case_count == sum(d.case_count for d in result.documents) + sum(
        entry.question_id is not None for entry in result.exclusions
    )
    return result


def test_qasper_reviewed_variants_and_alternative_paths(formal):
    paper = _fixture("qasper")
    doc = next(iter(paper.values()))
    variants = doc["qas"][1]
    second = "Human review of the photographs established labels for alerts."
    doc["full_text"][0]["paragraphs"].append(second)
    variants["answers"][1]["answer"]["evidence"] = [second]
    variants["question_id"] = "欄/label"
    doc["qas"] = [variants]
    result = _import(formal, "qasper", paper)
    assert not result.exclusions
    (document,) = result.documents
    benchmark = formal.resolve_native_benchmark(document.release_id)
    (case,) = benchmark.cases
    assert document.question_ids == {case.case_id: "欄/label"}
    assert case.gold.answer.kind == "text"
    for variant in variants["accepted_answers"]:
        assert score_answer(variant, case.gold.answer).passed
    assert len(case.gold.mses_paths) == 2
    assert all(len(path.clauses) == 1 for path in case.gold.mses_paths)
    assert len(case.gold.evidence) == 2
    assert {e.canonical_value for e in case.gold.evidence} == {
        doc["full_text"][0]["paragraphs"][0],
        second,
    }


def test_qasper_excludes_conflicts_missing_gold_and_inexact_evidence(formal):
    paper = _fixture("qasper")
    doc = next(iter(paper.values()))
    spans, variants, binary, free, negative = doc["qas"]
    spans["answers"][0]["answer"]["evidence"] = [doc["abstract"][:-1]]
    variants.pop("accepted_answers")
    binary["answers"].append({"answer": {"yes_no": True}})
    free["answers"] = []
    negative["answers"].append({"answer": {"free_form_answer": "fabricated"}})
    result = _import(formal, "qasper", paper)
    assert result.documents == ()
    assert result.exclusion_counts == {
        "unmappable_evidence": 1,
        "missing_gold": 1,
        "conflicting_annotations": 3,
    }
    assert [e.question_id for e in result.exclusions] == [
        q["question_id"] for q in doc["qas"]
    ]
    assert formal.releases.list() == []
    assert formal.authoring_store.list() == []


def test_qasper_ambiguous_text_requires_exact_source_coordinates(formal):
    paragraph = "Ágata & Niko built two gauges."
    doc = {
        "id": "unicode-paper",
        "title": "The <gauge> & its makers",
        "full_text": {
            "section_name": ["Methods"],
            "paragraphs": [[paragraph, paragraph]],
        },
        "qas": {
            "question_id": ["exact", "ambiguous", "wrong", "absent"],
            "question": [
                "Who made the gauges?",
                "Who worked?",
                "Who designed them?",
                "Who built them?",
            ],
            "answers": [
                {
                    "answer": [
                        {"extractive_spans": ["Ágata", "Niko"], "evidence": pointers}
                    ]
                }
                for pointers in (
                    [{"section": 0, "paragraph": 1, "text": paragraph}],
                    [paragraph],
                    [{"section": 0, "paragraph": 1, "text": "elsewhere"}],
                    [],
                )
            ],
        },
    }
    result = _import(formal, "qasper", doc)
    assert {e.question_id: e.reason for e in result.exclusions} == {
        "ambiguous": "ambiguous_evidence",
        "wrong": "unmappable_evidence",
        "absent": "missing_evidence",
    }
    (document,) = result.documents
    benchmark = formal.resolve_native_benchmark(document.release_id)
    assert benchmark.case_ids == ("exact",)
    gold = benchmark.cases[0].gold
    assert gold.answer.kind == "set"
    assert gold.answer.canonical == ("Ágata", "Niko")
    assert gold.evidence[0].source_spans[0].coordinates["body_ordinal"] == 3
    assert gold.evidence[0].canonical_value == paragraph
    with zipfile.ZipFile(benchmark.original_docx_path) as archive:
        assert archive.namelist() == sorted(archive.namelist())
        assert all(
            i.external_attr == (0o100644 << 16) and i.date_time == (1980, 1, 1, 0, 0, 0)
            for i in archive.infolist()
        )
        assert b"&lt;gauge&gt; &amp;" in archive.read("word/document.xml")


def test_tatqa_exact_table_text_and_cell_crosswalk_includes_empty_cells(formal):
    data = _fixture("tatqa")
    report = data[0]
    report["table"].update(header_rows=2, currency="USD", period="FY2023–FY2024")
    report["table"]["table"].insert(0, ["", "Year ended December 31", ""])
    table, _, cell, paragraph, _ = report["questions"]
    table.pop("table_cells")
    paragraph["rel_paragraphs"] = ["1"]
    blank = dict(
        cell,
        uid="blank",
        question="Was the corner cell populated?",
        table_cells=[[0, 0]],
    )
    cell["table_cells"] = [[4, 1]]
    report["questions"] = [table, cell, paragraph, blank]
    result = _import(formal, "tatqa", data)
    assert result.exclusion_counts == {"unmappable_evidence": 1}
    (document,) = result.documents
    assert document.case_count == 3
    assert document.family_id == report["report_id"]
    benchmark = formal.resolve_native_benchmark(document.release_id)
    by_id = {case.case_id: case.gold for case in benchmark.cases}
    assert set(by_id) == {"growth-rate", "reserves", "revenue-driver"}
    (whole,) = by_id["growth-rate"].evidence
    assert whole.canonical_object_type == CanonicalObjectType.TABLE
    assert "Year ended December 31" in whole.canonical_value
    assert "FY2023–FY2024" in document.content
    (amount,) = by_id["reserves"].evidence
    assert amount.canonical_object_type == CanonicalObjectType.LOGICAL_CELL
    assert amount.canonical_value == "14"
    assert score_answer("14 million USD", by_id["reserves"].answer).passed
    assert not score_answer("14 USD", by_id["reserves"].answer).passed
    (text,) = by_id["revenue-driver"].evidence
    assert text.canonical_object_type == CanonicalObjectType.PARAGRAPH
    mappings = {m.source_path: m for m in document.mapping}
    assert mappings["/paragraphs/0/text"].object_id == text.canonical_object_id
    assert (
        mappings["/table/table/0/0"].witness_sha256 == hashlib.sha256(b"").hexdigest()
    )
    assert mappings["/table/table/4/1"].object_id == amount.canonical_object_id


def test_tatqa_excludes_losses_without_dropping_clean_siblings(formal):
    data = _fixture("tatqa")
    report = data[0]
    _, template, good, para, _ = report["questions"]
    broken = [
        ("missing_unit", {"unit": ""}),
        ("missing_scale", {"scale": None}),
        ("missing_gold", {"answer": None}),
        ("missing_derivation", {"derivation": ""}),
        ("unmappable_evidence", {"table_cells": [[1, 1], [1, 2]]}),
        ("unmappable_evidence", {"table_cells": [[2, 99]]}),
        ("unmappable_evidence", {"table_uid": "another-report"}),
        ("unmappable_evidence", {"table_cells": [[1, True]]}),
        (
            "unmappable_evidence",
            {"table_cells": [[1, 1]], "answer_type": "span", "answer": ["12"]},
        ),
        (
            "unmappable_evidence",
            {"table_cells": [[0, 1]], "answer_type": "span", "answer": ["2023"]},
        ),
        ("conflicting_annotations", {"answer": "25%"}),
        ("conflicting_annotations", {"scale": "percent"}),
        ("conflicting_annotations", {"currency": "EUR"}),
        (
            "conflicting_evidence",
            {
                "answer_from": "text",
                "table_cells": [],
                "table_uid": report["table"]["uid"],
                "rel_paragraphs": [1],
            },
        ),
    ]
    report["questions"] = [
        template
        | {"uid": str(i), "question": f"What was amount number {i}?"}
        | mutation
        for i, (_, mutation) in enumerate(broken)
    ] + [good, para]
    para["rel_paragraphs"] = [3]
    result = _import(formal, "tatqa", data)
    assert [(e.question_id, e.reason) for e in result.exclusions] == [
        (str(i), reason) for i, (reason, _) in enumerate(broken)
    ] + [(para["uid"], "unmappable_evidence")]
    assert formal.resolve_native_benchmark(result.documents[0].release_id).case_ids == (
        "reserves",
    )
    assert result == _import(formal, "tatqa", data)
    assert len(formal.releases.list()) == 1


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
def test_unlabelled_official_test_split_never_publishes(formal, dataset):
    result = _import(
        formal,
        dataset,
        _fixture(dataset),
        annotations_available=False,
        source_split="test",
    )
    assert result.exclusion_counts == {"missing_gold": 5}
    assert not result.documents
    assert not formal.releases.list()


def test_invalid_document_and_no_question_are_both_accounted_for(formal):
    report = _fixture("tatqa")[0]
    report["table"]["table"][0].pop()
    empty = {"table": {"uid": "empty"}, "questions": []}
    result = _import(formal, "tatqa", [report, empty])
    assert result.document_count == 2 and result.case_count == 5
    assert result.exclusion_counts == {"irregular_table": 5, "missing_questions": 1}
    assert not result.documents
    assert not formal.releases.list()


def test_source_metadata_and_checksum_are_mandatory_before_writes(formal):
    original = json.dumps(_fixture("qasper")).encode()
    metadata = _metadata(original, synthetic=False).model_dump(mode="json")
    assert metadata.pop("synthetic") is False
    with pytest.raises(ValueError, match="synthetic"):
        PublicSourceMetadata.model_validate(metadata)
    for value in (1, "false", None):
        with pytest.raises(ValueError, match="synthetic"):
            _metadata(original, synthetic=value)
    for key in (
        "revision",
        "license",
        "distribution_terms",
        "source_split",
        "reviewer",
    ):
        with pytest.raises(ValueError):
            _metadata(original, **{key: " "})
    with pytest.raises(ValueError, match="checksum"):
        import_public_dataset(
            formal, source=original + b" ", metadata=_metadata(original)
        )
    duplicate = b'{"paper": {}, "paper": {}}'
    with pytest.raises(ValueError, match="duplicate source JSON key"):
        import_public_dataset(formal, source=duplicate, metadata=_metadata(duplicate))
    assert not (formal.releases.root / "public-imports").exists()
    assert formal.releases.list() == []


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6, None])
def test_retired_or_incomplete_public_ledger_is_refused_without_disclosure(
    formal, version
):
    original = _import(formal, "qasper", _fixture("qasper"))
    assert original.converter == "public-docx-projection/6"
    payload = original.model_dump(mode="json", exclude={"digest"})
    if version is None:
        payload.pop("converter")
    elif version == 6:
        payload["metadata"].pop("synthetic")
    else:
        payload["converter"] = f"public-docx-projection/{version}"
    payload["metadata"]["reviewer"] = "PRIVATE_CUSTODIAN"
    digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    path = formal.releases.root / "public-imports" / f"{digest}.json"
    archive = json.dumps(payload | {"digest": digest}).encode()
    path.write_bytes(archive)
    with pytest.raises(ValueError, match="review and reimport") as error:
        verify_public_import(formal, digest)
    assert "PRIVATE_CUSTODIAN" not in str(error.value)
    assert path.read_bytes() == archive
    assert verify_public_import(formal, original.digest) == original


def test_changed_evidence_alone_starts_a_separate_public_release(formal, monkeypatch):
    records = _fixture("tatqa")
    original = _import(formal, "tatqa", records)
    project = public_import.project_gold

    def revised_evidence(*args, **kwargs):
        gold = project(*args, **kwargs)
        (dependency,) = gold.dependencies
        changed = dependency.model_copy(
            update={"description": "revised evidence " + dependency.description}
        )
        return gold.model_copy(update={"dependencies": (changed,)})

    monkeypatch.setattr(public_import, "project_gold", revised_evidence)
    with pytest.raises(ValueError, match="Gold changed"):
        verify_public_import(formal, original.digest)
    revised = _import(formal, "tatqa", records)
    assert _import(formal, "tatqa", records) == revised
    (before,) = original.documents
    (after,) = revised.documents
    assert before.conversion_digest == after.conversion_digest
    assert before.release_id != after.release_id
    old = formal.resolve_native_benchmark(before.release_id)
    new = formal.resolve_native_benchmark(after.release_id)
    assert old.dataset_id != new.dataset_id
    assert [case.gold.answer for case in old.cases] == [
        case.gold.answer for case in new.cases
    ]


def test_rehashed_ledger_cannot_reassign_a_report_or_rewrite_raw_input(formal):
    result = _import(formal, "tatqa", _fixture("tatqa"))
    root = formal.releases.root / "public-imports"
    payload = result.model_dump(mode="json", exclude={"digest"})
    payload["documents"][0]["family_id"] = "another-report"
    forged = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    (root / f"{forged}.json").write_text(json.dumps(payload | {"digest": forged}))
    with pytest.raises(ValueError, match="bindings"):
        verify_public_import(formal, forged)
    source = root / "sources" / f"{result.metadata.source_sha256}.json"
    source.write_bytes(source.read_bytes() + b" ")
    with pytest.raises(ValueError, match="checksum"):
        verify_public_import(formal, result.digest)
    with pytest.raises(ValueError, match="immutable"):
        _import(formal, "tatqa", _fixture("tatqa"))


def test_malformed_source_structure_cannot_change_coordinate_meaning(formal):
    paper = _fixture("qasper")
    document = next(iter(paper.values()))
    document["full_text"] = {"section_name": ["Methods"], "paragraphs": []}
    assert _import(formal, "qasper", paper).exclusion_counts == {"invalid_sections": 5}
    report = _fixture("tatqa")
    report[0]["paragraphs"][0].pop("text")
    assert _import(formal, "tatqa", report).exclusion_counts == {"invalid_paragraph": 5}
    with pytest.raises(ValueError, match="identity"):
        _import(formal, "qasper", {"other-paper": {"id": "original-paper"}})
    assert not formal.releases.list()


@pytest.mark.parametrize(
    "patch,reason",
    [
        ({"answer": 18}, "arithmetic_mismatch"),
        ({"answer": "$17", "unit": "EUR"}, "conflicting_annotations"),
        ({"answer": "€17", "unit": "USD"}, "conflicting_annotations"),
        ({"unit": "EUR"}, "conflicting_annotations"),
        ({"scale": "billion"}, "conflicting_annotations"),
        ({"scale": "ones"}, "conflicting_annotations"),
        ({"scale": "bananas"}, "invalid_scale"),
        ({"scale": "thousand", "answer": "$17"}, "conflicting_annotations"),
        ({"derivation": "97 - 80 + 0"}, "unmappable_evidence"),
        ({"derivation": "97 - 80 + eval('0')"}, "unverifiable_derivation"),
        ({"derivation": "97 / (80 - 80)"}, "unverifiable_derivation"),
        ({"derivation": "(97 - 80) ** 1"}, "unverifiable_derivation"),
        ({"derivation": "(" * 600 + "97 - 80" + ")" * 600}, "unverifiable_derivation"),
    ],
)
def test_tatqa_requires_a_verified_result_currency_and_evidence(formal, patch, reason):
    source = _fixture("tatqa")
    question = source[0]["questions"][1]
    question.update(patch)
    result = _import(formal, "tatqa", source)
    assert result.documents[0].case_count == 4
    (loss,) = result.exclusions
    assert (loss.source_id, loss.question_id, loss.reason) == (
        source[0]["table"]["uid"],
        question["uid"],
        reason,
    )
    if reason == "unverifiable_derivation":
        assert loss in result.needs_review


@pytest.mark.parametrize(
    "heading",
    [
        "Evergrove (USD billions)",
        "Evergrove (thousands of USD)",
        "Evergrove (USDC millions)",
    ],
)
def test_tatqa_header_must_agree_with_the_monetary_annotation(formal, heading):
    source = _fixture("tatqa")
    report = source[0]
    report["table"]["table"][0][0] = heading
    growth, expense, *_ = report["questions"]
    report["questions"] = [growth, expense]
    result = _import(formal, "tatqa", source)
    assert result.documents[0].case_count == 1
    assert result.exclusion_counts == {"conflicting_annotations": 1}
    assert result.exclusions[0].question_id == expense["uid"]


def test_tatqa_rounded_paragraph_does_not_override_exact_table_scale(formal):
    source = _fixture("tatqa")
    report = source[0]
    question = report["questions"][2]
    report["questions"] = [question]
    report["paragraphs"][0]["text"] = "Combined reserves were $0.014 billion."
    question.update(answer_from="table-text", rel_paragraphs=[1])
    result = _import(formal, "tatqa", source)
    assert not result.exclusions
    assert result.documents[0].case_count == 1


def test_tatqa_rounded_corroboration_still_checks_currency(formal):
    source = _fixture("tatqa")
    report = source[0]
    question = report["questions"][2]
    report["questions"] = [question]
    report["paragraphs"][0]["text"] = "Total reserves were €0.014 billion."
    question.update(answer_from="table-text", rel_paragraphs=[1])
    result = _import(formal, "tatqa", source)
    assert result.exclusion_counts == {"conflicting_annotations": 1}


@pytest.mark.parametrize("cell", ["−14", "- $14", "- 14", "14%", "14 percent"])
def test_tatqa_monetary_span_cannot_drop_a_sign_or_percent(formal, cell):
    source = _fixture("tatqa")
    report = source[0]
    report["questions"] = [report["questions"][2]]
    report["table"]["table"][3][1] = cell
    result = _import(formal, "tatqa", source)
    assert result.exclusion_counts == {"unmappable_evidence": 1}


@pytest.mark.parametrize("cell", ["−97", "- 97", "-$97"])
def test_tatqa_arithmetic_keeps_the_sign_of_an_operand(formal, cell):
    source = _fixture("tatqa")
    report = source[0]
    report["questions"] = [report["questions"][1]]
    report["table"]["table"][2][2] = cell
    result = _import(formal, "tatqa", source)
    assert result.exclusion_counts == {"unmappable_evidence": 1}


def test_tatqa_exact_amount_in_a_paragraph_checks_its_local_scale(formal):
    source = _fixture("tatqa")
    report = source[0]
    report["paragraphs"][0]["text"] = "Total reserves were $14 billion."
    question = report["questions"][2]
    report["questions"] = [question]
    question.update(answer_from="text", rel_paragraphs=[1], table_cells=[])
    result = _import(formal, "tatqa", source)
    assert result.exclusion_counts == {"conflicting_annotations": 1}


@pytest.mark.parametrize(
    "evidence", ["1200", "120.50", "1,120", "-120", "−120", "- 120", "A120"]
)
def test_qasper_extractive_number_needs_a_complete_witness(formal, evidence):
    data = _fixture("qasper")
    doc = next(iter(data.values()))
    doc["abstract"] = f"The project employed {evidence} research assistants."
    question = doc["qas"][0]
    question["question"] = "How many assistants were employed?"
    question["answers"] = [
        {"answer": {"extractive_spans": ["120"], "evidence": [doc["abstract"]]}}
    ]
    doc["qas"] = [question]
    result = _import(formal, "qasper", data)
    assert not result.documents
    assert result.exclusions[0].reason == "unmappable_evidence"
    assert result.exclusions[0].question_id == question["question_id"]


@pytest.mark.parametrize("alias", ["human review", "HR"])
def test_question_must_not_disclose_an_accepted_alias(formal, alias):
    data = _fixture("qasper")
    doc = next(iter(data.values()))
    question = doc["qas"][1]
    if alias not in question["accepted_answers"]:
        question["accepted_answers"].append(alias)
    question["question"] += f" Was it {alias.upper()}?"
    result = _import(formal, "qasper", data)
    assert result.documents[0].case_count == 4
    assert [(e.question_id, e.reason) for e in result.exclusions] == [
        ("labels", "answer_leakage")
    ]


@pytest.mark.parametrize(
    ("heading", "scale", "excluded"),
    [
        ("指标（万元）", "ones", 0),
        ("指标（亿元）", "ones", 4),
        ("指标（美元）", "ones", 4),
        ("指标（万元）", "million", 4),
    ],
)
def test_tatqa_complete_yuan_unit_binds_once(formal, heading, scale, excluded):
    from tests.rag_eval_platform.st024_fixture import _reports

    report = next(_reports())
    report["table"]["table"][0][0] = heading
    for question in report["questions"]:
        if question["unit"] == "万元":
            question["scale"] = scale
    report["table"]["table"][3][2] += "万元"
    report["questions"][-1]["answer"][0] += "万元"
    result = _import(formal, "tatqa", [report])
    assert len(result.exclusions) == excluded
    assert result.documents[0].case_count == 5 - excluded
    assert all(e.reason == "conflicting_annotations" for e in result.exclusions)


def test_exact_arithmetic_supports_grouping_and_compatible_symbols(formal):
    data = _fixture("tatqa")
    q = data[0]["questions"][1]
    q.update(answer="$17", derivation="(97-80)")
    result = _import(formal, "tatqa", data)
    assert not result.exclusions and result.documents[0].case_count == 5
