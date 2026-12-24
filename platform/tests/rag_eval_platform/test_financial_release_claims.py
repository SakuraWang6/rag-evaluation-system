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
        ("non-cash operating expenses", "operating expenses"),
        ("non-deductible expenses", "deductible expenses"),
        ("non-deductible expenses", "expenses"),
        ("non-current liabilities", "current liabilities"),
        ("non-interest income", "income"),
        ("discontinued operations income", "income"),
        ("unrealized net income", "net income"),
        ("non-cash expenses", "expenses"),
        ("international licensing income", "domestic licensing income"),
    ],
)
def test_scope_qualifiers_are_part_of_the_requested_metric(catalog, metric, other):
    report, table, question = _report()
    table[2][0] = metric.title()
    question["question"] = question["question"].replace("operating expenses", metric)
    case = _publish(catalog, report)
    _check(case, f"The increase in {metric} was $17 million.", True)
    _check(case, f"The increase in {other} was $17 million.", False)
    _check(case, f"{metric} rose by $17 million.", True)
    _check(case, f"{other} rose by $17 million.", False)
    _check(case, "0.017 billion USD", True)


@pytest.mark.parametrize(
    "metric, other",
    [
        ("非营业费用", "营业费用"),
        ("非经常性营业费用", "营业费用"),
        ("调整后经营费用", "经营费用"),
        ("非流动资产", "流动资产"),
        ("非流动资产", "资产"),
        ("非经营性支出", "支出"),
        ("非利息收入", "利息收入"),
        ("未实现净收益", "净收益"),
        ("调整后的营业费用", "营业费用"),
        ("非经常性的营业费用", "营业费用"),
        ("未调整的经营费用", "经营费用"),
        ("非经营性的支出", "支出"),
        ("非流动的资产", "资产"),
        ("非流动的资产", "流动资产"),
        ("已实现的净收益", "未实现的净收益"),
    ],
)
def test_cjk_metric_qualifiers_cannot_be_discarded(catalog, metric, other):
    report, table, question = _report()
    table[2][0] = metric
    question["question"] = f"{metric}增加了多少百万美元？"
    case = _publish(catalog, report)
    _check(case, f"{metric}增加了1700万美元。", True)
    _check(case, f"{metric.replace('的', '')}增加了1700万美元。", True)
    _check(case, f"{other}增加了1700万美元。", False)


