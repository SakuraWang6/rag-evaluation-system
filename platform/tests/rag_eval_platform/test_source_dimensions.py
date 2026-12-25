"""Source units stay attached to individual operands and cardinalities (#20, #54)."""

import pytest

from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_answer_scope import _artifact
from tests.rag_eval_platform.test_financial_projection import _report
from tests.rag_eval_platform.test_financial_semantics import _years
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.fixture
def catalog(tmp_path):
    return PlatformService(PlatformPaths(tmp_path)).formal_datasets


def _read(catalog, report):
    result = _import(catalog, "tatqa", [report])
    cases = {
        case.case_id: case
        for doc in result.documents
        for case in catalog.resolve_native_benchmark(doc.release_id).cases
    }
    return cases, result.exclusions


def _judge(case, reply, expected):
    verdict = _artifact(case, reply).answer_judgment
    assert (verdict.status.value, verdict.value) == ("observed", expected), reply


@pytest.mark.parametrize("position", ["corner", "unit", "title"])
@pytest.mark.parametrize("exception", ["USD thousands", "EUR millions"])
def test_conflicting_exception_cannot_supply_a_published_amount(
    catalog, position, exception
):
    report, grid, question = _report()
    declaration = f"USD millions except operating expenses in {exception}"
    if position == "corner":
        grid[0][0] = declaration
        path = "/table/table/0/0"
    else:
        report["table"][position] = declaration
        path = f"/table/{position}"
    cases, (loss,) = _read(catalog, report)
    assert set(cases) == {"revenue-driver"}
    assert loss.question_id == question["uid"]
    assert loss.reason == "conflicting_annotations"
    assert {path, "/table/table/2/1", "/table/table/2/2"} <= set(loss.evidence_paths)


@pytest.mark.parametrize(
    "declaration",
    [
        "USD millions except for operating expenses in thousands",
        "USD millions, EXCEPT Operating Expenses (USD thousands)",
        "Evergrove (USD millions, except operating expenses in USD thousands)",
    ],
)
@pytest.mark.parametrize("whole_table", [True, False])
def test_each_operand_uses_its_own_row_exception(catalog, declaration, whole_table):
    report, grid, expense = _report()
    grid[0][0] = declaration
    expense.update(
        scale="thousand",
        question="How much did operating expenses rise in thousands of USD?",
    )
    cash = _fixture("tatqa")[0]["questions"][2]
    if whole_table:
        expense.pop("table_cells")
        cash.pop("table_cells")
    report["questions"] = [expense, cash]
    cases, losses = _read(catalog, report)
    assert not losses
    increase, quote = cases[expense["uid"]], cases[cash["uid"]]
    assert increase.gold.answer.unit == "thousand USD"
    assert quote.gold.answer.unit == "million USD"
    _judge(increase, "$17 thousand", "correct")
    _judge(increase, "$17 million", "incorrect")
    _judge(quote, "$14 million", "correct")
    _judge(quote, "$14 thousand", "incorrect")


@pytest.mark.parametrize("reverse", [False, True])
def test_one_column_exception_does_not_change_other_operands(catalog, reverse):
    report, grid, expense = _report()
    grid[0][0] = "USD millions except FY2024 in USD thousands"
    if reverse:
        expense["table_cells"].reverse()
    cases, (loss,) = _read(catalog, report)
    assert set(cases) == {"revenue-driver"}
    assert loss.reason == "conflicting_annotations"
    assert set(loss.evidence_paths) == {"/table/table/0/0", "/table/table/2/2"}


@pytest.mark.parametrize(
    "clause",
    ["operating expenses", "operating expenses in widgets", "certain items in EUR"],
)
def test_indeterminate_unit_exception_requires_review(catalog, clause):
    report, grid, _ = _report()
    grid[0][0] = "USD millions except " + clause
    cases, (loss,) = _read(catalog, report)
    assert set(cases) == {"revenue-driver"}
    assert loss.reason == "ambiguous_unit_exception"
    assert {"/table/table/0/0", "/table/table/2/2"} <= set(loss.evidence_paths)


@pytest.mark.parametrize("other", ["per-share data", "cash reserves in EUR millions"])
def test_unrelated_exception_does_not_change_an_ordinary_total(catalog, other):
    report, grid, expense = _report()
    grid[0][0] = "Evergrove (USD millions, except " + other + ")"
    cases, losses = _read(catalog, report)
    assert not losses
    _judge(cases[expense["uid"]], "$17 million", "correct")


