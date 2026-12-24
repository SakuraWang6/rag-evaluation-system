"""Cross-check the subject, literal answer and citations through report statistics."""

import pytest

from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_answer_claims import _check, _stats
from tests.rag_eval_platform.test_financial_projection import _report
from tests.rag_eval_platform.test_financial_release_claims import _publish
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    return PlatformService(
        PlatformPaths(tmp_path_factory.mktemp("claim-context")),
        automatic_semantic_reviews=False,
    )


@pytest.fixture(scope="module")
def paper(service):
    records = _fixture("qasper")
    doc = next(iter(records.values()))
    for key, question, text, spans in (
        (
            "label",
            "Which label occurs most often in the data?",
            "The most frequent label in the data was Unanswerable.",
            ["Unanswerable"],
        ),
        (
            "number",
            "What identifier was used for the leading class?",
            "The leading class was identified as [1].",
            ["[1]"],
        ),
        (
            "classes",
            "What are the two class labels in the data?",
            "Its two labels are Unanswerable and Contradictory.",
            ["Unanswerable", "Contradictory"],
        ),
        (
            "sites",
            "At which sites did the researchers test the method?",
            "Tests took place at Reedbank Basin and Clearwater Basin.",
            ["Reedbank Basin", "Clearwater Basin"],
        ),
    ):
        doc["full_text"][0]["paragraphs"].append(text)
        doc["qas"].append(
            {
                "question_id": key,
                "question": question,
                "answers": [
                    {"answer": {"extractive_spans": spans, "evidence": [text]}}
                ],
            }
        )
    catalog = service.formal_datasets
    ledger = _import(catalog, "qasper", records)
    assert not ledger.exclusions
    (record,) = ledger.documents
    return {
        case.case_id: case
        for case in catalog.resolve_native_benchmark(record.release_id).cases
    }


@pytest.mark.parametrize(
    "requested, scope, other",
    [
        ("operating expenses of Segment A", "Segment A", "Segment B"),
        ("Segment A operating expenses", "Segment A", "Segment B"),
        ("operating expenses – Segment A", "Segment A", "Segment B"),
        ("operating expenses - Segment A", "Segment A", "Segment B"),
        ("operating expenses — Department B", "Department B", "Department C"),
        ("operating expenses – Division East", "Division East", "Division West"),
        (
            "operating expenses — Western Division",
            "Western Division",
            "Eastern Division",
        ),
        ("operating expenses, segment A", "Segment A", "Segment B"),
        ("operating expenses of business segment A", "Segment A", "Segment B"),
        ("operating expenses of segment A", "business segment A", "segment B"),
        ("A-division operating expenses", "Division A", "Division B"),
        ("operating expenses of Division East", "East Division", "West Division"),
        ("operating expenses of segment A-1", "Segment A-1", "Segment A-2"),
        ("operating expenses of Segment 1", "Segment 1", "Segment 2"),
        ("Operating expenses (segment A)", "Segment A", "Segment C"),
        ("operating expenses for Department B", "Department B", "Department A"),
        ("Department B's operating expenses", "Department B", "Department C"),
        ("operating expenses of Division North", "Division North", "Division South"),
        (
            "operating expenses of the retail segment",
            "retail segment",
            "wholesale segment",
        ),
    ],
)
def test_segment_and_total_must_match_in_both_positions(
    service, requested, scope, other
):
    report, rows, question = _report()
    rows[2][0] = requested.title()
    rows += [
        ["Total operating expenses", "100", "135"],
        [f"{other} operating expenses", "20", "38"],
    ]
    question["question"] = question["question"].replace("operating expenses", requested)
    case = _publish(service.formal_datasets, report)
    assert (case.gold.answer.canonical, case.gold.answer.unit) == ("17", "million USD")
    for subject in (
        requested,
        f"Operating expenses of {scope}",
        f"{scope} operating expenses",
        f"{scope}’s operating expenses",
    ):
        _check(service, case, f"{subject} rose by $17 million.", "correct")
    for subject in (
        "Total operating expenses",
        f"Operating expenses for {other}",
        f"{other} operating expenses",
    ):
        _check(service, case, f"{subject} rose by $17 million.", "incorrect")
    _check(
        service,
        case,
        f"{scope} non-operating expenses rose by $17 million.",
        "incorrect",
    )
    _check(
        service, case, f"{scope} operating expenses fell by $17 million.", "incorrect"
    )
    _check(service, case, "$17 million", "correct")