@pytest.mark.parametrize(
    "source, value, reason",
    [
        ("unit", "CNY", "conflicting_annotations"),
        ("unit", "RMB", "conflicting_annotations"),
        ("unit", "RMB millions", "conflicting_annotations"),
        ("unit", "XYZ millions", "conflicting_annotations"),
        ("unit", "USD (in 1,000)", "conflicting_annotations"),
        ("unit", "USD (in 1,000s)", "conflicting_annotations"),
        ("unit", "USD in 1,000", "conflicting_annotations"),
        ("unit", "USD (1,000)", "conflicting_annotations"),
        ("unit", "USD x1000", "conflicting_annotations"),
        ("unit", "millions of Indian rupees", "conflicting_annotations"),
        ("unit", "millions of Japanese yen", "conflicting_annotations"),
        ("unit", "silver tokens millions", "conflicting_annotations"),
        ("unit", "Jamaican dollars millions", "conflicting_annotations"),
        ("cell", "97 CNY", "dimension_conflict_currency"),
        ("cell", "97 RMB", "dimension_conflict_currency"),
        ("cell", "97 XYZ", "dimension_conflict_currency"),
        ("cell", "97元", "dimension_conflict_currency"),
        ("cell", "97 (in 1,000)", "conflicting_annotations"),
        ("cell", "97 (in 1,000s)", "conflicting_annotations"),
        ("cell", "97 in 1,000", "conflicting_annotations"),
        ("cell", "97 (in 1 000s)", "conflicting_annotations"),
        ("cell", "97 Indian rupees", "dimension_conflict_currency"),
        ("cell", "97 Indian rupees million", "dimension_conflict_currency"),
        ("cell", "97 Japanese yen", "dimension_conflict_currency"),
        ("cell", "Swiss francs 97", "dimension_conflict_currency"),
        ("cell", "Jamaican dollars 97", "dimension_conflict_currency"),
        ("cell", "97 million silver tokens", "dimension_conflict_currency"),
        ("cell", "97 million Swiss francs", "dimension_conflict_currency"),
        ("cell", "$97-million silver tokens", "dimension_conflict_currency"),
        ("cell", "97万瑞士法郎", "dimension_conflict_currency"),
        ("cell", "97瑞士法郎", "dimension_conflict_currency"),
        ("cell", "瑞士法郎97", "dimension_conflict_currency"),
        ("heading", "Expenses (RMB millions)", "conflicting_annotations"),
        ("heading", "Expenses (XYZ millions)", "conflicting_annotations"),
        ("heading", "Expenses (millions of XYZ)", "conflicting_annotations"),
        ("heading", "Expenses (USD in 1,000)", "conflicting_annotations"),
        ("heading", "Expenses (USD (1,000))", "conflicting_annotations"),
        ("heading", "Expenses (silver tokens millions)", "conflicting_annotations"),
        ("heading", "Expenses (Jamaican dollars millions)", "conflicting_annotations"),
        (
            "paragraph",
            "Expenses rose to RMB 97 million.",
            "dimension_conflict_currency",
        ),
        ("paragraph", "Expenses rose to 97 (in 1,000s).", "conflicting_annotations"),
        ("paragraph", "Expenses rose to 97 in 1,000.", "conflicting_annotations"),
        (
            "paragraph",
            "Expenses rose to 97 Indian rupees.",
            "dimension_conflict_currency",
        ),
        ("paragraph", "Expenses rose to 97 rupees.", "dimension_conflict_currency"),
        (
            "paragraph",
            "Expenses rose to 97 Japanese yen.",
            "dimension_conflict_currency",
        ),
        ("paragraph", "Expenses rose to 97 yen.", "dimension_conflict_currency"),
        (
            "paragraph",
            "Expenses rose to 97 Swiss francs.",
            "dimension_conflict_currency",
        ),
        (
            "paragraph",
            "Expenses rose to Jamaican dollars 97.",
            "dimension_conflict_currency",
        ),
        (
            "paragraph",
            "Expenses rose to 97 silver tokens.",
            "dimension_conflict_currency",
        ),
        ("paragraph", "营业费用增至97瑞士法郎。", "dimension_conflict_currency"),
        ("paragraph", "Expenses rose to 97 XYZ.", "dimension_conflict_currency"),
        ("paragraph", "Expenses rose to XYZ 97.", "dimension_conflict_currency"),
        ("question", "millions of RMB", "conflicting_annotations"),
        ("question", "millions of Indian rupees", "conflicting_annotations"),
        ("question", "millions of Japanese yen", "conflicting_annotations"),
        ("question", "millions of XYZ", "conflicting_annotations"),
        ("question", "silver tokens millions", "conflicting_annotations"),
        ("question", "Jamaican dollars millions", "conflicting_annotations"),
        ("question", "Swiss francs", "conflicting_annotations"),
        ("question", "（单位：百万瑞士法郎）", "conflicting_annotations"),
        ("question", "USD in 1,000", "conflicting_annotations"),
        ("question", "USD (1,000)", "conflicting_annotations"),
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
    "denomination",
    ["Swiss francs", "Mexican pesos", "Jamaican dollars", "silver tokens"],
)
@pytest.mark.parametrize(
    "source", ["unit", "cell", "paragraph", "question", "heading", "title"]
)
def test_partial_unit_matches_cannot_inherit_table_currency(
    catalog, denomination, source
):
    report, table, question = _report()
    label = f"millions of {denomination}"
    reason, path = "conflicting_annotations", "/table/table/2/2"
    if source == "unit":
        report["table"]["unit"] = label
        path = "/table/unit"
    elif source == "cell":
        table[2][2] = f"97 {denomination}"
        reason = "dimension_conflict_currency"
    elif source == "paragraph":
        report["paragraphs"][1]["text"] = f"Expenses rose to 97 million {denomination}."
        question.update(answer_from="table-text", rel_paragraphs=[2])
        reason, path = "dimension_conflict_currency", "/paragraphs/1/text"
    elif source == "heading":
        table[2][0] = f"Operating expenses ({label})"
        path = "/table/table/2/0"
    elif source == "title":
        report["table"]["title"] = f"All amounts in {label}"
        path = "/table/title"
    else:
        question["question"] = question["question"].replace("millions of USD", label)
    loss = _publish(catalog, report, rejection=reason)
    assert path in loss.evidence_paths


@pytest.mark.parametrize(
    "summary, accepted",
    [
        ("0.014 billion US dollars", True),
        ("0.014 billion Swiss francs", False),
        ("0.014 billion Jamaican dollars", False),
        ("0.014 billion silver tokens", False),
    ],
)
def test_rounded_confirmation_cannot_change_the_currency(catalog, summary, accepted):
    report, _, question = _report(2)
    report["paragraphs"][1]["text"] = f"Reserves were {summary} in FY2023."
    question.update(answer_from="table-text", rel_paragraphs=[2])
    if accepted:
        _check(_publish(catalog, report), "$14 million", True)
    else:
        loss = _publish(catalog, report, rejection="conflicting_annotations")
        assert loss.evidence_paths == ("/paragraphs/1/text",)


@pytest.mark.parametrize(
    "quantity",
    [
        "97 in FY2024",
        "97 in December 2024",
        "97 for the year ended December 31, 2024",
        "97 million in the last fiscal year",
        "97 million US dollars in 2024",
        "97 USD compared with 80 USD last year",
        "97 million dollars during the year",
    ],
)
def test_ordinary_prose_after_a_verified_quantity_is_not_a_currency(catalog, quantity):
    report, _, question = _report()
    report["paragraphs"][1]["text"] = f"Expenses rose to {quantity}."
    question.update(answer_from="table-text", rel_paragraphs=[2])
    case = _publish(catalog, report)
    assert case.gold.answer.unit == "million USD"
    _check(case, "$17 million", True)


@pytest.mark.parametrize(
    "query, statement",
    [
        (
            "How much was the increase in operating expenses?",
            "The company reported 97 million USD.",
        ),
        (
            "How much did operating expenses rise in 2024?",
            "The company recorded 97 in FY2024.",
        ),
        (
            "How much did operating expenses rise in Q4?",
            "Expenses were 97 USD in total.",
        ),
        ("营业费用增加了多少百万美元？", "营业费用增至97百万美元。"),
    ],
)
def test_financial_prose_preserves_periods_and_business_subjects(
    catalog, query, statement
):
    report, _, question = _report()
    report["paragraphs"][1]["text"] = statement
    question.update(question=query, answer_from="table-text", rel_paragraphs=[2])
    case = _publish(catalog, report)
    _check(case, "$17 million", True)


@pytest.mark.parametrize("unit", ["kg", "ms", "hours", "metric tons"])
def test_non_currency_units_keep_their_own_meaning(catalog, unit):
    report, table, question = _report()
    table[0][0] = "Evergrove"
    table[2] = ["Production", f"80 {unit}", f"97 {unit} in FY2024"]
    question.update(
        question="By how much did production increase?",
        unit=unit,
        scale="ones",
    )
    case = _publish(catalog, report)
    assert case.gold.answer.unit == unit
    _check(case, f"17 {unit}", True)
    _check(case, "$17 million", False)


@pytest.mark.parametrize(
    "query, span",
    [
        ("FY2023 的现金储备（单位：瑞士法郎）是多少？", "14 瑞士法郎"),
        ("请以瑞士法郎为单位回答现金储备是多少。", "14 瑞士法郎"),
        ("What were cash reserves, measured in Swiss francs?", "14 Swiss francs"),
        ("What were cash reserves in Swiss francs?", "14 Swiss francs"),
    ],
)
def test_unrecognized_unit_in_both_request_and_span_is_not_prose(catalog, query, span):
    report, table, question = _report(2)
    table[3][1] = span
    question.update(question=query, answer=[span], unit="", scale="")
    loss = _publish(catalog, report, rejection="ambiguous_gold")
    assert loss.evidence_paths == ("/table/table/3/1",)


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
    "question_text",
    [
        "What were cash reserves in millions of USD?",
        "What were cash reserves in millions of USD in FY2023?",
        "What were cash reserves in USD millions?",
        "What were cash reserves (USD millions)?",
        "2023 年的现金储备是多少百万美元？",
        "FY2023 的现金储备（单位：百万美元）是多少？",
        "请用百万美元回答现金储备是多少。",
        "按美元计，现金储备是多少？",
        "现金储备是多少（以 USD 为单位）？",
        "现金储备是多少（百万美元）？",
    ],
)
@pytest.mark.parametrize(
    "span", ["14 rupees", "14 unknown-denomination", "14 Swiss francs"]
)
def test_amount_question_recognizes_units_without_a_fixed_sentence_ending(
    catalog, question_text, span
):
    report, table, question = _report(2)
    table[3][1] = span
    question.update(question=question_text, answer=[span], unit="", scale="")
    loss = _publish(catalog, report, rejection="ambiguous_gold")
    assert "/table/table/3/1" in loss.evidence_paths


