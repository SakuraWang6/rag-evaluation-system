"""R09. Bind numeric values to their local units and check polarity."""

from decimal import Decimal

import pytest

from rag_eval.contracts.benchmark import BenchmarkAnswerV2
from rag_eval.datasets import _public_gold
from rag_eval.datasets.public_import import load_pinned_import, verify_public_import
from rag_eval.evaluation import answers
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.runs.models import ArtifactAnswerJudgment
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.mark.parametrize(
    "unit,answer,verdict",
    [
        ("USD", "17 USD", "pass"),
        ("USD", "17 billion USD", "fail"),
        ("USD", "17 USD billion", "fail"),
        ("USD", "17 USD (billion)", "fail"),
        ("USD", "17 USD/EUR", "fail"),
        ("USD", "17 USD per share", "fail"),
        ("USD", "17 USD is untrue", "needs_review"),
        ("USD", "- 17 USD", "fail"),
        ("USD", "− $ 17", "fail"),
        ("USD", "USD - 17", "fail"),
        ("USD", "–17 USD", "needs_review"),
        ("USD", "It doesn't equal 17 USD", "needs_review"),
        ("USD", "The price can’t be 17 USD", "needs_review"),
        ("USD", "The price cannot be 17 USD", "needs_review"),
        ("USD", "The company audited 17 USD", "pass"),
        ("USD", "-$-17", "fail"),
        ("USD", "USD --17", "fail"),
        ("USD", "USDC 17 USD", "fail"),
        ("USD", "$17 USDC", "fail"),
        ("USD", "$17 USDX", "fail"),
        ("USD", "17 USD (EUR)", "fail"),
        ("USD", "+ $17", "pass"),
        ("USD", "$17 USD", "pass"),
        ("USD", "US$17", "pass"),
        ("USD", "17 US dollars", "pass"),
        ("USD", "USD $17", "pass"),
        ("USD", "AUD $17", "fail"),
        ("USD", "€$17", "fail"),
        ("USD", "€ USD 17", "fail"),
        ("USD", "A$17 USD", "fail"),
        ("USD", "17 USD (in billions)", "fail"),
        ("USD", "17 USD, in billions", "fail"),
        ("USD", "17 USD (千元)", "fail"),
        ("USD", "Q017 USD", "fail"),
        ("AUD", "A$17", "pass"),
        ("USD", "($17)", "needs_review"),
        ("USD", "17 USD vs EUR", "needs_review"),
        ("million USD", "17 million USD", "pass"),
        ("million USD", "17 million USDT", "fail"),
        ("million USD", "$17 million USDC", "fail"),
        ("million USD", "$17 million USDT", "fail"),
        ("million USD", "$17 million USD_extra", "fail"),
        ("million USD", "- $17 million", "fail"),
        ("million USD", "Not 17 million USD", "needs_review"),
        ("million USD", "17 million USD is incorrect", "needs_review"),
        ("million USD", "17 million EUR", "fail"),
        ("million USD", "17 million. Currency on another line: USD", "fail"),
        ("million USD", "17. Last year's figures were in million USD", "fail"),
        ("million USD", "USD 17 million", "pass"),
        ("million USD", "17 million US dollars", "pass"),
        ("million USD", "US$0.017bn", "pass"),
        ("million USD", "$17 million.", "pass"),
        ("million USD", "17,000,000 USD", "pass"),
        ("million USD", "0.017 billion USD", "pass"),
        ("million USD", "17 million USD or 18 million USD", "needs_review"),
        ("USD", "17 USD and 17 EUR", "needs_review"),
        ("USD", "17", "fail"),
        ("USD", "17 USD is wrong", "needs_review"),
        ("USD", "不是 17 USD", "needs_review"),
        ("USD", "The amount was 17 USD.", "pass"),
        ("%", "17%", "pass"),
        ("%", "17 percent", "pass"),
        ("%", "17% USD", "fail"),
        ("%", "17 percentage points", "fail"),
        ("%", "17% million", "fail"),
        ("%", "百分之17", "pass"),
        ("%", "百分之17万元", "fail"),
        ("%", "17", "fail"),
        ("%", "0.17%", "fail"),
        ("万元", "收入为17万元。", "pass"),
        ("万元", "17亿元", "fail"),
        ("kg", "17kg", "pass"),
        ("kg", "17kgsuffix", "fail"),
        ("kg", "17 kg per day", "fail"),
        ("kg", "17 kg/day", "fail"),
        ("kg", "17 kg USD", "fail"),
        (None, "17", "pass"),
    ],
)
def test_numeric_value_unit_and_polarity(unit, answer, verdict):
    gold = BenchmarkAnswerV2(kind="numeric", canonical="17", unit=unit)
    assert answers.score_answer(answer, gold).verdict.value == verdict


