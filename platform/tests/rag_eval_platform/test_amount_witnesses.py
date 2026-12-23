"""Verify the units of cited amounts and preserve previously published Releases."""

import pytest

from rag_eval.datasets import _public_gold
from rag_eval.datasets.public_import import load_pinned_import, verify_public_import
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_public_import import _fixture, _import


def _replay(catalog, report, monkeypatch, rejected, reason, path):
    # The old importer checked bare numbers. Retain all five cases for its
    # publication, then run the strict checks in the same immutable catalog.
    with monkeypatch.context() as old:
        old.setattr(_public_gold, "verify_derivation", lambda *a, **kw: None)
        old.setattr(_public_gold, "verify_numeric_span", lambda *a, **kw: None)
        original = _import(catalog, "tatqa", [report])
    (before,) = original.documents
    assert before.case_count == 5
    with pytest.raises(ValueError, match=f"{rejected}.*review and reimport"):
        verify_public_import(catalog, original.digest)
    repaired = _import(catalog, "tatqa", [report])
    (loss,) = repaired.exclusions
    assert loss.question_id == rejected
    assert loss.reason == "dimension_conflict_" + reason
    assert path in loss.evidence_paths
    (after,) = repaired.documents
    assert before.release_id != after.release_id
    assert before.mapping_digest == after.mapping_digest
    previous = catalog.resolve_native_benchmark(before.release_id)
    current = catalog.resolve_native_benchmark(after.release_id)
    assert set(current.case_ids) == set(previous.case_ids) - {rejected}
    assert load_pinned_import(catalog, original.digest) == original


