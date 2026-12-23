"""An input difference alone does not establish an executed treatment."""

import pytest

from rag_eval.comparison import validate_artifact_comparison_v2
from rag_eval.contracts.native import IngestionReceiptV2
from rag_eval.contracts.run import ComparisonTier
from rag_eval.execution import adapter_field_digests
from rag_eval.managed.qualification import strict_pair
from rag_eval.managed.research import measured_fields
from rag_eval.runs.plans import digest_json
from tests.rag_eval_platform import test_managed_qualification as managed
from tests.rag_eval_platform.test_comparison import (
    _policy_pair,
    _run,
    _runs,
    _strict_spec,
    _summary,
)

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


def _rebuild_mount(summary, **effective):
    raw = summary["ingestion_receipts"][0]
    assert raw["details"]["preparation_mode"] == "snapshot_mount"
    receipt = IngestionReceiptV2.build(
        **{
            key: raw[key]
            for key in (
                "document_id",
                "source_sha256",
                "index_fingerprint",
                "index_artifact_digest",
                "ingested_documents",
            )
        },
        details={**raw["details"], **effective},
    )
    summary["ingestion_receipts"][0] = receipt.model_dump(mode="json")
    return receipt


@pytest.mark.parametrize(
    ("key", "observed", "conflict"),
    [(CONTEXT, POLICIES[1], "native"), (TOKENS, 1024, 512)],
)
def test_mounted_receipt_must_agree_with_its_own_arm(tmp_path, key, observed, conflict):
    runs, summaries, spec = _policy_pair(tmp_path, factor=key)
    for value in (observed, conflict):
        _rebuild_mount(summaries["run-2"], **{key: value})
        decision = validate_artifact_comparison_v2(
            runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
        )
        if value == observed:
            assert decision.may_declare_winner, decision.reasons
        else:
            _assert_blocked(decision, key, "run-2")
            assert any(
                "receipt" in reason and "round 1" in reason
                for reason in decision.reasons
            )


@pytest.mark.parametrize("key", [CONTEXT, "query_mode"])
def test_managed_pair_rejects_conflicting_receipt_with_valid_digests(
    tmp_path, monkeypatch, make_arm, key
):
    arms = {managed.A: make_arm("A"), managed.B: make_arm("B")}
    service, manifests = managed._history(tmp_path, monkeypatch, arms)
    summary = service.run_history.artifact_comparison_summary(managed.B)
    for value, allowed in [
        (arms[managed.B].experiment.adapter_config[key], True),
        ("native" if key == CONTEXT else "hybrid", False),
    ]:
        manifests[managed.B].ingestion_receipts[0] = _rebuild_mount(
            summary, **{key: value}
        )
        assert (
            strict_pair(service, managed.A, managed.B, analysis=managed.ANALYSIS)
            is allowed
        )


@pytest.mark.parametrize(
    ("key", "levels"),
    [
        ("max_entity_tokens", (512, 1024)),
        ("max_relation_tokens", (512, 1024)),
        ("max_context_tokens", (1024, 2048)),
        ("query_mode", ("mix", "hybrid")),
        ("enable_rerank", (False, True)),
    ],
)
@pytest.mark.parametrize("condition", ["executed", "ignored", "omitted", "constant"])
def test_every_adapter_treatment_needs_a_verified_change(
    tmp_path, key, levels, condition
):
    runs, summaries, spec = _policy_pair(tmp_path)
    spec = spec.model_copy(
        update={"treatment_factors": ["adapter.context_policy", f"adapter.{key}"]}
    )
    for i, run in enumerate(runs):
        requested = {
            CONTEXT: POLICIES[i],
            key: levels[0] if condition == "constant" else levels[i],
        }
        runs[i] = _run(
            run.plan, run.run_id, run.record.experiment_id, spec, adapter=requested
        )
        effective = dict(requested)
        if condition == "ignored":
            effective[key] = levels[0]
        elif condition == "omitted" and i:
            del effective[key]
        summaries[run.run_id]["adapter_field_digests"] = adapter_field_digests(
            requested, effective
        )
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    if condition == "executed":
        assert decision.may_declare_winner, decision.reasons
    elif condition == "constant":
        assert not decision.compatible and not decision.may_declare_winner
        assert f"no verified contrast for adapter.{key}" in decision.reasons
    else:
        _assert_blocked(decision, key, "run-2")


def test_implicit_and_normalized_receipt_controls_must_match_effective_values(tmp_path):
    runs, summaries, spec = _policy_pair(tmp_path)
    controls = {
        "query_mode": "mix",
        "max_entity_tokens": None,
        "max_context_tokens": 2048,
        "ingestion_policy": {"kg_extraction": True},
    }
    for i, run in enumerate(runs):
        requested = {CONTEXT: POLICIES[i], "max_context_tokens": "2048"}
        runs[i] = _run(
            run.plan, run.run_id, run.record.experiment_id, spec, adapter=requested
        )
        effective = {CONTEXT: POLICIES[i], **controls}
        summaries[run.run_id]["adapter_field_digests"] = adapter_field_digests(
            requested, effective
        )
    _rebuild_mount(summaries["run-2"], **controls)
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert decision.may_declare_winner, decision.reasons
    _rebuild_mount(summaries["run-2"], max_context_tokens=1024)
    _assert_blocked(
        validate_artifact_comparison_v2(
            runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
        ),
        "max_context_tokens",
        "run-2",
    )


@pytest.mark.parametrize("defect", [None, "ignored", "second-round"])
def test_query_mode_as_sole_treatment_checks_every_round(tmp_path, defect):
    spec = _strict_spec().model_copy(
        update={"treatment_factors": ["adapter.query_mode"]}
    )
    runs = _runs(tmp_path, spec)
    summaries = {}
    for i, run in enumerate(runs):
        mode = ("mix", "hybrid")[i]
        requested = {"query_mode": mode}
        plan = run.plan.model_copy(update={"repetitions": 2})
        runs[i] = _run(
            plan, run.run_id, run.record.experiment_id, spec, adapter=requested
        )
        effective = "mix" if defect == "ignored" else mode
        receipts = []
        for number in (1, 2):
            reported = "mix" if defect == "second-round" and number == 2 else effective
            receipt = IngestionReceiptV2.build(
                document_id=plan.original_document.document_id,
                source_sha256=plan.original_document.source_sha256,
                index_fingerprint=f"{run.run_id}-{number}",
                details={"query_mode": reported, "source_round": number},
            )
            receipts.append(receipt.model_dump(mode="json"))
        summaries[run.run_id] = {
            **_summary(runs[i]),
            "ingestion_receipts": receipts,
            "adapter_field_digests": adapter_field_digests(
                requested, {"query_mode": effective}
            ),
        }
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    if defect is None:
        assert decision.may_declare_winner, decision.reasons
    else:
        _assert_blocked(decision, "query_mode", "run-2")
        if defect == "second-round":
            assert any("round 2" in reason for reason in decision.reasons)
