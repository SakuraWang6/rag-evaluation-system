"""Freeze verified TAT-QA quantities and count nouns through the public importer."""

import pytest

from rag_eval.evaluation.answers import score_answer
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_financial_semantics import _years
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.fixture
def formal(tmp_path):
    return PlatformService(PlatformPaths(tmp_path)).formal_datasets


def _report(index=1):
    report = _fixture("tatqa")[0]
    question = report["questions"][index]
    report["questions"] = [question, report["questions"][3]]
    return report, report["table"]["table"], question


def _publish(formal, report, *, rejected=False):
    # _import reprojects the immutable source and verifies the exclusion ledger.
    ledger = _import(formal, "tatqa", [report])
    (document,) = ledger.documents
    release = formal.resolve_native_benchmark(document.release_id)
    answers = {case.case_id: case.gold.answer for case in release.cases}
    if "revenue-driver" in answers:
        text = answers.pop("revenue-driver")
        assert (
            text.kind == "text" and score_answer("new wholesale contracts", text).passed
        )
    assert bool(ledger.exclusions) == rejected, (ledger.exclusions, answers)
    if rejected:
        assert not answers
        (loss,) = ledger.exclusions
        assert loss.question_id == report["questions"][0]["uid"]
        assert loss.reason and loss.evidence_paths
        return loss
    (answer,) = answers.values()
    return answer


@pytest.mark.parametrize("level", ["document", "table"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("currency", "EUR"),
        ("unit", "EUR"),
        ("unit", "USD billions"),
        ("unit", "USD 000s"),
        ("unit", "USD K"),
        ("scale", "billion"),
        ("scale", "k"),
        ("scale", "1,000"),
        ("title", "All amounts in billions of US dollars"),
        ("title", "Operating expenses (in millions of EUR)"),
    ],
)
def test_declarations_constrain_the_cited_amount(formal, level, field, value):
    report, _, _ = _report()
    target = report if level == "document" else report["table"]
    target[field] = value
    loss = _publish(formal, report, rejected=True)
    assert ("/" if level == "document" else "/table/") + field in loss.evidence_paths
    assert "/table/table/2/2" in loss.evidence_paths


def test_title_is_not_itself_a_currency_or_ratio_declaration(formal):
    report, _, _ = _report()
    report["title"] = "Dollar General"
    report["table"]["title"] = "Revenue and operating margins"
    assert _publish(formal, report).unit == "million USD"


@pytest.mark.parametrize(
    "cell",
    [
        "97 (in billions)",
        "97 (in bn)",
        "97 (in USD K)",
        "97 (in B)",
        "97 (in 1,000)",
        "97 (in USD 1,000)",
        "97 (in 1,000 USD)",
        "97 (in Canadian dollars)",
        "97K",
        "97 K",
        "97 B",
        "97 [in EUR millions]",
        "97 (in millions of euros)",
        "97 (amounts in billions)",
        "97 million NZD",
        "97 (in $000s)",
        "97 (in $'000)",
        "97 百万欧元",
        "97 十亿美元",
    ],
)
def test_qualified_local_declaration_applies_to_the_operand(formal, cell):
    report, table, _ = _report()
    table[2][2] = cell
    assert "/table/table/2/2" in _publish(formal, report, rejected=True).evidence_paths


@pytest.mark.parametrize(
    "question",
    [
        "How much did operating expenses rise, in millions of euros?",
        "How much did operating expenses rise, in billions of USD?",
        "By what percentage did expenses rise, measured in USD?",
        "How much did operating expenses per share rise in millions of USD?",
        "How much did operating expenses per diluted share rise in millions of USD?",
        "How much did operating expenses rise in millions of NZD?",
    ],
)
def test_a_conflicting_question_keeps_the_source_locations(formal, question):
    report, _, target = _report()
    target["question"] = question
    loss = _publish(formal, report, rejected=True)
    assert "/table/table/2/2" in loss.evidence_paths


def test_a_rate_still_requires_compatible_currencies_in_the_question(formal):
    report, _, target = _report(0)
    target["question"] = "By what percentage did revenue grow as measured in EUR?"
    loss = _publish(formal, report, rejected=True)
    assert "/table/table/0/0" in loss.evidence_paths


def test_total_revenue_cannot_support_a_per_share_growth_question(formal):
    report, _, target = _report(0)
    target["question"] = (
        "By what percentage did revenue per share grow from FY2023 to FY2024?"
    )
    loss = _publish(formal, report, rejected=True)
    assert loss.reason == "dimension_conflict_denominator"
    assert "/table/table/1/2" in loss.evidence_paths


@pytest.mark.parametrize(
    "quantity", ["cash reserves ratio", "cash reserves per share", "cash reserves rate"]
)
def test_a_ratio_question_cannot_publish_an_absolute_amount(formal, quantity):
    report, _, target = _report(2)
    target["question"] = f"What was the {quantity} in FY2023?"
    loss = _publish(formal, report, rejected=True)
    assert loss.reason == "dimension_conflict_denominator"
    assert "/table/table/3/1" in loss.evidence_paths