@pytest.mark.parametrize(
    "unit, marker, scale, factor, equivalent",
    [
        ("USD", "$", "thousand", "1,000s", "17,000 USD"),
        ("EUR", "€", "million", "1,000,000s", "0.017 billion EUR"),
        ("CNY", "RMB", "million", "1,000,000s", "1700万元"),
        ("JPY", "Japanese yen", "thousand", "1 000s", "17,000 JPY"),
        ("INR", "Indian rupees", "thousand", "1,000", "₹17,000"),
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


@pytest.mark.parametrize("declaration", ["USD (1,000)", "USD in 1,000", "USD ×1000"])
def test_explicit_factor_is_not_confused_with_a_grouped_operand(catalog, declaration):
    report, table, question = _report()
    report["table"]["unit"] = declaration
    table[0][0] = f"Evergrove ({declaration})"
    table[2][2] = "1,000"
    question.update(
        question=f"How much did operating expenses rise in {declaration}?",
        unit=declaration,
        scale="",
        answer=920,
        derivation="1,000 - 80",
    )
    case = _publish(catalog, report)
    assert case.gold.answer.unit == "thousand USD"
    _check(case, "$920,000", True)
    _check(case, "$920 million", False)


def test_accounting_cell_and_unrelated_acronyms_do_not_declare_units(catalog):
    report, table, question = _report()
    table[0][0] = "XYZ (USD millions)"
    table[2][2] = "USD (1,000)"
    question.update(answer=-1080, derivation="-1,000 - 80")
    report["questions"][1]["question"] = "What drove revenue growth in FY2024 (USA)?"
    case = _publish(catalog, report)
    assert case.gold.answer.canonical == "-1080"
    _check(case, "-1080 million USD", True)
    _check(case, "920 million USD", False)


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
        ("employee work permits", "were issued", ("employee work permit", "permit")),
        (
            "employee work schedules",
            "were issued",
            ("employee work schedule", "schedule"),
        ),
        (
            "employee retirement benefit plans",
            "were issued",
            ("employee retirement benefit plan", "plan"),
        ),
        ("store work orders", "were issued", ("store work order", "order")),
        (
            "employee in-service training programs",
            "were issued",
            ("employee in-service training program", "program"),
        ),
        ("employee offer letters", "were issued", ("employee offer letter", "letter")),
        (
            "employee stock option plans",
            "were issued",
            ("employee stock option plan", "plan"),
        ),
        ("employee work visas", "were issued", ("employee work visa", "visa")),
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
    for alias in aliases:
        _check(case, alias, True)
    for reply in ("employee", "employee benefit plan", "plan", "store"):
        reply = f"{value} {reply}{suffix}"
        _check(case, reply, reply in aliases)
    _check(case, str(value), True)


def _resolved_amount(
    tmp_path,
    aliases,
    *,
    question="表格中的营收指标对应的金额是多少？",
    tolerance=None,
    unit="million USD",
    canonical="17",
    evidence="17 million USD",
):
    xml = test_authoring.DOCX_MAIN.replace("延迟", "营收").replace("42 ms", evidence)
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
        editor="authoring-author",
        target_id=target.target_id,
        question=question,
    )
    resolved = authoring.workflow.resolve_answer_evidence(
        authoring.get(dataset_id),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="numeric",
            canonical_answer=canonical,
            unit=unit,
            accepted_values=list(aliases),
            tolerance=tolerance,
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    return authoring, dataset, resolved


def _approved_amount(tmp_path, aliases, **options):
    authoring, dataset, candidate = _resolved_amount(tmp_path, aliases, **options)
    dataset_id = dataset.authoring_dataset_id
    assert candidate.state.value == "review_required"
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


@pytest.mark.parametrize(
    "unit, canonical, aliases, code",
    [
        ("million ¥", "17 million CNY", (), "CNY"),
        ("million ¥", "17 million JPY", (), "JPY"),
        ("million ¥", "17", ("17 million RMB",), "CNY"),
        ("million ¥", "17 million ¥", ("0.017 billion Japanese yen",), "JPY"),
        ("million CNY", "17", ("17 million ¥",), "CNY"),
        ("million JPY", "17", ("17 million ¥",), "JPY"),
    ],
)
def test_shared_currency_symbol_uses_the_entire_frozen_gold_group(
    tmp_path, unit, canonical, aliases, code
):
    formal, dataset_id, case_id = _approved_amount(
        tmp_path,
        aliases,
        unit=unit,
        canonical=canonical,
        evidence=f"17 million {code}",
    )
    release = formal.freeze(
        dataset_id,
        release_version="1.0.0",
        case_ids=(case_id,),
        actor="fixture-manager",
    )
    (case,) = formal.resolve_native_benchmark(release.release_id).cases
    for reply in ("17 million CNY", "17 million RMB", "1700万人民币"):
        _check(case, reply, code == "CNY")
    for reply in ("17 million JPY", "17 million Japanese yen", "1700万日元"):
        _check(case, reply, code == "JPY")
    for reply in ("17 million ¥", "¥1700万"):
        _check(case, reply, True)


@pytest.mark.parametrize(
    "unit, canonical, aliases",
    [
        ("million ¥", "17", ()),
        ("million ¥", "17", ("17 million ¥",)),
        ("million ¥", "17 million CNY", ("17 million JPY",)),
        ("million ¥", "17 million JPY", ("17 million CNY",)),
        ("million ¥", "17", ("17 million CNY", "17 million JPY")),
        ("million CNY", "17", ("17 million JPY",)),
    ],
)
def test_unresolved_or_conflicting_currency_group_cannot_be_frozen(
    tmp_path, unit, canonical, aliases
):
    formal, dataset_id, case_id = _approved_amount(
        tmp_path,
        aliases,
        unit=unit,
        canonical=canonical,
        evidence="17 million CNY",
    )
    with pytest.raises(FormalDatasetError, match="report=") as failure:
        formal.freeze(
            dataset_id,
            release_version="1.0.0",
            case_ids=(case_id,),
            actor="fixture-manager",
        )
    report = formal.releases.reports.get(str(failure.value).split("report=")[1])
    finding = next(item for item in report.findings if item.rule_id == "gold.ambiguity")
    assert finding.result == "FAIL" and finding.severity == "ERROR"
    assert not formal.releases.list()
    gold = BenchmarkAnswerV2(
        kind="numeric",
        canonical=canonical,
        unit=unit,
        accepted_values=aliases,
    )
    for reply in ("17 million CNY", "17 million JPY"):
        assert score_answer(reply, gold).verdict == "needs_review"
