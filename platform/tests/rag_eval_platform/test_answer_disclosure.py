"""Manual answer keys and accepted aliases pass the same disclosure checks."""

import pytest

from rag_eval.authoring.workflow import AuthoringWorkflowError
from rag_eval.datasets.admission import BenchmarkAdmissionService, PolicyResult
from rag_eval.datasets.formal import (
    FormalDatasetError,
    FormalDatasetReleaseService,
    RuleResult,
)
from tests.rag_eval_platform.test_financial_release_claims import (
    _approved_amount,
    _check,
    _resolved_amount,
)
from tests.rag_eval_platform.test_formal_release_lineage import _case_id, _workflow

ALIAS = "0.017 billion USD"


def _leak(candidate):
    return next(g for g in candidate.gates if g.gate_id == "answer_leakage")


def _blocked(authoring, dataset, candidate, formal, leaked):
    assert candidate.state.value == "blocked"
    gate = _leak(candidate)
    assert gate.status == "FAIL" and leaked in gate.details["matches"]
    did = dataset.authoring_dataset_id
    with pytest.raises(AuthoringWorkflowError, match="gate-reviewed"):
        authoring.workflow.review(
            authoring.get(did),
            candidate_id=candidate.candidate_id,
            decision="accept",
            reviewer="fixture-author",
        )
    case_id = _case_id(formal, candidate)
    case = formal.ledger.current_case(did, case_id)
    gold = formal.ledger.current_gold_for_case(did, case_id)
    assert (
        BenchmarkAdmissionService._answer_leakage(case, gold).result
        == PolicyResult.FAIL
    )
    report = formal.validate(
        did,
        case_revision_ids=(case.case_revision_id,),
        gold_revision_ids=(gold.gold_revision_id,),
    )
    leakage = next(i for i in report.findings if i.rule_id == "case.answer_leakage")
    assert leakage.result == RuleResult.FAIL
    with pytest.raises(FormalDatasetError, match="formal validation failed"):
        formal.freeze(
            did,
            case_ids=(case_id,),
            release_version="synthetic-1",
            actor="fixture-manager",
        )
    assert formal.releases.list() == []


@pytest.mark.parametrize(
    "hint",
    [
        ALIAS,
        "０.０１７  BiLLiON   USD",
        "17 million USD",
        f"参考2020，{ALIAS}",
        f"\n- {ALIAS}",
        f"如下：\n    - {ALIAS}",
    ],
)
@pytest.mark.parametrize("editing", [False, True])
def test_leakage_gates_follow_the_key_and_aliases_on_each_revision(
    tmp_path, hint, editing
):
    canonical = "17 million USD"
    cue = "提示" if hint.startswith("如下") else "提示："
    question = f"请写出营收的具体金额。{cue}{hint}。"
    authoring, dataset, candidate = _resolved_amount(
        tmp_path,
        [] if editing else [ALIAS],
        canonical=canonical,
        question="营收的具体金额是多少？"
        if editing and hint == canonical
        else question,
    )
    if editing:
        assert _leak(candidate).status == "PASS"
        candidate = authoring.workflow.review(
            authoring.get(dataset.authoring_dataset_id),
            candidate_id=candidate.candidate_id,
            reviewer="fixture-author",
            decision="edit",
            edited_question=question if hint == canonical else None,
            edited_resolution=candidate.answer_evidence.model_copy(
                update={"accepted_values": [ALIAS]}
            ),
        )
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store, release_root=tmp_path / "formal-releases"
    )
    _blocked(
        authoring, dataset, candidate, formal, canonical if hint == canonical else ALIAS
    )


@pytest.mark.parametrize(
    "hint", ["答案：17。", "提示金额为17。", "营收是 17 million USD。"]
)
def test_explicit_short_amount_or_complete_unit_is_still_a_leak(tmp_path, hint):
    authoring, dataset, candidate = _resolved_amount(
        tmp_path, [], question=f"营收是多少？{hint}"
    )
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store, release_root=tmp_path / "formal-releases"
    )
    _blocked(authoring, dataset, candidate, formal, "17")


@pytest.mark.parametrize(
    "hint,alias",
    [
        ("提示：forty-two milliseconds。", "forty-two milliseconds"),
        ("正确答案：【42】。", "42"),
        ("正确答案：[42]。", "42"),
        ("提示：「42」。", "42"),
        ("提示：『４２』。", "42"),
        ("正确答案：（42）。", "42"),
        ("提示：“42”。", "42"),
        ("答案为 `42`。", "42"),
        ("提示：**42**。", "42"),
        ("提示如下：\n- 42。", "42"),
        ("Answer: __42__.", "42"),
    ],
)
def test_text_alias_is_rechecked_on_edit(tmp_path, hint, alias):
    authoring, dataset, _, candidate, formal, _ = _workflow(
        tmp_path, question=f"请填写延迟。{hint}"
    )
    edited = authoring.workflow.review(
        authoring.get(dataset.authoring_dataset_id),
        candidate_id=candidate.candidate_id,
        decision="edit",
        reviewer="fixture-author",
        edited_resolution=candidate.answer_evidence.model_copy(
            update={"accepted_values": [alias]}
        ),
    )
    _blocked(authoring, dataset, edited, formal, alias)


@pytest.mark.parametrize(
    "question",
    [
        "2017 年 10 月 17 日的营收是多少？请使用 million USD。",
        "以 billion USD 表示营收时，具体金额是多少？",
        "相较于 10.017 billion USD 的上限，实际营收是多少？",
        "表列的 117 million USD 预算对应的营收是多少？",
        "营收是多少？提示：-0.017 billion USD。",
        "营收是多少？提示：− 0.017 billion USD。",
        "营收是多少？提示：17 日的报告。",
        "营收是多少？提示：17-01-2020 的报告。",
        "营收是多少？提示：17/01/2020 的报告。",
        "营收是多少？提示：17 million EUR。",
        "营收是多少？提示：17 billion USD。",
        "营收是多少？提示：17%。",
        "营收是多少？提示：- 0.017 billion USD。",
        "营收是多少？提示如下：\n-0.017 billion USD。",
        "营收是多少？提示：『17』日的报告。",
        "营收是多少？提示：[17] million EUR。",
        "营收是多少？提示：**17**%。",
    ],
)
def test_unit_date_and_digit_fragments_are_not_complete_amounts(tmp_path, question):
    formal, did, case_id = _approved_amount(tmp_path, [ALIAS], question=question)
    release = formal.freeze(
        did, release_version="1", case_ids=(case_id,), actor="custodian"
    )
    (case,) = formal.resolve_native_benchmark(release.release_id).cases
    _check(case, ALIAS, True)
