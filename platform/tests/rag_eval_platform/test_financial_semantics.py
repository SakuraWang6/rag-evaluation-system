"""Check source dimensions separately from answer equivalence."""

import hashlib
from decimal import Decimal
from pathlib import Path

import pytest

from rag_eval.contracts import currency
from rag_eval.contracts.benchmark import BenchmarkAnswerV2
from rag_eval.datasets._derivation import currency_markers
from rag_eval.evaluation import answers
from rag_eval.evaluation.answers import score_answer
from rag_eval.runs.models import ArtifactAnswerJudgment
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.fixture
def catalog(tmp_path):
    return PlatformService(PlatformPaths(tmp_path)).formal_datasets


def _gold(catalog, report):
    # _import reprojects and verifies the frozen bytes before we open the Release.
    result = _import(catalog, "tatqa", [report])
    assert not result.exclusions
    (document,) = result.documents
    release = catalog.resolve_native_benchmark(document.release_id)
    return {case.case_id: case.gold.answer for case in release.cases}


def _total():
    return BenchmarkAnswerV2(
        kind="numeric", canonical="17", unit="million USD", tolerance=Decimal("0.01")
    )


@pytest.mark.parametrize(
    "reply",
    [
        "Above 17 million USD",
        "Below 17 million USD",
        "!= 17 million USD",
        "≠ 17 million USD",
        "≥ 17 million USD",
        "≤ 17 million USD",
        ">= 17 million USD",
        "The amount fell short of 17 million USD.",
        "At most 17 million USD",
        "The upper bound is 17 million USD",
        "The lower bound is 17 million USD",
        "Up to 17 million USD",
        "The amount exceeds 17 million USD.",
        "17 million USD a share",
        "17 million USD per share",
        "17 million USD/share",
        "17 million USD per diluted share",
        "Each share is 17 million USD",
        "The amount per common share is 17 million USD",
        "17 million USD a year",
        "The price of one share is 17 million USD",
        "The upper endpoint is 17 million USD",
        "The company denied that the amount was 17 million USD",
        "If the amount is 17 million USD",
        "Supposing the cost was 17 million USD",
        "The asserted minimum value is 17 million USD",
        "The limit does not apply unless the amount is 17 million USD",
        "最多为 17 million USD",
        "不可能是 17 million USD",
        "每股收益为 17 million USD",
        "假设金额是 17 million USD",
    ],
)
def test_a_bound_or_rate_cannot_be_scored_as_an_exact_total(reply):
    result = score_answer(reply, _total())
    assert not result.passed
    assert result.reason.strip()


@pytest.mark.parametrize(
    "reply",
    [
        "17 million USD",
        "0.017 billion USD",
        "$16,990,000",
        "The total amount is exactly 17 million USD.",
        "Revenue increased by 17 million USD",
        "总金额为 17 million USD",
    ],
)
def test_exact_total_still_accepts_equivalent_values(reply):
    assert score_answer(reply, _total()).passed


@pytest.mark.parametrize("denominator", [" per share", " a share", "/share"])
def test_per_share_requires_a_matching_denominator(denominator):
    gold = _total().model_copy(update={"unit": "million USD per share"})
    assert score_answer("17 million USD" + denominator, gold).passed
    assert not score_answer("17 million USD", gold).passed
    assert not score_answer("17 million USD per year", gold).passed


def test_a_prefix_can_also_supply_the_per_share_unit():
    gold = _total().model_copy(update={"unit": "million USD per share"})
    assert score_answer("The amount per common share is 17 million USD", gold).passed
    assert score_answer("The price of one share is 17 million USD", gold).passed


@pytest.mark.parametrize(
    "version,digest",
    [
        # Source digests of answers.py at 49bdeba and 39035e1.
        ("1.5", "7c40b17a022e3fcef8754bd86636523386526a201f613da1d452e6fb17970e2a"),
        ("1.6", "52b17838e438773095d5c4b32f0f268b989df40ee0b4e62ca47dae949def5f62"),
    ],
)
def test_previous_judgment_remains_bound_to_the_old_scorer(version, digest):
    previous = {
        "status": "observed",
        "value": "correct",
        "reason": "unambiguous numeric value and unit matched",
        "scorer_version": version,
        "scorer_digest": "sha256:" + digest,
    }
    record = ArtifactAnswerJudgment.model_validate(previous)
    assert record.model_dump(mode="json") == previous
    assert answers.ANSWER_SCORER_VERSION != record.scorer_version
    assert answers.ANSWER_SCORER_DIGEST != record.scorer_digest


def test_named_dollar_units_keep_their_currency_from_evidence_to_score():
    names = {
        "US dollars": "usd",
        "Canadian dollars": "cad",
        "Australian dollars": "aud",
        "Hong Kong dollars": "hkd",
        "New Zealand dollars": "nzd",
        "Singapore dollars": "sgd",
        "New Taiwan dollars": "twd",
    }
    for name, code in names.items():
        assert currency_markers(f"amounts in {name}") == (code,)
        gold = _total().model_copy(update={"unit": f"million {name}"})
        assert score_answer(f"17 million {code}", gold).passed
        for candidate in names:
            reply = f"17 million {candidate}"
            assert score_answer(reply, gold).passed == (candidate == name), (
                name,
                reply,
            )


