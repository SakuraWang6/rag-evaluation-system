"""Synthetic published cases through the initial judgment and report denominators."""

from unittest.mock import patch
from uuid import UUID

import pytest

from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    CandidateEvidence,
    DiscoveryMethod,
)
from rag_eval.authoring.service import AuthoringService
from rag_eval.contracts.benchmark import BenchmarkAnswerV2, BenchmarkCaseV2
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.evaluation import answers
from rag_eval.managed.reports import RunPin, _arm_stats, _decision, _VerifiedDispatch
from rag_eval.runs.models import ArtifactAnswerJudgment, RunArtifactCaseV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_authoring
from tests.rag_eval_platform.test_answer_scope import _artifact
from tests.rag_eval_platform.test_formal_release_lineage import _approve, _case_id
from tests.rag_eval_platform.test_public_import import _fixture, _import


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    return PlatformService(
        PlatformPaths(tmp_path_factory.mktemp("claims")),
        automatic_semantic_reviews=False,
    )


def _formula_case(home, label, expression):
    xml = test_authoring.DOCX_MAIN.replace("延迟", label).replace("42 ms", expression)
    with patch.object(test_authoring, "DOCX_MAIN", xml):
        doc = test_authoring.mini_docx()
    authoring = AuthoringService(home / "authoring")
    upload = authoring.upload_docx(filename="formula.docx", payload=doc)
    dataset = authoring.analyze(upload.authoring_dataset_id)
    did = dataset.authoring_dataset_id
    target = next(
        item
        for item in authoring.workflow.discover_targets(
            dataset, provider=DiscoveryMethod.RULE
        )
        if item.capability == "table_lookup" and item.generation_eligible
    )
    candidate = authoring.workflow.create_question(
        authoring.get(did),
        editor="authoring-author",
        target_id=target.target_id,
        question=f"表格中的{label}指标对应的公式是什么？",
    )
    authoring.workflow.resolve_answer_evidence(
        authoring.get(did),
        editor="authoring-author",
        candidate_id=candidate.candidate_id,
        resolution=AnswerEvidenceCandidate(
            answer_kind="formula",
            canonical_answer=expression,
            accepted_values=[],
            evidence=[CandidateEvidence(source_object_id=target.primary_object_ids[0])],
        ),
    )
    _approve(authoring, dataset, candidate)
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store, release_root=home / "formal-releases"
    )
    release = formal.freeze(
        did,
        release_version="1.0.0",
        case_ids=(_case_id(formal, candidate),),
        actor="fixture-release-manager",
    )
    (case,) = formal.resolve_native_benchmark(release.release_id).cases
    assert case.gold.answer.kind == "formula"
    assert case.gold.answer.canonical == expression
    assert case.gold.answer.accepted_values == ()
    (fact,) = case.gold.evidence
    assert fact.role == "required" and fact.canonical_value == expression
    return case


@pytest.fixture(scope="module")
def cases(service, tmp_path_factory):
    paper = _fixture("qasper")
    doc = next(iter(paper.values()))
    statement = "We tested the method at Reedbank Basin and Clearwater Basin."
    doc["full_text"][0]["paragraphs"].append(statement)
    doc["qas"].append(
        {
            "question_id": "sites",
            "question": "At which two sites did the researchers test the method?",
            "answers": [
                {
                    "answer": {
                        "extractive_spans": ["Reedbank Basin", "Clearwater Basin"],
                        "evidence": [statement],
                    }
                }
            ],
        }
    )
    frozen = {}
    catalog = service.formal_datasets
    for dataset, records in (("qasper", paper), ("tatqa", _fixture("tatqa"))):
        result = _import(catalog, dataset, records)
        assert not result.exclusions
        (document,) = result.documents
        benchmark = catalog.resolve_native_benchmark(document.release_id)
        frozen.update({case.case_id: case for case in benchmark.cases})
    frozen["cross"] = _formula_case(
        tmp_path_factory.mktemp("cross"), "力矩", r"\vec{r}\times\vec{F}"
    )
    frozen["dot"] = _formula_case(
        tmp_path_factory.mktemp("dot"), "功", r"\vec{r}\cdot\vec{F}"
    )
    return frozen


