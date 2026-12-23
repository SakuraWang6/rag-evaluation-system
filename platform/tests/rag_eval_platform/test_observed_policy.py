"""An input difference alone does not establish an executed treatment."""

import pytest

from rag_eval.comparison import validate_artifact_comparison_v2
from rag_eval.contracts.run import ComparisonTier
from rag_eval.execution import adapter_field_digests
from rag_eval.managed.qualification import strict_pair
from rag_eval.managed.research import measured_fields
from rag_eval.runs.plans import digest_json
from tests.rag_eval_platform import test_managed_qualification as managed
from tests.rag_eval_platform.test_comparison import _policy_pair, _run

CONTEXT = "context_policy"
TOKENS = "protected_text_tokens"
POLICIES = ("native", "protected_text_kg")
make_arm = managed.make_arm


def _compare(
    tmp_path, field, observed, *, omit_request=False, wrong_policy=False, treatment=None
):
    runs, summaries, spec = _policy_pair(tmp_path, factor=field)
    if treatment is not None:
        spec = spec.model_copy(update={"treatment_factors": [treatment]})
    expected = POLICIES if field == CONTEXT else (512, 1024)
    for i, run in enumerate(runs):
        requested = {"query_mode": "mix"}
        if field == TOKENS:
            requested[CONTEXT] = "protected_text_kg"
        if not (omit_request and i == 0):
            requested[field] = expected[i]
        runs[i] = _run(
            run.plan, run.run_id, run.record.experiment_id, spec, adapter=requested
        )
        effective = {"query_mode": "mix"}
        if field == TOKENS:
            effective[CONTEXT] = "native" if wrong_policy else "protected_text_kg"
        if observed[i] is not None:
            effective[field] = observed[i]
        summaries[run.run_id]["adapter_field_digests"] = adapter_field_digests(
            requested, effective
        )
    return validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )


def _assert_blocked(decision, field, run_id):
    assert not decision.compatible and not decision.may_declare_winner
    assert not any(metric.winner_eligible for metric in decision.metric_decisions)
    assert any(field in reason and run_id in reason for reason in decision.reasons), (
        decision.reasons
    )


@pytest.mark.parametrize(
    ("field", "expected"), [(CONTEXT, POLICIES), (TOKENS, (512, 1024))]
)
def test_strict_treatment_requires_an_observation_per_arm(tmp_path, field, expected):
    decision = _compare(tmp_path, field, expected)
    assert decision.compatible and decision.may_declare_winner, decision.reasons


@pytest.mark.parametrize(
    ("field", "observations", "bad_run"),
    [
        pytest.param(CONTEXT, ("native", "native"), "run-2", id="same"),
        pytest.param(CONTEXT, (None, None), "run-1", id="requested-only"),
        pytest.param(CONTEXT, POLICIES[::-1], "run-1", id="swapped"),
        pytest.param(CONTEXT, (None, POLICIES[1]), "run-1", id="missing-A"),
        pytest.param(CONTEXT, ("native", None), "run-2", id="missing-B"),
        pytest.param(TOKENS, (512, 512), "run-2", id="same-budget"),
        pytest.param(TOKENS, (None, None), "run-2", id="unreported-budget"),
        pytest.param(TOKENS, (1024, 512), "run-1", id="swapped-budgets"),
        pytest.param(TOKENS, (512, None), "run-2", id="missing-budget"),
        pytest.param(TOKENS, (512, 800), "run-2", id="different-but-wrong-budget"),
    ],
)
def test_strict_treatment_rejects_fresh_digests_for_wrong_observations(
    tmp_path, field, observations, bad_run
):
    _assert_blocked(_compare(tmp_path, field, observations), field, bad_run)


def test_observed_default_cannot_replace_a_missing_preregistered_policy(tmp_path):
    decision = _compare(tmp_path, CONTEXT, POLICIES, omit_request=True)
    _assert_blocked(decision, CONTEXT, "run-1")


def test_confirmed_budgets_cannot_mask_a_different_executed_policy(tmp_path):
    decision = _compare(tmp_path, TOKENS, (512, 1024), wrong_policy=True)
    _assert_blocked(decision, CONTEXT, "run-1")


@pytest.mark.parametrize("treatment", ["adapter", "adapter.configuration_digest"])
def test_whole_adapter_treatment_cannot_hide_an_ignored_policy(tmp_path, treatment):
    decision = _compare(tmp_path, CONTEXT, ("native", "native"), treatment=treatment)
    _assert_blocked(decision, CONTEXT, "run-2")
    assert (
        "undeclared treatment/config drift: adapter.context_policy" in decision.reasons
    )


@pytest.mark.parametrize("evidence", ["absent", "unbound", "effective-only"])
def test_old_or_unbound_artifact_evidence_never_proves_a_treatment(tmp_path, evidence):
    runs, summaries, spec = _policy_pair(tmp_path)
    summary = summaries["run-2"]
    if evidence == "absent":
        summary.pop("adapter_field_digests")
    else:
        value = POLICIES[1]
        summary["adapter_field_digests"][CONTEXT] = digest_json(
            value if evidence == "unbound" else {"effective": value}
        )
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    _assert_blocked(decision, CONTEXT, "run-2")


@pytest.mark.parametrize(
    "observed",
    [("native", "native"), POLICIES[::-1], (None, None), ("native", None)],
    ids=["same", "swapped", "missing-both", "missing-B"],
)
def test_managed_pair_checks_recomputed_policy_evidence(
    tmp_path, monkeypatch, make_arm, observed
):
    arms = {managed.A: make_arm("A"), managed.B: make_arm("B")}
    service, manifests = managed._history(tmp_path, monkeypatch, arms)
    assert strict_pair(service, managed.A, managed.B, analysis=managed.ANALYSIS)
    for (run_id, arm), policy in zip(arms.items(), observed, strict=True):
        effective = measured_fields(arm.experiment)
        if policy is None:
            effective.pop(CONTEXT)
        else:
            effective[CONTEXT] = policy
        # The manifest and its comparison summary share this mapping.
        manifests[run_id].adapter_field_digests.update(
            adapter_field_digests(arm.experiment.adapter_config, effective)
        )
    assert not strict_pair(service, managed.A, managed.B, analysis=managed.ANALYSIS)