@pytest.fixture(scope="module")
def total(service):
    report, rows, question = _report()
    rows[2][0] = "Total operating expenses"
    rows.append(["Operating expenses of segment A", "40", "60"])
    question["question"] = question["question"].replace(
        "operating expenses", "total operating expenses"
    )
    return _publish(service.formal_datasets, report)


@pytest.mark.parametrize(
    "subject",
    [
        "Segment A operating expenses",
        "Operating expenses of Segment A",
        "Department C's operating expenses",
    ],
)
def test_total_is_not_the_department_in_the_other_direction(service, total, subject):
    _check(service, total, "Total operating expenses rose by $17 million.", "correct")
    _check(service, total, f"{subject} rose by $17 million.", "incorrect")


@pytest.mark.parametrize(
    "prefix",
    ["", "请问", "请问，", "请问一下", "请问下", "请问一下，贵公司", "请问您，"],
)
def test_question_courtesy_does_not_modify_the_financial_metric(service, prefix):
    report, _, question = _report()
    question["question"] = f"{prefix}营业费用增加了多少百万美元？"
    case = _publish(service.formal_datasets, report)
    _check(service, case, "营业费用增加了1700万美元。", "correct")
    _check(service, case, "非营业费用增加了1700万美元。", "incorrect")
    _check(service, case, "营业费用减少了1700万美元。", "incorrect")


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        " [1]",
        "[1].",
        " 【1】",
        " [1, 2] [3]",
        " [ 1 ]",
        " [1,  2]",
        " [ 1 ; 2 ]!",
        " 【 1，２ 】. [3]",
        " [1]. [ 2 ] Source: [ 1 , 2 ] Table 1.",
        " [1]\n### References\n[1] Table 1.",
        " Source: Table 1.",
    ],
)
def test_pure_citations_leave_answers_refusals_and_denominators_unchanged(
    service, paper, total, suffix
):
    uncited = [
        ("label", "Unanswerable", "correct"),
        ("label", "The answer is Unanswerable.", "correct"),
        ("label", "Label: Unanswerable", "correct"),
        ("label", "The most frequent label is Unanswerable.", "correct"),
        ("label", "The most frequent label in the data was Unanswerable.", "correct"),
        ("label", "I cannot answer.", "incorrect"),
        ("basin", "Unanswerable", "incorrect"),
        ("basin", "I cannot answer.", "incorrect"),
        ("manufacturer", "Unanswerable", "correct"),
        ("manufacturer", "No manufacturer is named in the paper.", "correct"),
        ("basin", "Reedbank Basin", "correct"),
        ("sites", "Reedbank Basin, Clearwater Basin", "correct"),
        ("sites", "I cannot answer.", "incorrect"),
        ("forecasts", "No", "correct"),
    ]
    judged = {
        (key, reply): _check(service, paper[key], reply + suffix, verdict)
        for key, reply, verdict in uncited
    }
    _check(service, total, "$17 million" + suffix, "correct")
    _check(service, total, "$77 million" + suffix, "incorrect")
    stats = _stats(
        service,
        judged["label", "Unanswerable"],
        judged["basin", "I cannot answer."],
        judged["manufacturer", "No manufacturer is named in the paper."],
        judged["sites", "I cannot answer."],
    )
    assert stats["answerable"] == stats["judged"] == 3
    assert stats["unanswerable"] == stats["correct_refusals"] == 1
    assert stats["pass_rate"] == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    "reply, verdict",
    [
        ("The paper is silent on the manufacturer.", "correct"),
        ("The manufacturer is missing from the paper.", "correct"),
        ("The paper leaves out the manufacturer.", "correct"),
        ("The manufacturer is left out of the study.", "correct"),
        ("The manufacturer was left unnamed.", "correct"),
        ("The manufacturer cannot be identified.", "correct"),
        ("The manufacturer of the river gauges is omitted in the paper.", "correct"),
        ("Information about the manufacturer is absent from the article.", "correct"),
        ("The identity of the manufacturer is absent from the report.", "correct"),
        ("The paper excludes any mention of the manufacturer.", "correct"),
        ("The text lacks details on the manufacturer.", "correct"),
        ("It is unclear from the paper who made the river gauges.", "correct"),
        (
            "The paper provides insufficient information about the manufacturer.",
            "correct",
        ),
        ("The article omits information about the manufacturer.", "correct"),
        ("The paper declines to name the manufacturer.", "correct"),
        ("The paper keeps silent on the manufacturer.", "correct"),
        ("文中并无制造商信息。", "correct"),
        ("制造商信息未见披露。", "correct"),
        ("文章对制造商一字未提。", "correct"),
        ("论文省略了制造商信息。", "correct"),
        ("文中没说制造商。", "correct"),
        ("The paper leaves out the author.", "needs_review"),
        ("The paper leaves out the manufacturer, except Acme.", "needs_review"),
        ("The manufacturer is missing from the paper. It was Acme.", "needs_review"),
        ("The manufacturer is missing from the conference.", "needs_review"),
        ("The manufacturer was absent at the meeting.", "needs_review"),
        (
            "Information about the purchase date is absent from the article.",
            "needs_review",
        ),
        (
            "The manufacturer of the rain gauges is missing from the paper.",
            "needs_review",
        ),
        ("The manufacturer remains a mystery.", "needs_review"),
        ("文中并无作者信息。", "needs_review"),
        ("论文省略了制造商信息，但正确答案是甲公司。", "needs_review"),
        ("No manufacturer is named in the paper. [1–2]", "needs_review"),
        ("No manufacturer is named in the paper. [1-2]", "needs_review"),
        ("No manufacturer is named in the paper. [1, Acme]", "needs_review"),
        ("It is impossible to tell who made the river gauges.", "correct"),
        ("The study does not identify the manufacturer.", "correct"),
        ("The article says nothing about the manufacturer.", "correct"),
        ("The paper contains no details about the manufacturer.", "correct"),
        ("The makers of the river gauges are not identified.", "correct"),
        ("The manufacturer of these gauges is unknown.", "correct"),
        (
            "The authors give no information on who produced the river gauges.",
            "correct",
        ),
        (
            "There is no way to know who made the river gauges from the paper.",
            "correct",
        ),
        ("It is unclear who made the river gauges.", "correct"),
        ("无法从文中确认制造商是谁。", "correct"),
        ("The article says nothing about the author.", "needs_review"),
        ("It is unclear who made the rain gauges.", "needs_review"),
        ("The manufacturer of these boats is unknown.", "needs_review"),
        (
            "The article says nothing about the manufacturer. It was Acme.",
            "needs_review",
        ),
        ("The report is silent about the maker of the river gauges. [1]", "correct"),
        (
            "It is not possible to determine the manufacturer's name from the paper.",
            "correct",
        ),
        ("原文对制造商只字未提。", "correct"),
        ("原文对水位计的制造商只字未提。", "needs_review"),
        ("从文中无法得知制造商是谁。 [1]", "correct"),
        ("The paper is silent on the author. [1]", "needs_review"),
        ("The paper is silent on the manufacturer. It was Acme. [1]", "needs_review"),
        ("It is impossible to tell when the river gauges were made.", "needs_review"),
        ("It is impossible to tell who made the boats.", "needs_review"),
        (
            "The manufacturer is Acme. The article is silent on the price.",
            "needs_review",
        ),
        ("No manufacturer is named. [1] Source: Acme.", "needs_review"),
        ("Acme made the gauges. [1]", "incorrect"),
        ("[1]", "incorrect"),
    ],
)
def test_on_topic_and_complete_refusals_only(service, paper, reply, verdict):
    _check(service, paper["manufacturer"], reply, verdict)