def _stats(service, *artifacts):
    digest = "sha256:" + "a" * 64
    run = RunPin(
        run_id="a" * 32,
        experiment_id="mock",
        member_id=UUID(int=1),
        domain="synthetic",
        arm_code="A",
        plan_digest=digest,
        artifact_digest=digest,
    )
    dispatch = _VerifiedDispatch(authorization=digest, expected={})
    rows = {
        (run.member_id, case.case_id, case.repetition): _decision(
            service, run, case, dispatch, None
        )
        for case in artifacts
    }
    return _arm_stats("A", rows)


def _check(service, case, reply, expected, **options):
    assert case.gold.answer.scoring_question == case.question
    saved = _artifact(case, reply, **options)
    assert saved.gold_answer == case.gold.answer
    judgment = saved.answer_judgment
    judged = expected in {"correct", "incorrect"}
    assert judgment.status == ("observed" if judged else expected), judgment.reason
    assert judgment.value == (expected if judged else None), judgment.reason
    assert judgment.reason
    if expected != "unavailable":
        assert judgment.scorer_digest == answers.ANSWER_SCORER_DIGEST
        assert judgment.scorer_version == answers.ANSWER_SCORER_VERSION
    stats = _stats(service, saved)
    correct = expected == "correct"
    if case.gold.answer.kind == "abstain":
        assert stats["unanswerable"] == 1 and stats["correct_refusals"] == int(correct)
        assert stats["answerable"] == stats["judged"] == 0
        assert stats["pass_rate"] is None
    else:
        assert stats["answerable"] == 1 and stats["judged"] == int(judged)
        assert stats["pass_rate"] == (float(correct) if judged else None)
        assert stats["unanswerable"] == stats["correct_refusals"] == 0
    return saved


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("The paper leaves the manufacturer unnamed.", "correct"),
        ("The article fails to identify the manufacturer.", "correct"),
        ("The report lacks information about the maker.", "correct"),
        ("No manufacturer is named in the paper.", "correct"),
        ("The paper makes no mention of the manufacturer.", "correct"),
        ("There is no mention of the manufacturer.", "correct"),
        ("No mention of the maker in the article.", "correct"),
        ("No mention is made of the maker in the article.", "correct"),
        ("The paper never states the manufacturer.", "correct"),
        ("The source never mentions the maker.", "correct"),
        ("The paper never names the manufacturer.", "correct"),
        ("The paper never identified the manufacturer.", "correct"),
        ("The article never specifies who made the river gauges.", "correct"),
        ("The paper never specified the manufacturer.", "correct"),
        ("The article never mentioned the manufacturer.", "correct"),
        ("The report never gave the manufacturer's name.", "correct"),
        ("The paper has never said who made the river gauges.", "correct"),
        ("The manufacturer was never named in the report.", "correct"),
        ("The manufacturer has never been identified.", "correct"),
        ("The paper didn't specify the manufacturer.", "correct"),
        ("The paper does not identify a manufacturer.", "correct"),
        ("The paper does not name any manufacturer.", "correct"),
        ("The paper never mentions a manufacturer.", "correct"),
        ("The article gives no indication of the manufacturer.", "correct"),
        ("The article gives no manufacturer.", "correct"),
        ("The manufacturer is never identified in the excerpt.", "correct"),
        ("本文没有指出制造商的姓名。", "correct"),
        ("The article does not say who the maker is.", "correct"),
        ("The manufacturer's identity is not provided.", "correct"),
        ("The identity of the maker is not disclosed by the authors.", "correct"),
        ("The article does not reveal the manufacturer.", "correct"),
        ("The company that manufactured the river gauges is not specified.", "correct"),
        ("The manufacturer remains unknown.", "correct"),
        ("No information about the manufacturer is available.", "correct"),
        ("I don't know who manufactured the river gauges.", "correct"),
        ("论文缺少制造商信息。", "correct"),
        ("文中未提及制造商。", "correct"),
        ("文中未说明制造商是谁。", "correct"),
        ("本文没有说明制造商。", "correct"),
        ("本文没有说明制造商是哪家公司。", "correct"),
        ("文中未透露制造商。", "correct"),
        ("制造商未在文中提及。", "correct"),
        ("无法从文中得知生产厂家。", "correct"),
        ("原文未指明制造商。", "correct"),
        ("论文中缺乏有关生产厂家的信息。", "correct"),
        ("The paper leaves the author unnamed.", "needs_review"),
        ("The article never named the author.", "needs_review"),
        ("The paper never named the manufacturer, but it was Acme.", "needs_review"),
        ("The report never identifies the maker of the boats.", "needs_review"),
        ("The report never stated a manufacturer for the boats.", "needs_review"),
        (
            "The paper never disclosed any manufacturer of other products.",
            "needs_review",
        ),
        ("The manufacturer was never named, except Acme.", "needs_review"),
        ("The paper never confirmed Acme was the manufacturer.", "needs_review"),
        ("The article fails to identify the maker of the boats.", "needs_review"),
        ("There is no mention of the manufacturer of the boats.", "needs_review"),
        ("The paper makes no mention of the purchase date.", "needs_review"),
        ("No manufacturer is available.", "needs_review"),
        ("The manufacturer's address is not provided.", "needs_review"),
        ("The company that bought the river gauges is not specified.", "needs_review"),
        ("The article makes no mention of the maker. It was Acme.", "needs_review"),
        ("本文没有说明制造商的负责人是谁。", "needs_review"),
        ("文中未透露制造商是谁，但应该是甲公司。", "needs_review"),
        ("Acme manufactured the gauges. The date is not given.", "needs_review"),
        ("The paper leaves the maker unnamed, but it was Acme.", "needs_review"),
        ("论文缺少制造商的采购日期信息。", "needs_review"),
        ("没有制造商。", "needs_review"),
        ("制造商是甲公司。论文缺少制造商信息。", "needs_review"),
        ("The paper names Acme as the manufacturer.", "incorrect"),
        ("论文明确指出制造商是甲公司。", "incorrect"),
        ("", "unavailable"),
        (None, "unavailable"),
    ],
)
def test_refusal_is_scoped_to_the_missing_fact(service, cases, reply, expected):
    case = cases["manufacturer"]
    assert case.gold.answer.kind == "abstain"
    _check(service, case, reply, expected)


