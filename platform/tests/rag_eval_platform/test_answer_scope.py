"""R09/R10. Score only explicit, observable answers to the frozen question."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from rag_eval.adapters.native_observation import unavailable_native_result
from rag_eval.contracts.benchmark import BenchmarkAnswerV2, BenchmarkCaseV2
from rag_eval.contracts.native import IngestionReceiptV2, PreparedSystemV2
from rag_eval.contracts.observation import (
    ContentObservation,
    ObservationCompleteness,
    ObservationStatus,
    SourceIdentity,
)
from rag_eval.evaluation import answers
from rag_eval.evaluation.unified import FailureKind
from rag_eval.managed.reports import RunPin, _arm_stats, _decision
from rag_eval.runs import EvaluationEngine, TraceValidator
from rag_eval.runs.models import ArtifactCaseErrorV2, RunArtifactCaseV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_financial_semantics import _years
from tests.rag_eval_platform.test_public_import import _fixture, _import
from tests.rag_eval_platform.test_run_artifact_v2 import (
    _native_query,
    _observed_fixture,
    _trace_for_case,
)
from tests.rag_eval_platform.test_unified_evaluation_v2 import _profile


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    def release(dataset, records):
        home = tmp_path_factory.mktemp(dataset)
        catalog = PlatformService(PlatformPaths(home)).formal_datasets
        imported = _import(catalog, dataset, records)
        assert not imported.exclusions
        (doc,) = imported.documents
        return catalog.resolve_native_benchmark(doc.release_id).cases

    frozen = {
        case.case_id: case
        for dataset in ("tatqa", "qasper")
        for case in release(dataset, _fixture(dataset))
    }
    # Keep the very same question ID while reversing the underlying movement.
    report = _fixture("tatqa")[0]
    report["table"]["table"][2][1:] = ["97", "80"]
    expense = report["questions"][1]
    expense["question"] = (
        "What was the decrease in operating expenses in millions of USD?"
    )
    report["questions"] = [expense]
    (frozen["decline"],) = release("tatqa", [report])
    (frozen["years"],) = release("tatqa", [_years(2)])
    assert frozen["decline"].case_id == frozen["expense-increase"].case_id
    return frozen


def _artifact(case, reply, *, completeness=None, status="completed"):
    """A real answer-only wire response with the released document identity."""
    _, _, _, template = _observed_fixture()
    source = case.gold.source_identity
    prepared = PreparedSystemV2.build(
        effective_config={},
        source_identity=SourceIdentity(
            document_id=source.document_id,
            source_sha256=source.source_sha256,
            media_type=source.media_type,
            source_coordinate_schema=source.coordinate_system_version,
            canonical_catalog_sha256=source.canonical_catalog_sha256,
        ),
        runtime_profile=template.trace.runtime_profile,
        observation_profile=template.trace.observation_profile,
        ingestion_receipt=IngestionReceiptV2.build(
            document_id=source.document_id,
            source_sha256=source.source_sha256,
            index_fingerprint="answer-scope",
        ),
    )
    response = unavailable_native_result(
        prepared=prepared,
        query=_native_query(case.case_id).model_copy(
            update={"question": case.question}
        ),
        status=ObservationStatus.UNOBSERVED,
        reason="fixture observes only answer generation",
        answer=ContentObservation.observed(reply) if reply is not None else None,
    )
    if completeness:
        observed = response.trace.answer.model_copy(
            update={"completeness": completeness}
        )
        trace = response.trace.model_copy(update={"answer": observed})
        response = response.model_copy(
            update={"trace": _trace_for_case(trace, case.case_id)}
        )
    validated = TraceValidator().validate(response, expected_case_id=case.case_id)
    started = datetime(2026, 9, 8, tzinfo=UTC)
    artifact = EvaluationEngine(_profile()).evaluate(
        case,
        validated,
        started_at=started,
        completed_at=started,
        repetition=1,
        seed=5,
        status=status,
        error=(
            ArtifactCaseErrorV2(code=status, message="interrupted request")
            if status != "completed"
            else None
        ),
    )
    return RunArtifactCaseV2.model_validate_json(artifact.model_dump_json())


@pytest.mark.parametrize(
    "key, reply, verdict",
    [
        ("expense-increase", "17 million USD", "pass"),
        ("expense-increase", "Operating expenses rose by 17 million USD.", "pass"),
        (
            "expense-increase",
            "The increase in operating expenses was US$0.017bn.",
            "pass",
        ),
        ("expense-increase", "Operating expenses fell by 17 million USD.", "fail"),
        ("expense-increase", "Revenue was 17 million USD.", "fail"),
        ("expense-increase", "Revenue increased by 17 million USD.", "fail"),
        ("expense-increase", "Operating expenses were 17 million USD.", "needs_review"),
        (
            "expense-increase",
            "Operating expenses increased to $17 million.",
            "needs_review",
        ),
        (
            "expense-increase",
            "Operating expenses may have risen by $17 million.",
            "needs_review",
        ),
        ("expense-increase", "营业支出增加了 17 million USD。", "pass"),
        ("expense-increase", "营业支出减少了 17 million USD。", "fail"),
        ("expense-increase", "营收增加了 17 million USD。", "fail"),
        ("expense-increase", "营业支出增加了1700万美元。", "pass"),
        ("expense-increase", "营业费用降低了0.17亿美元。", "fail"),
        ("expense-increase", "营业支出增加了1700万欧元。", "fail"),
        ("expense-increase", "The balance rose by 17 million USD.", "fail"),
        ("expense-increase", "Cash reserves rose by 17 million USD.", "fail"),
        ("expense-increase", "The rate was 17 million USD.", "needs_review"),
        ("expense-increase", "The company audited 17 million USD.", "needs_review"),
        ("expense-increase", "The percentage increase was 17 million USD.", "fail"),
        ("expense-increase", "The paper does not specify the amount.", "fail"),
        ("decline", "Operating expenses decreased by $17 million.", "pass"),
        ("decline", "The decrease in operating expenses was 17,000,000 USD.", "pass"),
        ("decline", "Operating expenses rose by $17 million.", "fail"),
        ("decline", "营业费用下降了 17 million USD。", "pass"),
        ("growth-rate", "The revenue increased by 25%.", "pass"),
        ("growth-rate", "Revenue per share increased by 25%.", "fail"),
        ("growth-rate", "Revenue per common share rose by 25%.", "fail"),
        ("growth-rate", "The dollar increase was 25%.", "fail"),
        ("growth-rate", "Revenue growth rate increased by 25%.", "needs_review"),
        ("growth-rate", "The increase in revenue rose by 25%.", "needs_review"),
        ("growth-rate", "The revenue growth rate was 25%.", "pass"),
        ("years", "The number of years was 2.", "pass"),
        ("years", "There are exactly 2 fiscal years.", "pass"),
        ("years", "The number of years fell by 2.", "fail"),
        ("years", "The number of years increased by 2.", "fail"),
        ("years", "It grew by 2 years.", "fail"),
        ("growth-rate", "The revenue decreased by 25%.", "fail"),
        ("growth-rate", "Revenue growth was 25 percent.", "pass"),
        ("growth-rate", "营收增长百分之25。", "pass"),
        ("growth-rate", "营收下降25%。", "fail"),
        ("growth-rate", "Costs increased by 25%.", "fail"),
        ("growth-rate", "The increase was 25 percentage points.", "fail"),
        ("growth-rate", "The change was 25%.", "needs_review"),
        ("growth-rate", "无法确定。", "fail"),
        ("manufacturer", "The paper does not identify the manufacturer.", "pass"),
        ("manufacturer", "No manufacturer is named in the paper.", "pass"),
        ("manufacturer", "The manufacturer is not mentioned.", "pass"),
        ("manufacturer", "The paper omits the manufacturer's name.", "pass"),
        ("manufacturer", "This information is not provided in the paper.", "pass"),
        ("manufacturer", "No information is provided about the manufacturer.", "pass"),
        ("manufacturer", "The paper omits the purchase date.", "needs_review"),
        (
            "manufacturer",
            "The manufacturer of the river gauges was not disclosed.",
            "pass",
        ),
        ("manufacturer", "The paper does not say who made the river gauges.", "pass"),
        ("manufacturer", "The report provides no information about the maker.", "pass"),
        (
            "manufacturer",
            "The manufacturer of the boats is not mentioned.",
            "needs_review",
        ),
        (
            "manufacturer",
            "The paper does not identify who made the boats.",
            "needs_review",
        ),
        (
            "manufacturer",
            "The article doesn't specify which company manufactured the river gauges.",
            "pass",
        ),
        (
            "manufacturer",
            "I cannot answer this question based on the provided context.",
            "pass",
        ),
        ("manufacturer", "Acme Corporation manufactured the river gauges.", "fail"),
        (
            "manufacturer",
            "Acme Corporation manufactured the river gauges. The purchase date is not mentioned.",
            "needs_review",
        ),
        (
            "manufacturer",
            "The manufacturer is not mentioned, but it was probably Acme.",
            "needs_review",
        ),
        ("manufacturer", "The purchase date is not mentioned.", "needs_review"),
        (
            "manufacturer",
            "The paper does not identify the manufacturer’s purchase date.",
            "needs_review",
        ),
        ("manufacturer", "文中未提及制造商。", "pass"),
        ("manufacturer", "论文没有给出生产厂家的名称。", "pass"),
        ("manufacturer", "无法从文中确定。", "pass"),
        ("manufacturer", "资料不足，无法回答。", "pass"),
        ("manufacturer", "制造商是甲公司。", "fail"),
        ("manufacturer", "制造商是甲公司。文档未提及采购日期。", "needs_review"),
        ("manufacturer", "论文未说明采购日期。", "needs_review"),
        ("manufacturer", "文中没有给出制造商，但可能是甲公司。", "needs_review"),
        ("manufacturer", "", "fail"),
        ("manufacturer", "  ", "fail"),
    ],
)
def test_release_to_initial_artifact_judgment(cases, key, reply, verdict):
    case = cases[key]
    gold = case.gold.answer
    assert gold.scoring_question == case.question
    result = answers.score_answer(reply, gold)
    assert result.verdict.value == verdict, result.reason
    saved = _artifact(case, reply)
    assert saved.gold_answer == gold
    judgment = saved.answer_judgment
    if not reply.strip():
        assert judgment.status == "unavailable" and judgment.value is None
        assert judgment.scorer_digest is None and "empty" in judgment.reason
        return
    assert judgment.scorer_version == answers.ANSWER_SCORER_VERSION
    assert judgment.scorer_digest == answers.ANSWER_SCORER_DIGEST
    assert judgment.reason == result.reason
    assert judgment.status == (
        "needs_review" if verdict == "needs_review" else "observed"
    )
    assert judgment.value == {"pass": "correct", "fail": "incorrect"}.get(verdict)


@pytest.mark.parametrize(
    "reply, options",
    [
        (None, {}),
        ("I cannot answer.", {"status": "timeout"}),
        ("I cannot answer.", {"status": "system_error"}),
        ("I cannot answer.", {"status": "cancelled"}),
        ("I cannot answer.", {"completeness": ObservationCompleteness.TRUNCATED}),
        ("I cannot answer.", {"completeness": ObservationCompleteness.PARTIAL}),
        ("I cannot answer.", {"completeness": ObservationCompleteness.UNKNOWN}),
    ],
)
def test_missing_or_incomplete_response_is_never_an_abstention(cases, reply, options):
    judgment = _artifact(cases["manufacturer"], reply, **options).answer_judgment
    assert judgment.status == "unavailable"
    assert judgment.value is None and judgment.scorer_digest is None
    assert judgment.reason


def test_percentage_requires_the_same_denominator_if_a_metric_is_named():
    gold = BenchmarkAnswerV2(
        kind="numeric",
        canonical="25",
        unit="%",
        scoring_question="By what percentage did revenue per share grow?",
    )
    assert answers.score_answer("25%", gold).passed
    assert answers.score_answer("Revenue per share increased by 25%.", gold).passed
    assert (
        answers.score_answer("Revenue increased by 25%.", gold).verdict
        == "needs_review"
    )


def test_refusing_an_answerable_question_does_not_earn_credit(cases):
    for reply in ("I cannot answer.", "文中并未提供这一信息。"):
        case = cases["basin"]
        assert answers.score_answer(reply, case.gold.answer).verdict == "fail"
        assert _artifact(case, reply).answer_judgment.value == "incorrect"


@pytest.mark.parametrize(
    "reply,options,correct",
    [
        ("The paper does not identify the manufacturer.", {}, 1),
        ("没有说明制造商。", {}, 1),
        ("Acme made the gauges. The purchase date is not mentioned.", {}, 0),
        (None, {}, 0),
        ("I cannot answer.", {"status": "timeout"}, 0),
        ("I cannot answer.", {"completeness": ObservationCompleteness.TRUNCATED}, 0),
    ],
)
def test_release_to_report_keeps_refusals_out_of_the_primary_endpoint(
    cases, tmp_path, reply, options, correct
):
    service = PlatformService(PlatformPaths(tmp_path))
    digest = "sha256:" + "a" * 64
    run = RunPin(
        run_id="a" * 32,
        experiment_id="mock",
        member_id=UUID(int=1),
        domain="qasper",
        arm_code="A",
        plan_digest=digest,
        artifact_digest=digest,
    )
    dispatch = SimpleNamespace(authorization=digest, expected={})
    rows = {}
    for case in (
        _artifact(cases["manufacturer"], reply, **options),
        _artifact(cases["basin"], "I cannot answer."),
    ):
        key = (run.member_id, case.case_id, case.repetition)
        rows[key] = _decision(service, run, case, dispatch, None)
    stats = _arm_stats("A", rows)
    assert stats["answerable"] == stats["judged"] == stats["unanswerable"] == 1
    assert stats["pass_rate"] == 0
    assert stats["correct_refusals"] == correct


def test_binding_cannot_diverge_from_the_frozen_question(cases):
    for key in ("growth-rate", "manufacturer"):
        payload = cases[key].model_dump(mode="json")
        payload["question"] = "What about something else?"
        with pytest.raises(ValueError, match="scoring question"):
            BenchmarkCaseV2.model_validate(payload)


@pytest.mark.parametrize(
    "unit, quantity", [("percentage points", "17"), ("basis points", "1700")]
)
def test_point_difference_converts_only_between_matching_dimensions(unit, quantity):
    gold = BenchmarkAnswerV2(kind="numeric", canonical=quantity, unit=unit)
    relative = BenchmarkAnswerV2(kind="numeric", canonical="17", unit="%")
    for reply in (
        "17 percentage points",
        "17 pp",
        "17 个百分点",
        "1700 basis points",
        "1,700 bps",
        "1700基点",
    ):
        assert answers.score_answer(reply, gold).passed
        assert not answers.score_answer(reply, relative).passed
    for reply in (
        "17",
        "1700",
        "17%",
        "1700%",
        "17 percent",
        "百分之17",
        "17 basis points",
        "1700 pp",
        "$17 pp",
        "17 pp per share",
        "17 percentage points USD",
        "17 pp%",
        "17% points",
        "百分之17个百分点",
    ):
        assert not answers.score_answer(reply, gold).passed
    assert answers.score_answer("17%", relative).passed


@pytest.mark.parametrize(
    "question, good, wrong",
    [
        ("水位计由哪家公司制造？", "文中未说明制造商。", "文中未说明作者。"),
        (
            "Who wrote the paper?",
            "The author is not specified.",
            "The maker is not named.",
        ),
        (
            "What was the purchase date?",
            "The purchase date is not mentioned.",
            "The manufacturer is not mentioned.",
        ),
        (
            "When were the sensors manufactured?",
            "I cannot answer.",
            "No manufacturer is named.",
        ),
        (
            "Which company manufactured the gauges?",
            "The manufacturer is not given.",
            "No author is named.",
        ),
    ],
)
def test_targeted_refusal_depends_on_the_requested_fact(question, good, wrong):
    gold = BenchmarkAnswerV2(kind="abstain", scoring_question=question)
    assert answers.score_answer(good, gold).passed
    assert answers.score_answer(wrong, gold).verdict == "needs_review"


@pytest.mark.parametrize(
    "reply, failure",
    [
        ("Operating expenses rose by $17 million.", None),
        ("Operating expenses fell by $17 million.", FailureKind.GENERATION_FAILURE),
        ("Revenue was $17 million.", FailureKind.GENERATION_FAILURE),
        ("Operating expenses were $17 million.", FailureKind.UNOBSERVABLE),
    ],
)
def test_generation_attribution_uses_the_same_question_when_context_is_proven(
    cases, reply, failure
):
    template, _, _, response = _observed_fixture()
    target = cases["expense-increase"]
    payload = template.model_dump(mode="json")
    payload["question"] = target.question
    payload["gold"]["answer"] = target.gold.answer.model_dump(mode="json")
    case = BenchmarkCaseV2.model_validate(payload)
    trace = response.trace.model_copy(
        update={"answer": ContentObservation.observed(reply)}
    )
    response = response.model_copy(
        update={"trace": _trace_for_case(trace, case.case_id)}
    )
    validated = TraceValidator().validate(response, expected_case_id=case.case_id)
    now = datetime(2026, 9, 8, tzinfo=UTC)
    saved = EvaluationEngine(_profile(1)).evaluate(
        case, validated, started_at=now, completed_at=now, repetition=1, seed=5
    )
    diagnostic = saved.evaluation.failure
    assert (diagnostic.kind if diagnostic else None) == failure
    assert (
        saved.answer_judgment.value
        == {
            None: "correct",
            FailureKind.GENERATION_FAILURE: "incorrect",
            FailureKind.UNOBSERVABLE: None,
        }[failure]
    )


def test_reopening_an_artifact_preserves_a_pre_v17_misclassification(cases):
    scored = _artifact(
        cases["expense-increase"], "Operating expenses fell by $17 million."
    )
    assert scored.answer_judgment.value == "incorrect"
    historical_case = scored.benchmark_case.model_dump(mode="json")
    historical_case["gold"]["answer"].pop("scoring_question")
    values = dict(scored)
    values.pop("case_digest")
    values["benchmark_case"] = BenchmarkCaseV2.model_validate(historical_case)
    values["answer_judgment"] = scored.answer_judgment.model_copy(
        update={
            "value": "correct",
            "reason": "unambiguous numeric value and unit matched",
            "scorer_version": "1.6",
            "scorer_digest": "sha256:52b17838e438773095d5c4b32f0f268b989df40ee0b4e62ca47dae949def5f62",
        }
    )
    prior = RunArtifactCaseV2.build(**values).model_dump_json()
    assert "scoring_question" not in prior
    reopened = RunArtifactCaseV2.model_validate_json(prior)
    assert reopened.answer_judgment.value == "correct"
    assert reopened.answer_judgment.scorer_version == "1.6"
    assert reopened.model_dump_json() == prior


@pytest.mark.parametrize(
    "canonical, presentation",
    [
        ("a/(b+c)", r"\frac{a}{b+c}"),
        ("a/(b+c)", r"\( a / \left( b + c \right) \)"),
        ("a=b*c", r"$a = b \times c$"),
        ("a=b*c", r"a = b \cdot c"),
        ("a=b*c", "a = b × c"),
        ("eta=P_{out}/P_{in}", r"\eta = \frac{P_{out}}{P_{in}}"),
        ("η=P_{out}/P_{in}", r"\[\mathrm{eta} = P_{out} / P_{in}\]"),
        ("x^2=y", r"x^{2} = y"),
        ("(a+b)/c", r"\frac{a+b}{c}"),
    ],
)
def test_formula_display_equivalence_is_narrow(canonical, presentation):
    gold = BenchmarkAnswerV2(kind="formula", canonical=canonical)
    assert answers.score_answer(presentation, gold).passed


@pytest.mark.parametrize(
    "canonical, different",
    [
        ("a/(b+c)", "a/b+c"),
        ("a=b*c", "a!=b*c"),
        ("a=b*c", "a=bc"),
        ("a=b*c", "a=b c"),
        ("a=(b+c)*d", "a=b+c*d"),
        ("x^2", "x2"),
        ("x²", "x2"),
        ("x_i+1", "x_{i+1}"),
        ("η=P_out/P_in", r"\eta = \frac{P_{out}}{P_{in}}"),
        ("E=M*c^2", "E=m*c^2"),
        ("x=a/b+c", r"x=\frac{a}{b+c}"),
        ("x/a/b", r"x/\frac{a}{b}"),
        ("a!=b", "a! = b"),
        ("a=b+c", "a≤b+c"),
        ("a=b", "a=b?"),
        ("a+b", "b+a"),
    ],
)
def test_formula_operators_grouping_and_unknown_syntax_are_not_erased(
    canonical, different
):
    gold = BenchmarkAnswerV2(kind="formula", canonical=canonical)
    assert answers.score_answer(different, gold).verdict == "needs_review"