@pytest.mark.parametrize(
    "amount",
    [
        "-17 USD",
        "− 17 USD",
        "- $17",
        "-USD 17",
        "$-17",
        "USD - 17",
        "-0.017 thousand USD",
    ],
)
def test_negative_sign_is_local_to_the_number_and_its_currency(amount):
    negative = BenchmarkAnswerV2(kind="numeric", canonical="-17", unit="USD")
    assert answers.score_answer(amount, negative).passed


def test_tolerance_is_in_declared_units_and_aliases_are_allowed():
    gold = BenchmarkAnswerV2(
        kind="numeric",
        canonical="17",
        accepted_values=("21",),
        tolerance=Decimal("0.1"),
        unit="million USD",
    )
    assert answers.score_answer("16.90 million USD", gold).passed
    assert answers.score_answer("21 million USD", gold).passed
    assert answers.score_answer("$17,100,000", gold).passed
    assert not answers.score_answer("$17,100,001", gold).passed
    assert not answers.score_answer("17.1", gold).passed


def test_answer_scorer_is_frozen_and_legacy_judgments_are_readable(monkeypatch):
    assert answers.ANSWER_SCORER_VERSION == "1.8"
    digest = scorer_source_digest()
    monkeypatch.setattr(answers, "ANSWER_SCORER_DIGEST", "sha256:" + "0" * 64)
    assert scorer_source_digest() != digest
    previous = {"status": "observed", "value": "correct", "reason": "old result"}
    legacy = ArtifactAnswerJudgment.model_validate(previous)
    assert legacy.model_dump(mode="json", exclude_none=True) == previous


@pytest.mark.parametrize(
    "prefix",
    ["The estimated cap is", "The approximate amount is", "USD/share is", "Per unit:"],
)
def test_prefix_can_change_the_claim_even_before_an_equality(prefix):
    gold = BenchmarkAnswerV2(kind="numeric", canonical="17", unit="million USD")
    assert not answers.score_answer(f"{prefix} 17 million USD", gold).passed


def test_count_noun_can_precede_the_number():
    gold = BenchmarkAnswerV2(
        kind="numeric",
        canonical="2",
        unit="count",
        accepted_values=("2 years", "2 fiscal years"),
    )
    for response in (
        "The number of years is 2",
        "There are 2 years.",
        "There are exactly 2 years",
        "Years: 2",
    ):
        assert answers.score_answer(response, gold).passed
    for response in ("Months: 2", "The number of employees is 2", "USD: 2"):
        assert not answers.score_answer(response, gold).passed


@pytest.mark.parametrize("unit", ["COUNT", "  "])
def test_count_without_inferred_nouns_reopens_its_original_label(tmp_path, unit):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["questions"] = [
        {
            "uid": "years",
            "question": "Give the total.",
            "answer_type": "count",
            "answer": 2,
            "unit": unit,
            "scale": "",
            "answer_from": "table",
            "table_cells": [[0, 1], [0, 2]],
        }
    ]
    (document,) = _import(catalog, "tatqa", [report]).documents
    (case,) = catalog.resolve_native_benchmark(document.release_id).cases
    assert answers.score_answer("2", case.gold.answer).passed
    assert not answers.score_answer("2 months", case.gold.answer).passed