@pytest.mark.parametrize(
    "reply, verdict",
    [
        ("[1]", "correct"),
        ("The answer is [1].", "correct"),
        ("[1] [2]", "correct"),
        ("[1][7].", "correct"),
        ("[1] [2, 3] [4]", "correct"),
        ("[1] [ 2 ,  3 ] [4]", "correct"),
        ("[2] [ 1 ]", "needs_review"),
        ("[2] [1,  2]", "needs_review"),
        ("[1-2]", "needs_review"),
        ("The answer is [1] [3].", "correct"),
        ("[2] [1]", "needs_review"),
        ("The answer is [2] [1].", "needs_review"),
        ("[1]. Source: Table 2.", "correct"),
        ("The answer is [2]. [1]", "needs_review"),
        ("Source: [1]", "needs_review"),
    ],
)
def test_a_bracketed_identifier_can_be_the_entire_answer(
    service, paper, reply, verdict
):
    _check(service, paper["number"], reply, verdict)


@pytest.mark.parametrize(
    "reply",
    [
        "The answer is not Unanswerable. [1]",
        "The wrong answer is Unanswerable.",
        "The least frequent label is Unanswerable.",
        "The answer is Classified. Source: Unanswerable.",
        "Unanswerable [1]. Correction: Classified.",
        "Unanswerable. Source: Table 1. The answer is Classified.",
    ],
)
def test_cited_and_negated_labels_are_not_positive_assertions(service, paper, reply):
    _check(service, paper["label"], reply, "needs_review")