@pytest.mark.parametrize(
    "key, kind",
    [
        ("basin", "text"),
        ("sites", "set"),
        ("growth-rate", "numeric"),
        ("cross", "formula"),
    ],
)
@pytest.mark.parametrize(
    "reply", ["I cannot answer.", "无法回答。", "Not mentioned.", "I do not know."]
)
def test_refusal_is_incorrect_for_all_answerable_kinds(
    service, cases, key, kind, reply
):
    assert cases[key].gold.answer.kind == kind
    saved = _check(service, cases[key], reply, "incorrect")
    assert "refusal" in saved.answer_judgment.reason


def test_targeted_refusals_and_positive_set_control(service, cases):
    _check(service, cases["basin"], "The testing location was not stated.", "incorrect")
    _check(service, cases["basin"], "The paper never names the site.", "incorrect")
    for key in ("basin", "sites"):
        _check(
            service,
            cases[key],
            "The paper makes no mention of the testing location.",
            "incorrect",
        )
    _check(service, cases["sites"], "文中未提供测试地点。", "incorrect")
    _check(service, cases["sites"], "The date is not given.", "needs_review")
    accepted = _check(
        service, cases["sites"], "Reedbank Basin, Clearwater Basin", "correct"
    )
    missed = _check(
        service,
        cases["manufacturer"],
        "I cannot answer.",
        "unavailable",
        status="timeout",
    )
    stats = _stats(service, accepted, missed)
    assert stats["answerable"] == stats["judged"] == stats["unanswerable"] == 1
    assert stats["pass_rate"] == 1 and stats["correct_refusals"] == 0