def test_scorer_digest_includes_currency_question_and_abstention_rules():
    source = Path(answers.__file__)
    digest = hashlib.sha256()
    for path in (
        source,
        source.with_name("_answer_semantics.py"),
        source.with_name("_formula.py"),
        Path(currency.__file__),
    ):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(path.read_bytes() + b"\0")
    assert answers.ANSWER_SCORER_DIGEST == "sha256:" + digest.hexdigest()


@pytest.mark.parametrize(
    "q_index, row, column, value",
    [
        (1, 2, 2, "97%"),
        (1, 2, 2, "97 percent"),
        (1, 2, 1, "80 %"),
        (2, 3, 1, "$14"),
        (2, 3, 1, "USD 14"),
    ],
)
def test_conflicting_dimension_has_a_source_location_and_no_gold(
    catalog, q_index, row, column, value
):
    report = _fixture("tatqa")[0]
    bad = report["questions"][q_index]
    report["table"]["table"][row][column] = value
    if bad["answer_type"] == "span":
        bad.update(unit="%", scale="percent")
    # Keep a valid sibling to check what actually reached the published Release.
    control = report["questions"][3]
    report["questions"] = [bad, control]
    result = _import(catalog, "tatqa", [report])
    (document,) = result.documents
    release = catalog.resolve_native_benchmark(document.release_id)
    assert [case.case_id for case in release.cases] == [control["uid"]]
    (loss,) = result.exclusions
    assert loss.source_id == report["table"]["uid"]
    assert loss.question_id == bad["uid"]
    assert "dimension" in loss.reason
    assert f"/table/table/{row}/{column}" in loss.evidence_paths


def test_compatible_currency_operands_support_totals_and_growth_rates(catalog):
    report = _fixture("tatqa")[0]
    report["questions"] = report["questions"][:2]
    table = report["table"]["table"]
    table[1][1:] = ["$120", "$150"]
    table[2][1:] = ["$80", "$97"]
    gold = _gold(catalog, report)
    assert score_answer("17 million USD", gold["expense-increase"]).passed
    assert score_answer("25%", gold["growth-rate"]).passed
    assert not score_answer("17%", gold["expense-increase"]).passed
    assert not score_answer("25 USD", gold["growth-rate"]).passed


def test_quoted_percentage_uses_its_own_cell(catalog):
    report = _fixture("tatqa")[0]
    table = report["table"]["table"]
    table[0][0] = "Evergrove ratios"
    table[3] = ["Cash ratio", "14%", "18%"]
    table[2][1] = "$14"
    question = report["questions"][2]
    question.update(
        question="What was the cash ratio for FY2023?",
        unit="%",
        scale="percent",
        answer=["14%"],
    )
    report["questions"] = [question]
    answer = _gold(catalog, report)[question["uid"]]
    assert score_answer("14 percent", answer).passed
    assert not score_answer("$14", answer).passed


def _years(value, **changes):
    report = _fixture("tatqa")[0]
    report["questions"] = [
        {
            "uid": "years",
            "question": "How many fiscal years are shown in this table?",
            "answer_type": "count",
            "answer": value,
            "scale": "",
            "answer_from": "table",
            "table_cells": [[0, 1], [0, 2]],
            "rel_paragraphs": [],
            **changes,
        }
    ]
    return report


def test_count_uses_the_question_as_context_for_natural_and_bare_answers(catalog):
    gold = _gold(catalog, _years(2))["years"]
    for reply in ("2", "2 years", "2 fiscal years"):
        assert score_answer(reply, gold).passed, reply
    for reply in (
        "3 years",
        "-2",
        "2%",
        "2 USD",
        "2 million",
        "2 months",
        "2 employees",
        "2 years per share",
    ):
        assert not score_answer(reply, gold).passed, reply


def test_count_accepts_zero(catalog):
    report = _years(0, question="How many fiscal years shown are before FY2020?")
    gold = _gold(catalog, report)["years"]
    assert score_answer("0", gold).passed
    assert not score_answer("1", gold).passed


@pytest.mark.parametrize(
    "changes",
    [
        {"answer": -3},
        {"answer": 3.5},
        {"answer": "2%"},
        {"currency": "USD"},
        {"unit": "%", "scale": "percent"},
        {"unit": "USD"},
        {"scale": "million"},
    ],
)
def test_invalid_counts_do_not_enter_a_release(catalog, changes):
    report = _years(2, **changes)
    result = _import(catalog, "tatqa", [report])
    assert not result.documents
    (loss,) = result.exclusions
    assert loss.source_id == report["table"]["uid"]
    assert loss.question_id == "years" and loss.reason
