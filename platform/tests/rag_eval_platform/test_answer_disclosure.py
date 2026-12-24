"""Manual answer keys and accepted aliases pass the same disclosure checks."""

from unittest.mock import Mock, patch

import pytest

from rag_eval.authoring.models import DiscoveryMethod
from rag_eval.authoring.service import AuthoringService
from rag_eval.authoring.workflow import AuthoringWorkflowError, CandidateConflictError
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
from tests.rag_eval_platform.test_formal_release_lineage import (
    _approve,
    _case_id,
    _workflow,
)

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


def _check_stale_gate(authoring, dataset, candidate):
    workflow = authoring.workflow
    did = dataset.authoring_dataset_id
    cid = candidate.candidate_id
    original = authoring.store.candidate_path(did, cid)
    before = original.read_bytes()
    (old,) = workflow.list_quality_assessments(dataset)
    assert workflow.quality_assessment_is_stale(dataset, old)
    refresh = workflow.refresh_structural_quality_assessment
    assessment = refresh(authoring.get(did), candidate_id=cid)
    assert assessment.assessment_result == "FAIL"
    assert any("answer_leakage" in item.reason for item in assessment.findings)
    assert refresh(authoring.get(did), candidate_id=cid) == assessment
    with patch.object(workflow, "_configured_proposal_provider") as provider:
        with pytest.raises(AuthoringWorkflowError, match="structurally blocked"):
            workflow.assess_candidate_semantically(authoring.get(did), candidate_id=cid)
        provider.assert_not_called()
    with pytest.raises(AuthoringWorkflowError, match="answer_leakage"):
        _approve(authoring, dataset, candidate)
    assert original.read_bytes() == before
    assert workflow.list_quality_assessments(dataset) == [old, assessment]
    assert workflow.list_approved(dataset) == []
    assert workflow.list_reviews(dataset) == []
    assert workflow.ledger.list_reviews(did) == []


@pytest.mark.parametrize("hint", [f"提示：{ALIAS}。", ""], ids=["leak", "clean"])
def test_approval_rechecks_an_existing_candidate_against_current_policy(tmp_path, hint):
    question = "请写出营收的具体金额。"
    # Reopen a candidate whose original gate did not inspect accepted aliases.
    with patch("rag_eval.authoring.workflow.disclosed_answers", return_value=[]):
        _, dataset, candidate = _resolved_amount(
            tmp_path, [ALIAS], question=question + hint, canonical="17 million USD"
        )
    did = dataset.authoring_dataset_id
    authoring = AuthoringService(tmp_path / "authoring")
    candidate = authoring.workflow.get_candidate(
        authoring.get(did), candidate.candidate_id
    )
    assert candidate.state.value == "review_required"
    assert _leak(candidate).status == "PASS"
    formal = FormalDatasetReleaseService(
        authoring_store=authoring.store, release_root=tmp_path / "formal-releases"
    )
    case_id = _case_id(formal, candidate)
    if hint:
        _check_stale_gate(authoring, dataset, candidate)
        with pytest.raises(FormalDatasetError, match="formal validation failed"):
            formal.freeze(
                did, release_version="1", case_ids=(case_id,), actor="custodian"
            )
        assert formal.releases.list() == []
        edited = authoring.workflow.review(
            authoring.get(did),
            candidate_id=candidate.candidate_id,
            reviewer="fixture-author",
            decision="edit",
            edited_question=question,
        )
        assert edited.version == candidate.version + 1
        assert _leak(edited).status == "PASS"
        candidate = edited
    _approve(authoring, dataset, candidate)
    release = formal.freeze(
        did, release_version="1", case_ids=(case_id,), actor="custodian"
    )
    (case,) = formal.resolve_native_benchmark(release.release_id).cases
    assert case.question == question
    _check(case, ALIAS, True)


def _semantic_peer_ids(workflow, dataset, candidate):
    provider = Mock()
    provider.propose.side_effect = RuntimeError("captured proposal")
    with (
        patch.object(
            workflow,
            "_configured_proposal_provider",
            return_value=(provider, DiscoveryMethod.OLLAMA.value),
        ),
        pytest.raises(RuntimeError, match="captured proposal"),
    ):
        workflow.assess_candidate_semantically(
            dataset, candidate_id=candidate.candidate_id
        )
    source = provider.propose.call_args.kwargs["source"][0]
    return [row["candidate_id"] for row in source["duplicate_candidates"]]


@pytest.mark.parametrize("edited", ["case", "gold"])
def test_approval_rejects_divergent_formal_payload(tmp_path, edited):
    question = "请写出营收的具体金额。"
    hint = f"提示：{ALIAS}。"
    authoring, dataset, candidate = _resolved_amount(
        tmp_path,
        [ALIAS] if edited == "case" else [],
        question=question if edited == "case" else question + hint,
        canonical="17 million USD",
    )
    assert candidate.state.value == "review_required"
    did = dataset.authoring_dataset_id
    ledger = authoring.workflow.ledger
    case_id = ledger.case_id_for_candidate(candidate.candidate_id)
    revision = {"actor": "fixture-author", "reason": "independent formal revision"}
    if edited == "case":
        draft = ledger.current_case(did, case_id).draft
        ledger.revise_case(
            dataset,
            case_id=case_id,
            draft=draft.model_copy(update={"question": question + hint}),
            **revision,
        )
        ledger.propose_case(dataset, case_id=case_id, **revision)
    else:
        workflow = authoring.workflow
        draft_question = workflow.create_question(
            authoring.get(did),
            target_id=candidate.target_id,
            question="财报所列的实际营收规模为多少？",
        )
        other = workflow.resolve_answer_evidence(
            authoring.get(did),
            candidate_id=draft_question.candidate_id,
            resolution=candidate.answer_evidence,
        )
        assert _semantic_peer_ids(workflow, authoring.get(did), other) == [
            candidate.candidate_id
        ]
        gold = ledger.current_gold_for_case(did, case_id)
        answer = gold.payload.answer.model_copy(update={"accepted_values": (ALIAS,)})
        ledger.revise_gold(
            dataset,
            gold_id=gold.gold_id,
            payload=gold.payload.model_copy(update={"answer": answer}),
            **revision,
        )
        ledger.propose_gold(dataset, gold_id=gold.gold_id, **revision)
        assert _semantic_peer_ids(workflow, authoring.get(did), other) == []
    with pytest.raises(CandidateConflictError, match="current Case or Gold"):
        _approve(authoring, dataset, candidate)
    assert ledger.list_reviews(did) == []
    assert authoring.workflow.list_approved(dataset) == []