def _customers(question="How many customers were there?"):
    report = _years(2, question=question, table_cells=[[1, 1]])
    report["table"] = {
        "uid": "counts",
        "table": [["Metric", "FY2024"], ["Customer count", "2"]],
    }
    report["paragraphs"] = []
    return report


@pytest.mark.parametrize(
    "path,value",
    [
        ("1/0", "Customer count (millions)"),
        ("1/0", "Customer count (1,000)"),
        ("1/0", "Customer count (in hundreds)"),
        ("1/0", "Customer count × 100"),
        ("1/0", "Customers in 10,000s"),
        ("0/1", "Customers in 100,000s"),
        ("0/1", "FY2024, hundreds of customers"),
        ("0/0", "Counts (100s)"),
        ("0/1", "in M"),
        ("0/1", "FY2024 (thousands)"),
        ("0/0", "Counts (millions)"),
        ("1/1", "2 million"),
        ("1/1", "2 hundred"),
        ("1/1", "2 × 100"),
        ("1/1", "2 MM"),
        ("unit", "millions"),
        ("unit", "Customer count (in hundreds)"),
        ("unit", "100"),
        ("unit", "M"),
        ("scale", "1,000"),
        ("scale", "hundreds"),
        ("title", "Customer counts (in millions)"),
        ("0/0", "Units except customer count in millions"),
        ("0/0", "Units except customer count in hundreds"),
    ],
)
@pytest.mark.parametrize("whole_table", [True, False])
def test_scaled_count_does_not_supply_a_unit_cardinality(
    catalog, path, value, whole_table
):
    report = _customers()
    if whole_table:
        report["questions"][0].pop("table_cells")
    if "/" in path:
        row, column = map(int, path.split("/"))
        report["table"]["table"][row][column] = value
        origin = f"/table/table/{path}"
    else:
        report["table"][path] = value
        origin = f"/table/{path}"
    cases, (loss,) = _read(catalog, report)
    assert not cases
    assert loss.reason == "dimension_conflict_count_scale"
    assert loss.question_id == "years"
    assert {origin, "/table/table/1/1"} <= set(loss.evidence_paths)


@pytest.mark.parametrize(
    "question",
    [
        "How many million customers were there?",
        "What is the number of customers in millions?",
        "What value in millions is displayed for the customer count?",
    ],
)
def test_requested_scale_cannot_become_a_count_alias(catalog, question):
    report = _customers(question)
    report["table"]["table"][1][0] += " (millions)"
    cases, (loss,) = _read(catalog, report)
    assert not cases
    assert loss.reason == "invalid_count_scale"
    assert {"/table/table/1/0", "/table/table/1/1"} <= set(loss.evidence_paths)


def test_counting_rows_does_not_count_millions_of_customers(catalog):
    report = _customers("How many rows list customer totals?")
    report["table"]["table"][0][0] = "Customer totals (millions)"
    report["table"]["table"].append(["Corporate customers", "3"])
    report["questions"][0]["table_cells"] = [[1, 1], [2, 1]]
    cases, losses = _read(catalog, report)
    assert not losses
    assert cases["years"].gold.answer.unit == "count"
    _judge(cases["years"], "2", "correct")
    _judge(cases["years"], "2,000,000", "incorrect")


def test_unscaled_cardinality_keeps_its_object_and_unrelated_rows(catalog):
    report = _customers()
    report["table"]["table"].append(["Expenses (USD millions)", "2"])
    cases, losses = _read(catalog, report)
    assert not losses
    case = cases["years"]
    assert case.gold.answer.accepted_values == ("2 customers",)
    _judge(case, "2 customers", "correct")
    _judge(case, "2,000,000", "incorrect")
    _judge(case, "2 million customers", "incorrect")


@pytest.mark.parametrize("field", ["unit", "title"])
def test_explicit_currency_exception_can_match_its_annotation(catalog, field):
    report, grid, expense = _report()
    grid[0][0] = "Evergrove"
    report["table"][field] = "USD millions except operating expenses in EUR millions"
    expense.update(
        unit="EUR",
        question="How much did operating expenses rise in millions of EUR?",
    )
    cases, losses = _read(catalog, report)
    assert not losses
    increase = cases[expense["uid"]]
    assert increase.gold.answer.unit == "million EUR"
    _judge(increase, "17 million EUR", "correct")
    _judge(increase, "$17 million", "incorrect")


