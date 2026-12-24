"""Synthetic financial Gold from source or manual approval to the saved judgment."""

from decimal import Decimal
from unittest.mock import patch

import pytest

from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    CandidateEvidence,
    DiscoveryMethod,
)
from rag_eval.authoring.service import AuthoringService
from rag_eval.contracts.benchmark import BenchmarkAnswerV2
from rag_eval.datasets.formal import FormalDatasetError, FormalDatasetReleaseService
from rag_eval.evaluation.answers import score_answer
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_authoring
from tests.rag_eval_platform.test_answer_scope import _artifact
from tests.rag_eval_platform.test_financial_projection import _report
from tests.rag_eval_platform.test_financial_semantics import _years
from tests.rag_eval_platform.test_formal_release_lineage import _approve, _case_id
from tests.rag_eval_platform.test_public_import import _import


@pytest.fixture
def catalog(tmp_path):
    return PlatformService(
        PlatformPaths(tmp_path), automatic_semantic_reviews=False
    ).formal_datasets


def _publish(catalog, report, *, rejection=None):
    result = _import(catalog, "tatqa", [report])
    (document,) = result.documents
    release = catalog.resolve_native_benchmark(document.release_id)
    cases = {case.case_id: case for case in release.cases}
    if "revenue-driver" in cases:
        control = cases.pop("revenue-driver")
        assert control.gold.answer.kind == "text"
        _check(control, "new wholesale contracts", True)
    target = report["questions"][0]["uid"]
    if rejection:
        assert not cases
        (loss,) = result.exclusions
        assert loss.question_id == target and loss.reason == rejection
        assert loss.evidence_paths
        return loss
    assert not result.exclusions
    assert set(cases) == {target}
    assert cases[target].gold.answer.kind == "numeric"
    return cases[target]


def _check(case, reply, correct):
    saved = _artifact(case, reply)
    assert saved.gold_answer == case.gold.answer
    result = saved.answer_judgment
    assert result.status == "observed", (reply, result.reason)
    assert result.value == ("correct" if correct else "incorrect"), (
        reply,
        result.reason,
    )


@pytest.mark.parametrize(
    "metric", ["operating expenses", "non-operating expenses", "non operating expenses"]
)
def test_operating_scope_survives_publication_and_scoring(catalog, metric):
    report, table, question = _report()
    table[2][0] = metric.title()
    question["question"] = question["question"].replace("operating expenses", metric)
    case = _publish(catalog, report)
    assert case.gold.answer.unit == "million USD"
    operating = metric == "operating expenses"
    _check(case, "Operating expenses rose by $17 million.", operating)
    for qualifier in (
        "Non-operating",
        "Non operating",
        "Non‑operating",
        "Nonoperating",
    ):
        _check(case, f"{qualifier} expenses rose by $17 million.", not operating)
    _check(case, "非营业费用增加了1700万美元。", not operating)
    _check(case, "Expenses rose by $17 million.", False)
    _check(case, "$17 million", True)
    _check(case, f"{metric} fell by $17 million", False)


@pytest.mark.parametrize(
    "metric, other",
    [
        ("adjusted operating expenses", "operating expenses"),
        ("non-recurring expenses", "recurring expenses"),
        ("non-current assets", "current assets"),
        ("net income", "operating income"),
        ("non-operating income", "operating income"),
    ],
)
def test_scope_qualifiers_are_part_of_the_requested_metric(catalog, metric, other):
    report, table, question = _report()
    table[2][0] = metric.title()
    question["question"] = question["question"].replace("operating expenses", metric)
    case = _publish(catalog, report)
    _check(case, f"The increase in {metric} was $17 million.", True)
    _check(case, f"The increase in {other} was $17 million.", False)
    _check(case, "0.017 billion USD", True)


