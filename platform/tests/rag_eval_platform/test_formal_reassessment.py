"""Independent ledger edits require a fresh review of the exact approved pair."""

from unittest.mock import patch

import pytest

from rag_eval.authoring import workflow as workflow_module
from rag_eval.authoring.ledger import ReviewDecision, TargetKind
from rag_eval.authoring.workflow import AuthoringWorkflowError, CandidateConflictError
from rag_eval.datasets.formal import FormalDatasetError
from tests.rag_eval_platform.test_authoring import verified_quality_decision
from tests.rag_eval_platform.test_financial_release_claims import _check
from tests.rag_eval_platform.test_formal_release_lineage import (
    _approve,
    _case_id,
    _workflow,
)

ALIAS = "四十二毫秒"
AUTHOR = "formal-author"
REVIEWER = "formal-reviewer"


def _approve_proposal(ledger, dataset, kind, revision_id):
    ledger.record_review(
        dataset.authoring_dataset_id,
        target_kind=kind,
        reviewed_revision_id=revision_id,
        reviewer=REVIEWER,
        decision=ReviewDecision.APPROVE,
    )
    reviewed = ledger.mark_reviewed(
        dataset,
        target_kind=kind,
        revision_id=revision_id,
        actor=AUTHOR,
        reason="complete independent review",
    )
    return ledger.approve(
        dataset,
        target_kind=kind,
        revision_id=reviewed.case_revision_id
        if kind == TargetKind.CASE
        else reviewed.gold_revision_id,
        approver=REVIEWER,
        reason="approve reviewed content",
    )


def _revised_pair(ledger, dataset, case_id, change, hint, assess):
    case = ledger.current_case(dataset.authoring_dataset_id, case_id)
    gold = ledger.current_gold_for_case(dataset.authoring_dataset_id, case_id)
    revision = {"actor": AUTHOR, "reason": "update the formal benchmark"}
    if change == "case":
        question = "表格中的延迟是多少？" + hint
        ledger.revise_case(
            dataset,
            case_id=case_id,
            draft=case.draft.model_copy(update={"question": question}),
            **revision,
        )
        proposed = ledger.propose_case(dataset, case_id=case_id, **revision)
        case = _approve_proposal(
            ledger, dataset, TargetKind.CASE, proposed.case_revision_id
        )
        # The old Gold is still bound to the prior Case.
        with pytest.raises(CandidateConflictError):
            assess()

    answer = gold.payload.answer.model_copy(update={"accepted_values": (ALIAS,)})
    changes = dict(
        revision,
        gold_id=gold.gold_id,
        case_revision=case,
        payload=gold.payload.model_copy(update={"answer": answer}),
    )
    if change == "successor":
        revised = ledger.supersede_gold(
            dataset, successor_gold_id="gold-successor", origin=gold.origin, **changes
        )
    else:
        revised = ledger.revise_gold(dataset, **changes)
    proposal = ledger.propose_gold(dataset, gold_id=revised.gold_id, **revision)
    with pytest.raises(CandidateConflictError):
        assess()
    approved = _approve_proposal(
        ledger, dataset, TargetKind.GOLD, proposal.gold_revision_id
    )
    return case, approved