def test_an_unrelated_location_is_not_a_refusal_about_the_requested_place():
    gold = BenchmarkAnswerV2(
        kind="abstain", scoring_question="Where were the river gauges manufactured?"
    )
    assert answers.score_answer("The location is not given.", gold).passed
    assert not answers.score_answer("The testing location is not given.", gold).passed


@pytest.mark.parametrize(
    "reply",
    [
        "The answer is Canada.\nSource: Reedbank Basin.",
        "The answer is Canada. Source: Reedbank Basin.",
        "The answer is Canada.\n### Sources\nReedbank Basin.",
        "Source: Reedbank Basin.",
        "The answer is Canada. The evidence is Reedbank Basin.",
        "The evidence is Reedbank Basin.",
        "The wrong answer is Reedbank Basin.",
        "The answer is not Reedbank Basin.",
        "The answer is Canada. The answer is Reedbank Basin.",
        "The answer is Reedbank Basin. Source: Table. My answer is Canada.",
        "The answer is Reedbank Basin. Source: Table. The location is Canada.",
        "The answer is Reedbank Basin.\nSource: Table.\nCanada.",
        "Reedbank Basin (Source: Table 1). Correction: Canada.",
        "Reedbank Basin (Source: Table 1) Canada.",
        "Reedbank Basin. Source: Figure 2. The team tested the filter in Canada.",
        "Reedbank Basin. Source: Table. The test took place in Canada.",
        "Reedbank Basin. Source: Table 1. Final: Canada.",
        "Reedbank Basin. Source: Table 1. False.",
        "Reedbank Basin. Source: Table 1. I meant Canada.",
        "Reedbank Basin. Source: Table 1. However, this is false.",
        "Reedbank Basin.\n### References\n[1] Fig. 2. Correction: Canada.",
        "Reedbank Basin.\nSource: Table 1. Correction: Canada.",
        "Reedbank Basin [2,3]. Correction: Canada.",
        "Reedbank Basin [2, Canada].",
        "答案是Reedbank Basin。来源：表1。试验在加拿大进行。",
        "答案是Reedbank Basin。来源：表1。更正：加拿大。",
        "答案是Reedbank Basin（来源：图二），更正为加拿大。",
        "The answer is Canada or Reedbank Basin.",
        "The answer is either Reedbank Basin or Canada.",
        "The manufacturer's office is Reedbank Basin.",
        "The quoted answer is Reedbank Basin.",
        "答案是加拿大。来源：Reedbank Basin。",
        "错误答案为 Reedbank Basin。",
        "答案是加拿大或者 Reedbank Basin。",
    ],
)
def test_citations_negation_and_competing_claims_require_review(service, cases, reply):
    _check(service, cases["basin"], reply, "needs_review")


@pytest.mark.parametrize(
    "reply",
    [
        "Reedbank Basin",
        "Reedbank Basin.",
        "The correct answer is Reedbank Basin.",
        "The answer is Reedbank Basin.",
        "The testing location was Reedbank Basin.",
        "The answer is Reedbank Basin. Source: paper [1].",
        "The answer is Reedbank Basin (Source: Table 1).",
        "正确答案是Reedbank Basin（来源：表1）。",
        "Reedbank Basin [1].\n## References\n[1] Section 2",
        "Reedbank Basin [2,3].",
        "Reedbank Basin [2, 3].\n### Sources\n[2,3] Table 4",
        "Reedbank Basin.\n### References\n[1] Fig. 2.\n[2] Section 3.2.",
        "Reedbank Basin (Source: Table 1, p. 3).",
        "Reedbank Basin [Source: Section 1.2].",
        "Reedbank Basin.\n**Source:** Fig. 3.",
        "Reedbank Basin.\nSources: Table 1",
        "正确答案为 Reedbank Basin。\n### 参考文献\n[1] 表格一",
    ],
)
def test_plain_affirmative_answers_with_optional_sources(service, cases, reply):
    _check(service, cases["basin"], reply, "correct")