@pytest.mark.parametrize(
    "index, amount, reason",
    [
        (2, "14 pct", "percent_as_amount"),
        (2, "14 euros", "currency"),
        (2, "14 USD per share", "denominator"),
        (2, "($14)", "accounting_sign"),
        (1, "97 euros", "currency"),
        (1, "97 bps", "basis_points"),
        (1, "97 USD per share", "denominator"),
        (1, "(97)", "accounting_sign"),
        (1, "97-", "accounting_sign"),
        (1, "97−", "accounting_sign"),
        (1, "$97 −", "accounting_sign"),
        (2, "14 USD-", "accounting_sign"),
    ],
)
def test_amount_witness_keeps_its_unit_and_accounting_sign(
    tmp_path, monkeypatch, index, amount, reason
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    row, col = (2, 2) if index == 1 else (3, 1)
    report["table"]["table"][row][col] = amount
    _replay(
        catalog,
        report,
        monkeypatch,
        report["questions"][index]["uid"],
        reason,
        f"/table/table/{row}/{col}",
    )


@pytest.mark.parametrize("value", ["14%", "14"])
def test_percent_annotation_cannot_override_a_question_in_dollars(
    tmp_path, monkeypatch, value
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    question = report["questions"][2]
    question.update(unit="%", scale="percent")
    if value == "14":
        question.update(question="How much cash in USD?")
    report["table"]["table"][3][1] = value
    _replay(
        catalog,
        report,
        monkeypatch,
        "reserves",
        "amount_as_percent",
        "/table/table/3/1",
    )


@pytest.mark.parametrize(
    "formula, answer, reason",
    [
        ("(150 - 120) / 120", 0.25, "percent_scale"),
        ("(150 - 120) / 120 * 100 * 100", 2500, "percent_scale"),
        ("(150 - 100) / 100 * 100", 50, "unwitnessed_percent_base"),
    ],
)
def test_percentage_growth_requires_one_conversion_and_a_cited_base(
    tmp_path, monkeypatch, formula, answer, reason
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["questions"][0].update(derivation=formula, answer=answer)
    _replay(catalog, report, monkeypatch, "growth-rate", reason, "/table/table/1/2")


def test_hyphenated_expression_is_not_a_trailing_minus(tmp_path):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][2][2] = "$97-million expense"
    result = _import(catalog, "tatqa", [report])
    assert not result.exclusions
    (doc,) = result.documents
    release = catalog.resolve_native_benchmark(doc.release_id)
    case = next(c for c in release.cases if c.case_id == "expense-increase")
    assert case.gold.answer.canonical == "17"


@pytest.mark.parametrize("negative", ["($97)", "97-", "97−", "−97"])
def test_accounting_operand_and_percentage_extraction_keep_valid_signs_and_units(
    tmp_path, negative
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][2][1:] = ["80 US dollars", negative]
    report["questions"][1].update(
        question="How did operating expenses change in millions of USD?",
        derivation="-97 - 80",
        answer=-177,
    )
    report["questions"][0]["question"] = (
        "What percentage did revenue grow, as measured in USD?"
    )
    report["questions"][2].update(
        question="What was the rate?", unit="%", scale="percent"
    )
    report["table"]["table"][3][1] = "14 pct"
    result = _import(catalog, "tatqa", [report])
    assert not result.exclusions
    (doc,) = result.documents
    release = catalog.resolve_native_benchmark(doc.release_id)
    gold = {c.case_id: c.gold.answer for c in release.cases}
    assert gold["expense-increase"].canonical == "-177"
    assert gold["growth-rate"].unit == gold["reserves"].unit == "%"


@pytest.mark.parametrize(
    "index,row,column,text,reason",
    [
        (1, 2, 2, "97 (percent)", "percent_as_amount"),
        (1, 2, 2, "97-percent", "percent_as_amount"),
        (1, 2, 2, "97 (%)", "percent_as_amount"),
        (1, 2, 2, "97（％）", "percent_as_amount"),
        (1, 2, 2, "97 (USD/share)", "denominator"),
        (1, 2, 2, "97 USD (per share)", "denominator"),
        (1, 2, 2, "97-bps", "basis_points"),
        (1, 2, 2, "C$97", "currency"),
        (2, 3, 1, "14 (percent)", "percent_as_amount"),
        (2, 3, 1, "C$14", "currency"),
        (2, 3, 1, "14 (AU$)", "currency"),
        (2, 3, 1, "￥14", "currency"),
    ],
)
def test_local_unit_markers_cannot_be_dropped_by_punctuation(
    tmp_path, index, row, column, text, reason
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][row][column] = text
    target = report["questions"][index]
    report["questions"] = [target, report["questions"][3]]
    result = _import(catalog, "tatqa", [report])
    (loss,) = result.exclusions
    assert loss.question_id == target["uid"]
    assert loss.reason == "dimension_conflict_" + reason
    assert loss.evidence_paths == (f"/table/table/{row}/{column}",)
    (document,) = result.documents
    assert catalog.resolve_native_benchmark(document.release_id).case_ids == (
        "revenue-driver",
    )


@pytest.mark.parametrize(
    "amount",
    [
        "150 billion",
        "150-billion",
        "150 (billion)",
        "billion 150",
        "150 USD billion",
        "€150",
        "150 (EUR)",
        "150 HK$",
        "CA$150",
    ],
)
def test_growth_checks_explicit_cell_units_against_the_table_header(tmp_path, amount):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][1][2] = amount
    report["questions"] = report["questions"][:1]
    result = _import(catalog, "tatqa", [report])
    assert not result.documents
    (loss,) = result.exclusions
    assert loss.question_id == "growth-rate"
    assert loss.reason == "dimension_conflict_incompatible_operands"
    assert loss.evidence_paths == ("/table/table/0/0", "/table/table/1/2")


@pytest.mark.parametrize(
    "currency,before,after",
    [
        ("USD", "120", "US$150 million"),
        ("USD", "120 (USD)", "150-million"),
        ("CAD", "C$120", "CA$150"),
        ("AUD", "A$120", "AU$150"),
        ("HKD", "HK$120", "150 HK$"),
        ("JPY", "¥120", "￥150"),
        ("CNY", "CNY 120", "￥150"),
        ("EUR", "120 euros", "€150"),
    ],
)
def test_growth_keeps_compatible_markers_and_ignores_unrelated_columns(
    tmp_path, currency, before, after
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    table = report["table"]["table"]
    table[0][0] = f"Evergrove ({currency} millions)"
    table[1][1:] = [before, after]
    for row in table:
        row.append("Unrelated (GBP billions)" if row is table[0] else "N/A")
    report["questions"] = report["questions"][:1]
    result = _import(catalog, "tatqa", [report])
    assert not result.exclusions
    (document,) = result.documents
    (case,) = catalog.resolve_native_benchmark(document.release_id).cases
    assert (case.gold.answer.canonical, case.gold.answer.unit) == ("25", "%")


@pytest.mark.parametrize(
    "amount", ["97-million", "$97 million", "US$97 million", "97 (million USD)"]
)
def test_hyphen_and_wrappers_preserve_matching_currency_and_scale(tmp_path, amount):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][2][2] = amount
    report["questions"] = [report["questions"][1]]
    assert not _import(catalog, "tatqa", [report]).exclusions


def test_growth_checks_table_metadata_when_the_header_is_silent(tmp_path):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"].update(currency="USD", scale="million")
    report["table"]["table"][0][0] = "Evergrove"
    report["table"]["table"][1][2] = "€150 billion"
    report["questions"] = report["questions"][:1]
    (loss,) = _import(catalog, "tatqa", [report]).exclusions
    assert set(loss.evidence_paths) == {
        "/table/currency",
        "/table/scale",
        "/table/table/1/2",
    }


@pytest.mark.parametrize("whole_table", [False, True])
@pytest.mark.parametrize(
    "question,location,label,cell,reason",
    [
        (0, (0, 2), "FY2024 (%)", (1, 2), "incompatible_operands"),
        (1, (0, 2), "FY2024 (%)", (2, 2), "percent_as_amount"),
        (1, (2, 0), "Operating expenses (%)", (2, 1), "percent_as_amount"),
        (1, (0, 0), "Evergrove (percent)", (2, 1), "percent_as_amount"),
        (1, (2, 0), "Operating expenses per share", (2, 2), "denominator"),
        (2, (0, 1), "FY2023 (USD/share)", (3, 1), "denominator"),
        (2, (3, 0), "Exchange rate (CNY/USD)", (3, 1), "denominator"),
        (2, (3, 0), "Cash ratio", (3, 1), "denominator"),
        (2, (3, 0), "Spread (basis points)", (3, 1), "basis_points"),
    ],
)
def test_amount_uses_only_its_row_column_and_common_headers(
    tmp_path, whole_table, question, location, label, cell, reason
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    row, column = location
    report["table"]["table"][row][column] = label
    target = report["questions"][question]
    if whole_table:
        target.pop("table_cells")
    report["questions"] = [target, report["questions"][3]]
    result = _import(catalog, "tatqa", [report])
    (loss,) = result.exclusions
    assert loss.question_id == target["uid"]
    assert loss.reason == "dimension_conflict_" + reason
    assert f"/table/table/{row}/{column}" in loss.evidence_paths
    assert f"/table/table/{cell[0]}/{cell[1]}" in loss.evidence_paths
    (document,) = result.documents
    assert catalog.resolve_native_benchmark(document.release_id).case_ids == (
        "revenue-driver",
    )


@pytest.mark.parametrize("whole_table", [False, True])
def test_cash_quote_ignores_unrelated_rows_and_columns(tmp_path, whole_table):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    grid = report["table"]["table"]
    grid[0][0] = "Evergrove (USD millions, except per-share data)"
    grid[0][2] = "FY2024 (GBP billions)"
    grid[2][0] = "Operating expenses (%)"
    grid[2][2] = "£97 billion"
    target = report["questions"][2]
    if whole_table:
        target.pop("table_cells")
    report["questions"] = [target]
    result = _import(catalog, "tatqa", [report])
    assert not result.exclusions
    (doc,) = result.documents
    (case,) = catalog.resolve_native_benchmark(doc.release_id).cases
    assert case.gold.answer.unit == "million USD"


@pytest.mark.parametrize(
    "heading,value,eligible",
    [
        ("Cash reserves", "14", False),
        ("Cash reserves", "14 pct", True),
        ("Cash ratio", "14%", True),
        ("Cash ratio (%)", "14", True),
        ("Cash ratio (%)", "USD 14", False),
        ("Exchange rate (USD/EUR)", "14", False),
    ],
)
def test_percentage_quotes_need_consistent_local_units(
    tmp_path, heading, value, eligible
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][3][:2] = [heading, value]
    target = report["questions"][2]
    target.update(question="What was the rate?", unit="%", scale="percent")
    report["questions"] = [target]
    result = _import(catalog, "tatqa", [report])
    assert bool(result.documents) == eligible
    if not eligible:
        (loss,) = result.exclusions
        assert "/table/table/3/1" in loss.evidence_paths


def test_multi_row_header_constrains_the_referenced_column(tmp_path):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["header_rows"] = 2
    report["table"]["table"].insert(1, ["", "USD/share", ""])
    target = report["questions"][2]
    target["table_cells"] = [[4, 1]]
    report["questions"] = [target]
    (loss,) = _import(catalog, "tatqa", [report]).exclusions
    assert loss.evidence_paths == ("/table/table/1/1", "/table/table/4/1")
