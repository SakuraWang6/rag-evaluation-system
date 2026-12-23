"""R09. Bind numeric values to their local units and check polarity."""

from decimal import Decimal

import pytest

from rag_eval.contracts.benchmark import BenchmarkAnswerV2
from rag_eval.evaluation import answers
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.runs.models import ArtifactAnswerJudgment


@pytest.mark.parametrize(
    "unit,answer,verdict",
    [
        ("USD", "17 USD", "pass"),
        ("USD", "17 billion USD", "fail"),
        ("USD", "17 USD billion", "fail"),
        ("USD", "($17)", "needs_review"),
        ("USD", "17 USD vs EUR", "needs_review"),
        ("million USD", "17 million USD", "pass"),
        ("million USD", "17 million USDT", "fail"),
        ("million USD", "Not 17 million USD", "needs_review"),
        ("million USD", "17 million USD is incorrect", "needs_review"),
        ("million USD", "17 million EUR", "fail"),
        ("million USD", "17 million. Currency on another line: USD", "fail"),
        ("million USD", "17. Last year's figures were in million USD", "fail"),
        ("million USD", "USD 17 million", "pass"),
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
        ("%", "17", "fail"),
        ("%", "0.17%", "fail"),
        ("万元", "收入为17万元。", "pass"),
        ("万元", "17亿元", "fail"),
        ("kg", "17kg", "pass"),
        ("kg", "17kgsuffix", "fail"),
        (None, "17", "pass"),
    ],
)
def test_numeric_value_unit_and_polarity(unit, answer, verdict):
    gold = BenchmarkAnswerV2(kind="numeric", canonical="17", unit=unit)
    assert answers.score_answer(answer, gold).verdict.value == verdict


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
    assert answers.ANSWER_SCORER_VERSION == "1.4"
    digest = scorer_source_digest()
    monkeypatch.setattr(answers, "ANSWER_SCORER_DIGEST", "sha256:" + "0" * 64)
    assert scorer_source_digest() != digest
    previous = {"status": "observed", "value": "correct", "reason": "old result"}
    legacy = ArtifactAnswerJudgment.model_validate(previous)
    assert legacy.model_dump(mode="json", exclude_none=True) == previous