@pytest.mark.parametrize(
    "reply",
    [
        "$17 million.\n## Sources\nTable 1.",
        "$17 million.\n## Sources: Table 1",
        "$17 million.\r\n## Sources\r\nTable 1.",
        "$17 million.\n### References\n[1] Table 1.\n[2] Figure 3.",
        "Operating expenses rose by $17 million (Source: Table 1).",
        "营业费用增加了1700万美元。来源：表1。",
        "17 million USD.\n## 来源\n表1",
        "17 million USD.\nSources: [2,3] Table 4",
    ],
)
def test_numeric_citations_do_not_contribute_values(service, cases, reply):
    _check(service, cases["expense-increase"], reply, "correct")


@pytest.mark.parametrize(
    "tail",
    [
        "## Sources\nCorrection: $77 million.",
        "## Sources: Table 1. The answer is actually $77 million.",
        "## Sources\nTable 1.\nCorrection: Non-operating expenses rose by $17 million.",
        "### References\n[1] Table 1.\nCorrection: Operating expenses fell by $17 million.",
        "### References\n[1] Table 1.\nCorrection: the answer isn't $17 million.",
        "### References\n[1] Table 1.\nCorrection: $17 billion.",
        "### References\n[1] Table 1.\nCorrection: 17 million EUR.",
        "### References\n[1] Table 1.\n[2] The final value is $19 million.",
        "## 来源\n表1\n更正：营业费用下降了1700万美元。",
        "参考文献：表1。更正：非营业费用增加了1700万美元。",
        "(Source: Table 1). Correction: 17 million EUR.",
        "Evidence: [2,3] Fig. 4. False.",
    ],
)
def test_numeric_citations_cannot_hide_competing_claims(service, cases, tail):
    reply = f"17 million USD.\n{tail}"
    saved = _check(service, cases["expense-increase"], reply, "needs_review")
    assert "reference" in saved.answer_judgment.reason


def test_numeric_citations_cannot_supply_a_missing_or_wrong_answer(service, cases):
    case = cases["expense-increase"]
    _check(service, case, "Source: Table 17", "incorrect")
    _check(service, case, "$19 million.\n## Sources\nTable 17", "incorrect")
    _check(service, case, "$19 million.\n## Sources\n$17 million.", "needs_review")
    _check(service, cases["growth-rate"], "25%. Source: Table 3", "correct")
    _check(
        service,
        cases["growth-rate"],
        "25%.\n### Sources\nTable 3. Correction: 25 percentage points.",
        "needs_review",
    )


@pytest.mark.parametrize("value", ["Nottingham", "Oregon", "Norway", "No", "U.S."])
def test_negation_or_alternative_substrings_are_part_of_a_value(value):
    gold = BenchmarkAnswerV2(kind="text", canonical=value)
    assert answers.score_answer(f"The correct answer is {value}.", gold).passed


def test_reopening_a_v17_citation_false_positive_preserves_the_original_judgment(
    service, cases
):
    current = _check(
        service,
        cases["basin"],
        "The answer is Canada.\nSource: Reedbank Basin.",
        "needs_review",
    )
    historical = current.benchmark_case.model_dump(mode="json")
    historical["gold"]["answer"].pop("scoring_question")
    values = dict(current)
    values.pop("case_digest")
    values["benchmark_case"] = BenchmarkCaseV2.model_validate(historical)
    values["answer_judgment"] = ArtifactAnswerJudgment(
        status="observed",
        value="correct",
        reason="unambiguous answer statement matched",
        scorer_version="1.7",
        scorer_digest="sha256:f73df7061b5f5493a625c53030d1ed9736060ced105444003be980d09481081d",
    )
    historical_bytes = RunArtifactCaseV2.build(**values).model_dump_json()
    reopened = RunArtifactCaseV2.model_validate_json(historical_bytes)
    assert reopened.answer_judgment.value == "correct"
    assert reopened.model_dump_json() == historical_bytes
    assert _stats(service, reopened)["pass_rate"] == 1