@pytest.mark.parametrize(
    "source, value, reason",
    [
        ("unit", "CNY", "conflicting_annotations"),
        ("unit", "RMB", "conflicting_annotations"),
        ("unit", "RMB millions", "conflicting_annotations"),
        ("unit", "XYZ millions", "conflicting_annotations"),
        ("unit", "USD (in 1,000)", "conflicting_annotations"),
        ("unit", "USD (in 1,000s)", "conflicting_annotations"),
        ("cell", "97 CNY", "dimension_conflict_currency"),
        ("cell", "97 RMB", "dimension_conflict_currency"),
        ("cell", "97 XYZ", "dimension_conflict_currency"),
        ("cell", "97元", "dimension_conflict_currency"),
        ("cell", "97 (in 1,000)", "conflicting_annotations"),
        ("cell", "97 (in 1,000s)", "conflicting_annotations"),
        ("heading", "Expenses (RMB millions)", "conflicting_annotations"),
        (
            "paragraph",
            "Expenses rose to RMB 97 million.",
            "dimension_conflict_currency",
        ),
        ("paragraph", "Expenses rose to 97 (in 1,000s).", "conflicting_annotations"),
        ("question", "millions of RMB", "conflicting_annotations"),
        ("question", "1,000s of USD", "conflicting_annotations"),
        ("annotation", "RMB", "conflicting_annotations"),
    ],
)
def test_financial_declarations_are_binding_at_each_source(
    catalog, source, value, reason
):
    report, table, question = _report()
    if source == "unit":
        report["table"]["unit"] = value
        path = "/table/unit"
    elif source == "cell":
        table[2][2] = value
        path = "/table/table/2/2"
    elif source == "heading":
        table[2][0] = value
        path = "/table/table/2/0"
    elif source == "paragraph":
        report["paragraphs"][1]["text"] = value
        question.update(answer_from="table-text", rel_paragraphs=[2])
        path = "/paragraphs/1/text"
    elif source == "question":
        question["question"] = question["question"].replace("millions of USD", value)
        path = "/table/table/2/2"
    else:
        question["currency"] = value
        path = "/table/table/2/2"
    loss = _publish(catalog, report, rejection=reason)
    assert path in loss.evidence_paths


@pytest.mark.parametrize(
    "span, reason",
    [
        ("14 RMB", "missing_scale"),
        ("14元", "missing_scale"),
        ("14人民币元", "missing_scale"),
        ("14 XYZ", "ambiguous_gold"),
        ("14 rupees", "ambiguous_gold"),
        ("fourteen yuan", "ambiguous_gold"),
    ],
)
def test_unverified_money_never_becomes_text(catalog, span, reason):
    report, table, question = _report(2)
    table[3][1] = span
    question.update(answer=[span], unit="", scale="")
    loss = _publish(catalog, report, rejection=reason)
    assert "/table/table/3/1" in loss.evidence_paths


@pytest.mark.parametrize(
    "unit, marker, scale, factor, equivalent",
    [
        ("USD", "$", "thousand", "1,000s", "17,000 USD"),
        ("EUR", "€", "million", "1,000,000s", "0.017 billion EUR"),
        ("CNY", "RMB", "million", "1,000,000s", "1700万元"),
    ],
)
def test_consistent_currency_and_scale_variants_round_trip(
    catalog, unit, marker, scale, factor, equivalent
):
    report, table, question = _report()
    report["table"]["unit"] = f"{marker} (in {factor})"
    table[0][0] = f"Evergrove ({unit} {scale}s)"
    table[2][2] = f"97 {marker}"
    question.update(
        question=f"How much did operating expenses rise in {scale}s of {marker}?",
        unit=marker,
        scale=factor,
        currency=unit,
    )
    case = _publish(catalog, report)
    assert case.gold.answer.unit == f"{scale} {unit}"
    _check(case, equivalent, True)
    _check(case, f"17 {scale} {marker}", True)
    _check(case, f"17 {scale} GBP", False)


def test_yuan_scale_is_bound_once_across_heading_cell_and_annotation(catalog):
    report, table, question = _report()
    table[0][0] = "Evergrove (RMB thousands)"
    table[2][2] = "97千元"
    question.update(
        question="How much did operating expenses rise in thousands of yuan?",
        unit="千元",
        scale="ones",
        currency="人民币元",
    )
    case = _publish(catalog, report)
    assert case.gold.answer.unit == "thousand CNY"
    for reply in ("17千元", "17,000 RMB", "1.7万元", "17,000 Chinese yuan"):
        _check(case, reply, True)
    for reply in ("17元", "17,000 USD", "17万元"):
        _check(case, reply, False)


@pytest.mark.parametrize(
    "noun, predicate, labels",
    [
        ("employees", "does Evergrove employ", ("employee",)),
        ("employees", "work at Evergrove", ("employee",)),
        ("employees", "were hired", ("employee",)),
        (
            "employee benefit plans",
            "does Evergrove offer",
            ("employee benefit plan", "plan"),
        ),
        ("employee benefit plans", "were offered", ("employee benefit plan", "plan")),
        (
            "employee benefit plans",
            "include dental care",
            ("employee benefit plan", "plan"),
        ),
        ("employee pension contributions", "were reported", ()),
        ("store opening ceremonies", "were reported", ()),
    ],
)
@pytest.mark.parametrize("value", [1, 2])
def test_count_aliases_require_a_complete_noun_phrase(
    catalog, noun, predicate, labels, value
):
    report = _years(
        value,
        question=f"How many {noun} {predicate}?",
        table_cells=[[i + 1, 0] for i in range(value)],
    )
    report["table"]["table"] = [
        [noun.title(), "Start year", "Type"],
        ["Evergrove dental", "2024", "Dental insurance"],
        ["Evergrove health", "2023", "Medical insurance"],
    ][: value + 1]
    report["paragraphs"] = []
    case = _publish(catalog, report)
    suffix = "" if value == 1 else "s"
    aliases = {f"{value} {label}{suffix}" for label in labels}
    assert set(case.gold.answer.accepted_values) == aliases
    for reply in ("employee", "employee benefit plan", "plan", "store"):
        reply = f"{value} {reply}{suffix}"
        _check(case, reply, reply in aliases)
    _check(case, str(value), True)