@pytest.mark.parametrize(
    "clause",
    [
        "operating expenses in USD",
        "revenue in EUR millions and operating expenses in USD thousands",
        "revenue in EUR millions, except operating expenses in USD thousands",
        "revenue in EUR millions / operating expenses in USD thousands",
    ],
)
def test_a_partial_exception_cannot_authorize_the_default(catalog, clause):
    report, grid, _ = _report()
    grid[0][0] = "USD millions except " + clause
    cases, (loss,) = _read(catalog, report)
    assert set(cases) == {"revenue-driver"}
    assert loss.reason == "ambiguous_unit_exception"
    assert "/table/table/0/0" in loss.evidence_paths


def test_a_count_explicitly_exempt_from_scaling_still_uses_objects(catalog):
    report = _customers()
    report["table"]["unit"] = "Millions except customer count in ones"
    cases, losses = _read(catalog, report)
    assert not losses
    _judge(cases["years"], "2 customers", "correct")
    _judge(cases["years"], "2 million customers", "incorrect")


@pytest.mark.parametrize(
    "question",
    [
        "How many customers (millions) were there?",
        "How many thousand active customers were there?",
        "How many hundreds of customers were there?",
        "What is the customer count expressed as hundreds?",
    ],
)
def test_scaled_question_is_ambiguous_even_without_a_table_label(catalog, question):
    report = _customers(question)
    cases, (loss,) = _read(catalog, report)
    assert not cases
    assert loss.reason == "invalid_count_scale"
    assert "/table/table/1/1" in loss.evidence_paths


@pytest.mark.parametrize(
    "row,question",
    [
        ("Days worked (thousands)", "How many days were worked by employees?"),
        ("Days worked (thousands)", "How many days did employees work?"),
        ("Records sold (millions)", "How many records were sold?"),
        (
            "Customer count (millions)",
            "How many customers were there in the number of periods shown?",
        ),
        ("Customer count (m)", "How many customers were there?"),
    ],
)
def test_a_scaled_subject_is_not_a_count_of_rows(catalog, row, question):
    report = _customers(question)
    report["table"]["table"][1][0] = row
    cases, (loss,) = _read(catalog, report)
    assert not cases
    assert loss.reason == "dimension_conflict_count_scale"
    assert set(loss.evidence_paths) == {"/table/table/1/0", "/table/table/1/1"}


@pytest.mark.parametrize(
    "title",
    [
        "Millions of customers",
        "Customers in thousands worldwide",
        "Customer count (thousand subscribers)",
        "Customers - millions",
        "Total number of subscribers in millions of customers",
        "(in millions of customers)",
        "All customer counts in this table are expressed as millions",
        "Customer count — expressed as millions of people",
        "Customer counts: figures represent millions of subscribers",
        "Customer count × 1,000,000",
        "Customer count × 1000000",
        "Customer count, multiplied by one million",
        "Number of customers (hundreds of thousands)",
        "Rounded to nearest million customers",
        "Customers in tens of thousands",
        "Clients (× 10⁶)",
        "Customer count (× 2,000)",
        "Customer count × 1.000.000",
        "Number of customers (100 thousands)",
        "Counts in units of one million",
        "Customers (in MM)",
        "Number of customers (in mil.)",
        "10,000s of customers",
    ],
)
def test_scale_in_title_can_be_followed_by_the_counted_subject(catalog, title):
    report = _customers()
    report["table"]["title"] = title
    cases, (loss,) = _read(catalog, report)
    assert not cases
    assert loss.reason == "dimension_conflict_count_scale"
    assert set(loss.evidence_paths) == {"/table/title", "/table/table/1/1"}


@pytest.mark.parametrize(
    "title",
    [
        "Fortune 100 customers by segment",
        "Class B customers",
        "Million Dollar Club",
        "Customer count × 1",
        "Customers (100 or more employees)",
        "Millions except customer count in ones",
    ],
)
def test_count_labels_cannot_borrow_an_unselected_multiplier(catalog, title):
    report = _customers()
    report["table"]["title"] = title
    grid = report["table"]["table"]
    grid[0].append("FY2023 (hundreds)")
    grid[1].append("2")
    grid.append(["Other counts × 1,000,000", "2", "2"])
    cases, losses = _read(catalog, report)
    assert not losses
    _judge(cases["years"], "2 customers", "correct")
    _judge(cases["years"], "2,000,000", "incorrect")


@pytest.mark.parametrize(
    "unit",
    [
        "Class B customers",
        "Customers in Class K",
        "Top 1000",
        "Ones except expenses in hundreds",
    ],
)
def test_count_unit_metadata_can_name_a_class_or_an_exempt_metric(catalog, unit):
    report = _customers()
    report["table"]["unit"] = unit
    report["table"]["table"].append(["Expenses", "100"])
    cases, losses = _read(catalog, report)
    assert not losses
    _judge(cases["years"], "2 customers", "correct")