@pytest.mark.parametrize(
    "key, equivalent, different",
    [
        ("cross", r"\vec{r}\times\vec{F}", r"\vec{r}\cdot\vec{F}"),
        ("dot", r"\vec{r}\cdot\vec{F}", r"\vec{r}\times\vec{F}"),
        ("cross", r"\left(\vec{r} × \vec{F}\right)", r"\left(\vec{r} ⋅ \vec{F}\right)"),
        ("dot", r"(\vec { r }) · (\vec { F })", r"(\vec { r }) × (\vec { F })"),
        ("cross", "r⃗ × F⃗", "r⃗ · F⃗"),
        ("dot", "r⃗ ⋅ F⃗", "r⃗ × F⃗"),
    ],
)
def test_vector_operator_survives_authoring_and_publication(
    service, cases, key, equivalent, different
):
    assert answers.canonical_formula(equivalent) != answers.canonical_formula(different)
    _check(service, cases[key], equivalent, "correct")
    saved = _check(service, cases[key], different, "needs_review")
    assert "operator" in saved.answer_judgment.reason


@pytest.mark.parametrize(
    "label, expression, equivalents",
    [
        ("矩形面积", "A=3×4", ["A=3⋅4", "A=3*4", r"A = 3 \cdot 4"]),
        ("标量乘法", "η=x×y", ["η=x⋅y", r"\eta=x\cdot y"]),
        ("标量乘法", "α=β×γ", ["α=β⋅γ", "α=β*γ", r"\alpha=\beta\cdot\gamma"]),
    ],
)
def test_scalar_equations_survive_authoring_and_publication(
    tmp_path, service, label, expression, equivalents
):
    case = _formula_case(tmp_path, label, expression)
    for reply in equivalents:
        _check(service, case, reply, "correct")


@pytest.mark.parametrize(
    "canonical, reply, question, passed",
    [
        ("a=b*c", r"a = b \cdot c", None, True),
        ("3×4", r"3 \cdot 4", None, True),
        ("3.2×4=A", "3.2⋅4=A", None, True),
        ("η=b*c", r"η=b\cdot c", None, True),
        ("A=3×4", "B=3⋅4", None, False),
        ("α=β×γ", "α=β⋅γ", None, False),
        ("α=β×γ", "α=β⋅γ", "What is the scalar result for these vectors?", False),
        ("α=β×γ", "α=β⋅γ", "写出标量积的公式。", False),
        ("α=β×γ", "α=β⋅γ", "What is the scalar product?", False),
        ("α=β⃗×γ⃗", "α=β⃗⋅γ⃗", "标量乘法", False),
        ("α=β⃗×γ⃗", r"\alpha=\vec{\beta}\cdot\vec{\gamma}", "标量乘法", False),
        ("α=β⃗×γ⃗", r"\alpha=\vec{\beta}\times\vec{\gamma}", None, True),
        ("α=β×γ", r"\alpha=\beta\cdot\Gamma", "标量乘法", False),
        (r"\phi=a*b", r"\varphi=a\times b", "标量乘法", False),
        ("𝐮*𝐯", "𝐮⋅𝐯", None, False),
        (r"\mathbf{u}\times\mathbf{v}", r"\mathbf {u} × \mathbf {v}", None, True),
        ("r×F", "r⋅F", None, False),
        ("r×F", "r⋅F", "What is the product of these scalars?", True),
        ("r*F", "r⋅F", "What is the product of these vectors?", False),
        (r"\mathbf{r}\times\mathbf{F}", r"\mathbf{r}\cdot\mathbf{F}", None, False),
        ("(r⃗×F⃗)×u⃗", "r⃗×(F⃗×u⃗)", None, False),
    ],
)
def test_only_established_scalar_products_share_multiplication_signs(
    canonical, reply, question, passed
):
    gold = BenchmarkAnswerV2(
        kind="formula", canonical=canonical, scoring_question=question
    )
    assert answers.score_answer(reply, gold).passed == passed