@pytest.mark.parametrize(
    "scope, other",
    [
        ("甲部门", "乙部门"),
        ("部门A", "部门B"),
        ("A分部", "B分部"),
        ("销售部门", "财务部门"),
        ("产品A", "产品B"),
        ("组B", "组A"),
        ("项目组甲", "项目组乙"),
    ],
)
def test_chinese_business_unit_stays_attached_to_the_metric(service, scope, other):
    report, rows, question = _report()
    rows[2][0] = f"{scope}营业费用"
    rows.append(["总营业费用", "100", "135"])
    question["question"] = f"请问{scope}的营业费用增加了多少百万美元？"
    case = _publish(service.formal_datasets, report)
    _check(service, case, f"{scope}营业费用增加了1700万美元。", "correct")
    _check(service, case, f"营业费用（{scope}）增加了1700万美元。", "correct")
    _check(service, case, f"{other}营业费用增加了1700万美元。", "incorrect")
    _check(service, case, "总营业费用增加了1700万美元。", "incorrect")


@pytest.mark.parametrize(
    "scope", ["Segment A", "Segment B", "Division A-1", "Segment 12"]
)
@pytest.mark.parametrize("gap", ["", " "])
def test_mixed_script_scope_does_not_require_spaces_around_de(service, scope, gap):
    report, rows, question = _report()
    metric = f"{scope}{gap}的{gap}营业费用"
    rows[2][0] = metric
    rows.append(["总营业费用", "100", "135"])
    question["question"] = f"请问{metric}增加了多少百万美元？"
    case = _publish(service.formal_datasets, report)
    _check(service, case, f"{scope}的营业费用增加了1700万美元。", "correct")
    _check(service, case, "Segment C 的营业费用增加了1700万美元。", "incorrect")
    _check(service, case, "总营业费用增加了1700万美元。", "incorrect")
    _check(service, case, "1700万美元。", "correct")


@pytest.mark.parametrize("scope", ["A", "Production A", "组织X"])
def test_unknown_owner_before_particle_cannot_be_dropped(service, scope):
    report, rows, question = _report()
    rows[2][0] = f"{scope}的营业费用"
    rows.append(["总营业费用", "100", "135"])
    question["question"] = f"请问{scope}的营业费用增加了多少百万美元？"
    case = _publish(service.formal_datasets, report)
    _check(service, case, "总营业费用增加了1700万美元。", "needs_review")