@pytest.mark.parametrize(
    "amount",
    ["97 百万美元", "97 (in $000000s)", "97 (in M)", "97 (in USD 1,000,000)"],
)
def test_equivalent_local_scale_remains_eligible(formal, amount):
    report, table, _ = _report()
    table[2][2] = amount
    gold = _publish(formal, report)
    assert gold.unit == "million USD" and score_answer("17 million USD", gold).passed


@pytest.mark.parametrize(
    "scale,short,factor,reply",
    [
        ("thousand", "K", "1,000", "17,000 USD"),
        ("million", "M", "1,000,000", "17,000,000 USD"),
    ],
)
def test_consistent_scale_declarations_preserve_the_amount(
    formal, scale, short, factor, reply
):
    report, table, question = _report()
    report.update(unit=f"USD {short}", scale=short.lower())
    report["table"]["scale"] = factor
    table[0][0] = f"Evergrove (USD {scale}s)"
    table[2][2] = f"97 (in USD {short})"
    question.update(
        scale=scale,
        question=f"How much did operating expenses rise in {scale}s of USD?",
    )
    gold = _publish(formal, report)
    assert (gold.canonical, gold.unit) == ("17", f"{scale} USD")
    assert score_answer(reply, gold).passed
    assert not score_answer("17 B USD", gold).passed


@pytest.mark.parametrize(
    "code,name,other_code,other_name",
    [
        ("CAD", "Canadian dollars", "USD", "US dollars"),
        ("USD", "US dollars", "CAD", "Canadian dollars"),
    ],
)
def test_named_dollars_match_only_their_own_currency(
    formal, code, name, other_code, other_name
):
    report, table, question = _report()
    table[0][0] = f"Evergrove ({code} millions)"
    table[2][2] = f"97 (in {name})"
    question.update(
        unit=code,
        question=f"How much did operating expenses rise in millions of {code}?",
    )
    gold = _publish(formal, report)
    assert (gold.canonical, gold.unit) == ("17", f"million {code}")
    for currency in (code, name, other_code, other_name):
        for reply in (f"{currency} 17 million", f"17 million {currency}"):
            assert score_answer(reply, gold).passed == (currency in (code, name)), reply


def test_a_grouped_operand_is_not_a_scale_declaration(formal):
    report, table, question = _report()
    table[2][2] = "1,000"
    question.update(answer=920, derivation="1,000 - 80")
    gold = _publish(formal, report)
    assert (gold.canonical, gold.unit) == ("920", "million USD")
    assert score_answer("920 million USD", gold).passed


@pytest.mark.parametrize(
    "formula", ["(150 / 120 - 1) * 100", "100 * (150 / 120 - 1.0)"]
)
def test_relative_growth_can_subtract_a_dimensionless_identity(formal, formula):
    report, _, question = _report(0)
    question["derivation"] = formula
    gold = _publish(formal, report)
    assert (gold.canonical, gold.unit) == ("25", "%")
    assert score_answer("25%", gold).passed


@pytest.mark.parametrize(
    "formula", ["(150 / 1 - 1) * 100", "(150 - 1) / 120 * 100", "(150 / 120 - 2) * 100"]
)
def test_unwitnessed_amounts_and_bases_are_not_scalar_identities(formal, formula):
    report, _, question = _report(0)
    question["derivation"] = formula
    ledger = _import(formal, "tatqa", [report])
    (loss,) = ledger.exclusions
    assert loss.question_id == question["uid"]
    assert loss.reason == "unmappable_evidence"


@pytest.mark.parametrize(
    "span",
    [
        "14 million EUR",
        "EUR 14 million",
        "14 (in billions)",
        "14 million dollars per share",
        "about €14 million",
    ],
)
def test_an_amount_cannot_bypass_verification_as_free_text(formal, span):
    report, table, question = _report(2)
    table[3][1] = span
    question.update(answer=[span])
    assert "/table/table/3/1" in _publish(formal, report, rejected=True).evidence_paths


@pytest.mark.parametrize("span", ["14bn", "14bps", "14K", "14万欧元", "14亿元"])
def test_attached_numeric_units_cannot_become_text_when_annotations_are_empty(
    formal, span
):
    report, table, question = _report(2)
    table[3][1] = span
    question.update(answer=[span], unit="", scale="")
    assert "/table/table/3/1" in _publish(formal, report, rejected=True).evidence_paths


@pytest.mark.parametrize(
    "span",
    [
        "14 million USD",
        "USD 14 million",
        "$14 million",
        "14 (in millions of USD)",
        "14m USD",
        "14 M USD",
        "USD 14mn",
        "$14m",
    ],
)
def test_amount_span_reopens_as_numeric_gold(formal, span):
    report, table, question = _report(2)
    report["unit"] = "USD"
    report["table"]["unit"] = "millions of dollars"
    table[3][1] = span
    question.update(answer=[span])
    answer = _publish(formal, report)
    assert (answer.kind, answer.canonical, answer.unit) == (
        "numeric",
        "14",
        "million USD",
    )
    assert score_answer("14,000,000 USD", answer).passed
    assert not score_answer("14 million EUR", answer).passed