@pytest.mark.parametrize("legacy_count", [True, False])
def test_corrected_gold_has_a_new_identity_and_never_overwrites_a_release(
    tmp_path, monkeypatch, legacy_count
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    control = _fixture("tatqa")[0]
    control["table"]["uid"] = "unaffected"
    with monkeypatch.context() as previous:
        # Reproduce only the two old projection rules. The publisher,
        # immutable ledger and verification paths stay real in both passes.
        if legacy_count:
            report["questions"].append(
                {
                    "uid": "years",
                    "question": "How many fiscal years are shown?",
                    "answer_type": "count",
                    "answer": 2,
                    "scale": "",
                    "answer_from": "table",
                    "table_cells": [[0, 1], [0, 2]],
                }
            )
            previous.setattr(_public_gold, "_count_aliases", lambda *args: ())
        else:
            report["table"]["table"][2][2] = "97%"
            previous.setattr(_public_gold, "verify_derivation", lambda *a, **kw: None)
        original = _import(catalog, "tatqa", [report, control])
    reason = "Gold changed" if legacy_count else "expense-increase"
    with pytest.raises(ValueError, match=rf"{reason}.*review and reimport"):
        verify_public_import(catalog, original.digest)
    repaired = _import(catalog, "tatqa", [report, control])
    old, untouched = original.documents
    new, same = repaired.documents
    assert same == untouched
    assert old.release_id != new.release_id
    assert old.conversion_digest == new.conversion_digest and old.mapping == new.mapping
    assert load_pinned_import(catalog, original.digest) == original
    assert (
        catalog.resolve_native_benchmark(old.release_id).release_digest
        == old.release_digest
    )
    revised = catalog.resolve_native_benchmark(new.release_id)
    if legacy_count:
        case = next(c for c in revised.cases if c.case_id == "years")
        assert answers.score_answer("2 years", case.gold.answer).passed
    else:
        assert "expense-increase" not in revised.case_ids
        assert repaired.exclusion_counts == {"dimension_conflict_percent_as_amount": 1}


def test_whole_table_diagnostics_name_the_conflicting_cell(tmp_path):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    expense = report["questions"][1]
    expense.pop("table_cells")
    report["questions"] = [expense]
    report["table"]["table"][2][2] = "97 per cent"
    result = _import(catalog, "tatqa", [report])
    assert not result.documents
    (loss,) = result.exclusions
    assert loss.evidence_paths == ("/table/table/2/2",)


@pytest.mark.parametrize(
    "expression", ["150 / 120 * 100 - 100", "100 * (150 - 120) / 120"]
)
def test_growth_rate_equivalent_expressions(tmp_path, expression):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["questions"] = report["questions"][:1]
    report["questions"][0]["derivation"] = expression
    assert not _import(catalog, "tatqa", [report]).exclusions


@pytest.mark.parametrize("amount", ["14", "14 US dollars", "14 million"])
def test_explicit_money_question_cannot_turn_a_cash_span_into_a_percentage(
    tmp_path, amount
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["questions"] = [report["questions"][2]]
    report["questions"][0].update(unit="%", scale="percent")
    report["table"]["table"][3][1] = amount
    (loss,) = _import(catalog, "tatqa", [report]).exclusions
    assert loss.reason == "dimension_conflict_amount_as_percent"
    assert loss.evidence_paths == ("/table/table/3/1",)


@pytest.mark.parametrize(
    "values, expected",
    [
        (["$100", "$125"], True),
        (["€100", "$125"], False),
        (["$100 EUR", "$125"], False),
        (["100%", "125"], False),
    ],
)
def test_growth_rate_base_100_is_a_witness_not_the_conversion_factor(
    tmp_path, values, expected
):
    catalog = PlatformService(PlatformPaths(tmp_path)).formal_datasets
    report = _fixture("tatqa")[0]
    report["table"]["table"][1][1:] = values
    report["questions"] = report["questions"][:1]
    report["questions"][0]["derivation"] = "(125 - 100) / 100 * 100"
    result = _import(catalog, "tatqa", [report])
    assert bool(result.documents) is expected
    if not expected:
        assert result.exclusion_counts == {
            "dimension_conflict_incompatible_operands": 1
        }