@pytest.mark.parametrize(
    "scope",
    [
        "of the corporate office",
        "of segment North America",
        "of Retail",
        "after tax",
        "attributable to the retail arm",
        "specific to Product A",
        "allocated to the logistics team",
        "— North America",
        "– segment A after tax",
    ],
)
def test_unresolved_qualifier_does_not_reduce_to_an_unconditional_total(service, scope):
    report, rows, question = _report()
    metric = f"operating expenses {scope}"
    rows[2][0] = metric
    rows.append(["Total operating expenses", "100", "135"])
    question["question"] = question["question"].replace("operating expenses", metric)
    case = _publish(service.formal_datasets, report)
    _check(
        service, case, "Total operating expenses rose by $17 million.", "needs_review"
    )
    _check(service, case, "$17 million", "correct")


@pytest.mark.parametrize(
    "metric, partial",
    [
        ("marketing and sales operating expenses", "sales operating expenses"),
        ("finance and retail operating expenses", "retail operating expenses"),
        ("research and development expenses", "development expenses"),
        (
            "North and South Division operating expenses",
            "South Division operating expenses",
        ),
        (
            "West or East Division operating expenses",
            "East Division operating expenses",
        ),
        (
            "North and the South Division operating expenses",
            "South Division operating expenses",
        ),
        ("销售部和财务部的营业费用", "财务部的营业费用"),
        ("销售部与财务部的营业费用", "财务部的营业费用"),
        ("operating expenses: Retail", "Total operating expenses"),
        ("operating expenses: Product A", "Total operating expenses"),
        ("operating expenses of segment A.1", "operating expenses of segment A"),
        ("operating expenses of segment 1.2", "operating expenses of segment 1"),
        ("operating expenses for division A.2", "operating expenses of division A"),
        ("operating expenses for FY2024 of Retail", "Total operating expenses"),
        ("operating expenses for FY2024: Product A", "Total operating expenses"),
    ],
)
def test_incomplete_metric_scope_cannot_receive_full_credit(service, metric, partial):
    report, rows, question = _report()
    rows[2][0] = metric.title()
    rows.append([partial.title(), "30", "35"])
    if metric.isascii():
        question["question"] = question["question"].replace(
            "operating expenses", metric
        )
        reply = f"{partial} rose by $17 million."
    else:
        question["question"] = f"请问{metric}增加了多少百万美元？"
        reply = f"{partial}增加了1700万美元。"
    case = _publish(service.formal_datasets, report)
    _check(service, case, reply, "needs_review")
    _check(service, case, "$17 million", "correct")


@pytest.mark.parametrize(
    "tail, subject, expected",
    [
        ("for Retail", "Total", "needs_review"),
        ("in the corporate office", "Total", "needs_review"),
        ("after tax", "Total", "needs_review"),
        ("for Division A.1", "Division A", "needs_review"),
        ("for Division North America", "Division North", "needs_review"),
        ("in 2024 for Retail", "Total", "needs_review"),
        ("for North and South Division", "South Division", "needs_review"),
        ("between FY2023 and FY2024", "Total", "correct"),
        ("for FY2024", "Total", "correct"),
        ("for the South Division", "South Division", "correct"),
        ("for Division A in FY2024", "Division A", "correct"),
        ("for Division A in FY2024", "Division B", "incorrect"),
    ],
)
def test_movement_is_not_the_end_of_the_metric_scope(service, tail, subject, expected):
    report, rows, question = _report()
    rows[2][0] = f"Operating expenses {tail}"
    question["question"] = (
        f"How much did operating expenses rise {tail} in millions of USD?"
    )
    case = _publish(service.formal_datasets, report)
    _check(
        service, case, f"{subject} operating expenses rose by $17 million.", expected
    )
    _check(service, case, "$17 million", "correct")