def _approved_amount(tmp_path, aliases, *, tolerance=None):
    xml = test_authoring.DOCX_MAIN.replace("延迟", "营收").replace(
        "42 ms", "17 million USD"
    )
    with patch.object(test_authoring, "DOCX_MAIN", xml):
        doc = test_authoring.mini_docx()
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.analyze(
        authoring.upload_docx(filename="sample.docx", payload=doc).authoring_dataset_id
    )
    dataset_id = dataset.authoring_dataset_id
    target = next(
        item
        for item in authoring.workflow.discover_targets(
            dataset, provider=DiscoveryMethod.RULE
        )
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(dataset_id),
        target_id=target.target_id,
        question="表格中的营收指标对应的金额是多少？",
    )
    resolved = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset_id),
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="numeric",
            canonical_answer="17",
            unit="million USD",
            accepted_values=list(aliases),
            tolerance=tolerance,
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    assert resolved.state.value == "review_required"
    _approve(authoring, dataset, candidate)
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store, release_root=tmp_path / "formal-releases"
    )
    return formal, dataset_id, _case_id(formal, candidate)


@pytest.mark.parametrize("aliases", [(), ("0.017 billion USD",), ("17,000,000 USD",)])
@pytest.mark.parametrize("tolerance", [None, Decimal("0.1")])
def test_synonymous_manual_aliases_cannot_expand_the_amount(
    tmp_path, aliases, tolerance
):
    formal, dataset_id, case_id = _approved_amount(
        tmp_path, aliases, tolerance=tolerance
    )
    release = formal.freeze(
        dataset_id,
        release_version="1.0.0",
        case_ids=(case_id,),
        actor="fixture-manager",
    )
    (case,) = formal.resolve_native_benchmark(release.release_id).cases
    assert case.gold.answer.accepted_values == aliases
    assert case.gold.answer.tolerance == tolerance
    assert any(e.canonical_value == "17 million USD" for e in case.gold.evidence)
    for response in ("0.017 million USD", "17,000,000 million USD", "17 million EUR"):
        _check(case, response, False)
    for response in (
        "17 million USD",
        "0.017 billion USD",
        "17,000,000 USD",
        "$17,000,000",
    ):
        _check(case, response, True)
    _check(case, "17,100,000 USD", tolerance is not None)
    _check(case, "17,100,001 USD", False)


@pytest.mark.parametrize(
    "alias",
    [
        "17 million EUR",
        "17 million USD per share",
        "17 million USD or 18 million USD",
        "about 17 million USD",
        "seventeen",
        "17 million",
    ],
)
def test_ambiguous_manual_alias_is_a_blocking_finding(tmp_path, alias):
    formal, dataset_id, case_id = _approved_amount(tmp_path, (alias,))
    with pytest.raises(FormalDatasetError, match="report=") as failure:
        formal.freeze(
            dataset_id,
            release_version="1.0.0",
            case_ids=(case_id,),
            actor="fixture-manager",
        )
    report = formal.releases.reports.get(str(failure.value).split("report=")[1])
    finding = next(item for item in report.findings if item.rule_id == "gold.ambiguity")
    assert finding.severity == "ERROR" and finding.result == "FAIL"
    assert "accepted_values[0]" in finding.message
    assert finding.affected_ids == (
        formal.ledger.current_gold_for_case(dataset_id, case_id).gold_id,
    )
    assert not formal.releases.list()
    gold = BenchmarkAnswerV2(
        kind="numeric", canonical="17", unit="million USD", accepted_values=(alias,)
    )
    assert score_answer("$17 million", gold).verdict == "needs_review"


def test_manual_numeric_gold_parses_canonical_and_independent_alternative_in_declared_units():
    gold = BenchmarkAnswerV2(
        kind="numeric",
        canonical="0.017 billion USD",
        unit="million USD",
        accepted_values=("21,000,000 USD",),
        tolerance=Decimal("0.1"),
    )
    for reply in ("17 million USD", "$20,900,000", "0.0211 billion USD"):
        assert score_answer(reply, gold).passed
    for reply in ("0.017 million USD", "21,000,000 million USD", "$21,100,001"):
        assert not score_answer(reply, gold).passed