@pytest.mark.parametrize("leak", [False, True], ids=["clean", "leak"])
@pytest.mark.parametrize("change", ["gold", "case", "successor"])
def test_reassess_approved_revision(tmp_path, change, leak):
    hint = f"提示：{ALIAS}。" if leak else ""
    question = "请写出延迟的具体数值。" + (hint if change != "case" else "")
    authoring, dataset, _, candidate, formal, _ = _workflow(tmp_path, question=question)
    _approve(authoring, dataset, candidate)
    did = dataset.authoring_dataset_id
    cid = candidate.candidate_id
    workflow = authoring.workflow
    ledger = formal.ledger
    case_id = _case_id(formal, candidate)
    parent = None
    if change == "successor":
        parent = formal.freeze(
            did, release_version="1", case_ids=(case_id,), actor="custodian"
        )
    before = formal.releases.list()
    original = workflow.get_candidate(authoring.get(did), cid)
    history = workflow.list_quality_assessments(dataset)
    assert any(row.human_release_eligible for row in history)

    def assess(reviewer=REVIEWER):
        return workflow.record_human_quality_assessment(
            authoring.get(did),
            candidate_id=cid,
            reviewer=reviewer,
            decision=verified_quality_decision(authoring, dataset, cid),
        )

    def freeze():
        return formal.freeze(
            did,
            release_version="2",
            case_ids=(case_id,),
            actor="custodian",
            parent_release_id=parent.release_id if parent else None,
        )

    case, approved = _revised_pair(ledger, dataset, case_id, change, hint, assess)
    assert all(workflow.quality_assessment_is_stale(dataset, row) for row in history)
    with patch.object(workflow, "_configured_proposal_provider") as provider:
        with pytest.raises(CandidateConflictError):
            workflow.assess_candidate_semantically(authoring.get(did), candidate_id=cid)
        provider.assert_not_called()
    report = formal.validate(
        did,
        case_revision_ids=(case.case_revision_id,),
        gold_revision_ids=(approved.gold_revision_id,),
        require_quality_admission=True,
    )
    findings = {row.rule_id: row.result for row in report.findings}
    assert findings["case_gold.semantic_admission"] == "FAIL"
    assert findings["case.answer_leakage"] == ("FAIL" if leak else "PASS")
    with pytest.raises(FormalDatasetError, match="formal validation failed"):
        freeze()
    assert workflow.get_candidate(authoring.get(did), cid) == original
    assert workflow.list_quality_assessments(dataset) == history

    if leak:
        with pytest.raises(AuthoringWorkflowError, match="answer_leakage"):
            assess()
        assert workflow.list_quality_assessments(dataset) == history
        with pytest.raises(FormalDatasetError, match="formal validation failed"):
            freeze()
        assert formal.releases.list() == before
        if parent:
            assert formal.rebuild(parent.release_id).reproducible
        return

    with pytest.raises(AuthoringWorkflowError, match="author cannot approve"):
        assess(f" {AUTHOR} ")
    assessment = assess()
    assert assessment.human_release_eligible
    assert assessment.binding.case_revision_id == case.case_revision_id
    assert assessment.binding.gold_revision_id == approved.gold_revision_id
    assert not workflow.quality_assessment_is_stale(dataset, assessment)
    assert workflow.list_quality_assessments(dataset) == [*history, assessment]
    ledger.record_review(
        did,
        target_kind=TargetKind.GOLD,
        reviewed_revision_id=approved.gold_revision_id,
        reviewer=REVIEWER,
        decision=ReviewDecision.APPROVE,
        quality_decision=assessment,
    )
    (published,) = formal.resolve_native_benchmark(freeze().release_id).cases
    assert published.question == case.draft.question
    assert published.gold.answer.accepted_values == (ALIAS,)
    _check(published, ALIAS, True)
    if parent:
        assert formal.rebuild(parent.release_id).reproducible
        (previous,) = formal.resolve_native_benchmark(parent.release_id).cases
        assert previous.gold.answer.accepted_values == ()


def test_refresh_rebinds_obsolete_alternative_ids(tmp_path):
    stable_id = workflow_module._stable_id

    def outdated(prefix, payload):
        key = stable_id(prefix, payload)
        return "previous-" + key if prefix == "alternative" else key

    with patch.object(workflow_module, "_stable_id", outdated):
        authoring, dataset, _, candidate, _, _ = _workflow(tmp_path)
    workflow = authoring.workflow
    cid = candidate.candidate_id
    (old,) = workflow.list_quality_assessments(dataset)
    current = workflow.discover_alternative_evidence(dataset, candidate_id=cid)
    assert current and current != old.alternative_candidates
    assert workflow.quality_assessment_is_stale(dataset, old)
    refresh = workflow.refresh_structural_quality_assessment
    updated = refresh(dataset, candidate_id=cid)
    assert updated.alternative_candidates == current
    assert not workflow.quality_assessment_is_stale(dataset, updated)
    assert refresh(dataset, candidate_id=cid) == updated
    assert workflow.list_quality_assessments(dataset) == [old, updated]
    _approve(authoring, dataset, candidate)