@pytest.mark.parametrize("metric", ["营收率", "营业费用率"])
def test_rate_of_a_metric_is_not_the_underlying_metric(service, metric):
    report, rows, question = _report(0)
    rows[1][0] = metric
    question["question"] = f"{metric}增长了百分之多少？"
    case = _publish(service.formal_datasets, report)
    _check(service, case, f"{metric[:-1]}增长了25%。", "needs_review")
    _check(service, case, "25%", "correct")


@pytest.mark.parametrize("other", ["segment B", "B"])
def test_multiple_business_units_require_review_instead_of_guessing(service, other):
    report, _, question = _report()
    question["question"] = (
        f"How much did operating expenses of segment A and {other} rise in millions of USD?"
    )
    case = _publish(service.formal_datasets, report)
    _check(
        service,
        case,
        "Segment A operating expenses rose by $17 million.",
        "needs_review",
    )


@pytest.mark.parametrize(
    "reply",
    [
        "The class is Unanswerable.",
        "The most frequent label is “Unanswerable”.",
        'The most frequent label was "Unanswerable".',
        "The label that occurs most often is Unanswerable.",
        "The most frequent label in the dataset was Unanswerable.",
    ],
)
def test_quoted_labels_and_restatements_match_single_assertions(service, paper, reply):
    _check(service, paper["label"], reply + " [1]", "correct")
    _check(service, paper["label"], reply + " Correction: Unknown. [1]", "needs_review")


@pytest.mark.parametrize(
    "reply",
    [
        "The article says nothing about the testing location.",
        "The study does not identify the testing location.",
        "The testing location is missing from the paper.",
        "The paper leaves out the testing location.",
        "Information about the testing location is absent from the text.",
        "The paper contains no details about the testing location.",
    ],
)
def test_explicit_refusals_about_an_answerable_target_remain_in_denominator(
    service, paper, reply
):
    _check(service, paper["basin"], reply + " [1]", "incorrect")


def test_conjunction_of_class_labels_is_a_set_when_it_matches_in_full(service, paper):
    _check(service, paper["classes"], "Contradictory and Unanswerable [1]", "correct")
    _check(
        service, paper["classes"], "Contradictory or Unanswerable [1]", "needs_review"
    )


@pytest.mark.parametrize(
    "metric",
    [
        "Product A operating expenses",
        "Location 9 operating expenses",
        "Retail: operating expenses",
        "Division A-1's pre-tax operating expenses of Operations",
        "West's operating expenses",
    ],
)
def test_unresolved_prefix_cannot_vanish_before_the_metric(service, metric):
    report, rows, question = _report()
    rows[2][0] = metric.title()
    rows.append(["Total operating expenses", "100", "135"])
    question["question"] = question["question"].replace("operating expenses", metric)
    case = _publish(service.formal_datasets, report)
    _check(
        service, case, "Total operating expenses rose by $17 million.", "needs_review"
    )
    _check(service, case, "$17 million", "correct")


@pytest.mark.parametrize(
    "subject", ["Segment revenues", "Department expenses", "Division profit"]
)
def test_a_metric_colliding_with_a_unit_name_does_not_become_a_bare_value(
    service, total, subject
):
    _check(service, total, f"{subject} rose by $17 million.", "needs_review")


def test_explicit_total_without_named_metric_needs_review_on_scoped_question(service):
    report, rows, question = _report()
    rows[2][0] = "Operating expenses of Segment A"
    rows.append(["Total operating expenses", "100", "135"])
    question["question"] = question["question"].replace(
        "operating expenses", "operating expenses of Segment A"
    )
    case = _publish(service.formal_datasets, report)
    for reply in (
        "The total rose by $17 million.",
        "Total amount: $17 million.",
        "总金额增加了1700万美元。",
    ):
        _check(service, case, reply, "needs_review")
    _check(service, case, "The amount rose by $17 million.", "correct")
    _check(service, case, "$17 million", "correct")