def _margins(term):
    report, table, question = _report()
    table[0][0] = "Operating performance"
    table[2] = ["Operating margin", "80%", "97%"]
    question.update(
        question=f"By how many {term} did the operating margin change?",
        unit="%",
        scale="percent",
    )
    return report, question


@pytest.mark.parametrize("term", ["basis points", "percentage points", "bps", "pp"])
@pytest.mark.parametrize("relative", [False, True])
def test_a_point_question_cannot_publish_a_percent(formal, term, relative):
    report, question = _margins(term)
    if relative:
        question.update(derivation="(97 - 80) / 80 * 100", answer=21.25)
    loss = _publish(formal, report, rejected=True)
    assert "/table/table/2/2" in loss.evidence_paths


@pytest.mark.parametrize(
    "unit,formula,result",
    [("percentage points", "97 - 80", 17), ("basis points", "(97 - 80) * 100", 1700)],
)
def test_verified_point_difference_round_trips_and_scores(
    formal, unit, formula, result
):
    report, question = _margins(unit)
    question.update(unit=unit, scale="ones", derivation=formula, answer=result)
    gold = _publish(formal, report)
    assert (gold.kind, gold.canonical, gold.unit) == ("numeric", str(result), unit)
    for reply in ("17 percentage points", "1700 bps"):
        assert score_answer(reply, gold).passed
    for reply in ("17%", "21.25%", "17 basis points"):
        assert not score_answer(reply, gold).passed


def test_relative_growth_of_percentages_requires_the_base(formal):
    report, question = _margins("percentage points")
    question["question"] = "By what percentage did the operating margin grow?"
    assert "/table/table/2/2" in _publish(formal, report, rejected=True).evidence_paths
    question.update(derivation="(97 - 80) / 80 * 100", answer=21.25)
    gold = _publish(formal, report)
    assert score_answer("21.25%", gold).passed
    assert not score_answer("17 percentage points", gold).passed


@pytest.mark.parametrize(
    "term,unit,formula,result",
    [
        ("basis points", "pp", "97 - 80", 17),
        ("percentage points", "bps", "(97 - 80) * 100", 1700),
        ("percentage points", "pp", "(97 - 80) / 80 * 100", 21.25),
        ("basis points", "bps", "97 - 80", 17),
        ("percentage points", "pp", "97 + 80", 177),
    ],
)
def test_point_units_require_a_matching_difference_and_conversion(
    formal, term, unit, formula, result
):
    report, question = _margins(term)
    question.update(unit=unit, scale="", derivation=formula, answer=result)
    loss = _publish(formal, report, rejected=True)
    assert "/table/table/2/1" in loss.evidence_paths


@pytest.mark.parametrize(
    "label,canonical", [("pp", "percentage points"), ("bps", "basis points")]
)
def test_point_quotes_preserve_the_exact_denomination(formal, label, canonical):
    report, table, question = _report(2)
    table[3][:2] = ["Reported change", f"14 {label}"]
    question.update(
        question=f"What was the change in {canonical}?",
        unit=label,
        scale="",
        answer=[f"14 {label}"],
    )
    gold = _publish(formal, report)
    assert (gold.kind, gold.unit) == ("numeric", canonical)
    assert score_answer(f"14 {canonical}", gold).passed
    assert not score_answer("14%", gold).passed
    table[3][1] = "14%"
    question["answer"] = ["14"]
    assert "/table/table/3/1" in _publish(formal, report, rejected=True).evidence_paths


@pytest.mark.parametrize(
    "question",
    [
        "How many fiscal years are shown in this table?",
        "How many years appear in the table?",
        "How many years show operating expenses?",
        "What is the number of years represented?",
    ],
)
def test_only_the_counted_subject_becomes_a_release_alias(formal, question):
    report = _years(2, question=question, table_cells=[[0, 1], [0, 2], [2, 1], [2, 2]])
    gold = _publish(formal, report)
    expected = {"2 years"}
    if "fiscal" in question:
        expected.add("2 fiscal years")
    assert set(gold.accepted_values) == expected
    for reply in ("2", *expected):
        assert score_answer(reply, gold).passed
    for reply in (
        "2 appear",
        "2 years appear",
        "2 expenses",
        "2 months",
        "2%",
        "2 USD",
        "3 years",
    ):
        assert not score_answer(reply, gold).passed


def test_one_counted_year_accepts_the_singular(formal):
    gold = _publish(formal, _years(1, question="How many fiscal years include FY2024?"))
    assert {"1 year", "1 fiscal year"} == set(gold.accepted_values)
    assert score_answer("1 year", gold).passed
    assert not score_answer("1 include", gold).passed


@pytest.mark.parametrize(
    "question",
    [
        "How many appear in the table?",
        "How many widgets show operating expenses?",
        "How many years or months appear?",
        "How many year-end totals are shown?",
    ],
)
def test_uncertain_counted_subject_keeps_only_the_bare_integer(formal, question):
    gold = _publish(formal, _years(2, question=question))
    assert not gold.accepted_values
    assert score_answer("2", gold).passed
    assert not score_answer("2 expenses", gold).passed
