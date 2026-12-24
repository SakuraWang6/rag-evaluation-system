"""Strict comparisons need a real treatment and stable typed execution evidence."""

import pytest
from rag_eval_closed_book_adapter.adapter import DEFAULT_INSTRUCTIONS

from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.artifact_contract import artifact_digest
from rag_eval.comparison import validate_artifact_comparison_v2
from rag_eval.contracts.native import (
    NativeQueryV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import ObservationCompleteness
from rag_eval.contracts.run import ComparisonTier
from rag_eval.execution import adapter_field_digests, validate_prepared_v2
from rag_eval.runs.plans import digest_json
from rag_eval.worker.main import load_factory
from tests.rag_eval_platform.native_worker_fixtures import stage_native_worker_input
from tests.rag_eval_platform.test_comparison import (
    MODEL_LOCK,
    _run,
    _runs,
    _strict_spec,
    _strict_summary,
    _summary,
)
from tests.rag_eval_platform.test_run_artifact_v2 import (
    _observed_fixture,
    _prepared_fixture,
)


def _builtin(plan, name):
    profile = SystemProfileRegistry().latest(name)
    return plan.system.model_copy(
        update={
            "system_id": profile.system_id,
            "adapter_id": profile.adapter_id,
            "adapter_factory": profile.adapter_factory,
            "worker_profile_id": profile.profile_id,
            "worker_profile_version": profile.profile_version,
            "worker_profile_kind": "product_profile",
        }
    )


def _compare(tmp_path, field, left, right, *, builtin=None, controls=None):
    spec = _strict_spec().model_copy(update={"treatment_factors": [f"adapter.{field}"]})
    runs = _runs(tmp_path, spec)
    summaries = {}
    for i, value in enumerate((left, right)):
        run = runs[i]
        config = {**(controls or {}), field: value}
        plan = run.plan
        if builtin:
            plan = plan.model_copy(update={"system": _builtin(plan, builtin)})
        runs[i] = _run(plan, run.run_id, run.record.experiment_id, spec, adapter=config)
        summaries[run.run_id] = {
            **_strict_summary(runs[i]),
            "adapter_field_digests": adapter_field_digests(config, config),
        }
    return validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )


@pytest.mark.parametrize(
    ("field", "left", "right"),
    [
        pytest.param("temperature", 0.0, -0.0, id="signed-zero"),
        pytest.param("temperature", 0, 0.0, id="int-float"),
        pytest.param(
            "sampling",
            {"weights": [1.0, 2.0]},
            {"weights": (1.0, 2.0)},
            id="identical-wire-array",
        ),
        pytest.param(
            "sampling",
            {"stages": [{"weight": 1}]},
            {"stages": [{"weight": 1.0}]},
            id="nested-number",
        ),
        pytest.param("enable_rerank", False, 0, id="false-zero"),
        pytest.param("enable_rerank", True, 1, id="true-one"),
        pytest.param("enable_rerank", 0, 1, id="integer-flags"),
        pytest.param("display_name", "first", "second", id="display-metadata"),
        pytest.param("nonexistent", "A", "B", id="echoed-unknown-field"),
        pytest.param("generation", {"other": 1}, {"other": 2}, id="unknown-generation"),
    ],
)
def test_spelling_or_invalid_flags_cannot_establish_treatment(
    tmp_path, field, left, right
):
    decision = _compare(tmp_path, field, left, right)
    assert not decision.compatible and not decision.may_declare_winner
    assert decision.reasons
    assert not any(metric.winner_eligible for metric in decision.metric_decisions)


@pytest.mark.parametrize(
    ("field", "left", "right"),
    [
        pytest.param("temperature", 0.01, 0.1, id="fraction"),
        pytest.param("enable_rerank", False, True, id="bool"),
        pytest.param(
            "sampling",
            {"stages": [{"weight": 1}]},
            {"stages": [{"weight": 2}]},
            id="nested-number",
        ),
    ],
)
def test_observed_contrasts_remain_eligible(tmp_path, field, left, right):
    decision = _compare(tmp_path, field, left, right)
    assert decision.compatible and decision.may_declare_winner, decision.reasons


@pytest.mark.parametrize(
    ("field", "left", "right", "controls", "eligible"),
    [
        ("exact_id_types", ["fact"], ["FACT"], {}, False),
        ("exact_id_types", ["FACT", "EQ"], ["eq", "FACT", "EQ"], {}, False),
        ("exact_id_types", ["FACT"], ["EQ"], {}, True),
        ("max_entity_tokens", 100, 200, {"query_mode": "naive"}, False),
        ("max_entity_tokens", 100, 200, {"query_mode": "mix"}, True),
        (
            "profile",
            "legacy",
            "structured",
            {
                "ranking_strategy": "none",
                "exact_id_types": [],
                "table_preceding_context": False,
                "entity_extraction_instruction_profile": "legacy",
            },
            False,
        ),
    ],
    ids=["case", "order", "different-id", "naive-budget", "graph-budget", "profile"],
)
def test_lightrag_treatment_requires_a_changed_native_setting(
    tmp_path, field, left, right, controls, eligible
):
    decision = _compare(
        tmp_path, field, left, right, builtin="lightrag", controls=controls
    )
    assert decision.compatible == decision.may_declare_winner == eligible, (
        decision.reasons
    )


@pytest.mark.parametrize(
    ("binding", "gateway", "eligible"),
    [("openai", False, False), ("ollama", False, True), ("openai", True, True)],
)
def test_lightrag_sampling_must_reach_the_query_model(
    tmp_path, binding, gateway, eligible
):
    spec = _strict_spec().model_copy(
        update={"treatment_factors": ["adapter.generation"]}
    )
    runs = _runs(tmp_path, spec)
    summaries = {}
    for i, run in enumerate(runs):
        query = run.plan.query_config.model_copy(
            update={"generate_answer": True, "generation_options": {}}
        )
        plan = run.plan.model_copy(
            update={"query_config": query, "system": _builtin(run.plan, "lightrag")}
        )
        config = {
            "model": {"llm_binding": "openai", "query_llm_binding": binding},
            "generation": {"temperature": 0.8 * i, "seed": 17},
        }
        effective = {**config, "model_transport": "gateway"} if gateway else config
        runs[i] = _run(plan, run.run_id, run.record.experiment_id, spec, adapter=config)
        summaries[run.run_id] = {
            **_strict_summary(runs[i]),
            "adapter_field_digests": adapter_field_digests(config, effective),
        }
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert decision.compatible == decision.may_declare_winner == eligible, (
        decision.reasons
    )


def test_plan_rechecks_typed_query_options_after_rebinding_experiment_digest(tmp_path):
    spec = _strict_spec()
    template = _runs(tmp_path, spec)[0]
    query = template.plan.query_config.model_copy(
        update={"generation_options": {"seed": 1}}
    )
    run = _run(
        template.plan.model_copy(update={"query_config": query}),
        template.run_id,
        template.record.experiment_id,
        spec,
    )
    assert run.plan.matches_experiment(run.experiment)
    options = {**run.experiment.query_config, "generation_options": {"seed": True}}
    altered = run.experiment.model_copy(update={"query_config": options})
    rebound = run.plan.model_copy(
        update={"experiment_digest": artifact_digest(altered)}
    )
    assert rebound.experiment_digest != run.plan.experiment_digest
    assert not rebound.matches_experiment(altered)


@pytest.mark.parametrize(
    ("field", "first", "last"),
    [
        pytest.param("enable_rerank", False, 0, id="false-zero"),
        pytest.param("enable_rerank", 1, True, id="one-true"),
        pytest.param(
            "sampling",
            {"stages": [{"enabled": True}]},
            {"stages": [{"enabled": 1}]},
            id="nested-flag",
        ),
    ],
)
def test_prepare_cannot_erase_earlier_type_drift(tmp_path, field, first, last):
    experiment = _runs(tmp_path)[0].experiment.model_copy(update={"repetitions": 2})
    fixture = _prepared_fixture(_observed_fixture()[3])

    def prepared(value):
        return PreparedSystemV2.build(
            effective_config={
                field: value,
                "model_artifacts": MODEL_LOCK.model_dump(mode="json")["models"],
            },
            source_identity=fixture.source_identity,
            runtime_profile=fixture.runtime_profile,
            observation_profile=fixture.observation_profile,
            ingestion_receipt=fixture.ingestion_receipt,
        )

    first_round = prepared(first)
    previous = {"adapter": first_round.effective_config}
    validate_prepared_v2(first_round, experiment, None)
    validate_prepared_v2(prepared(first), experiment, previous)
    with pytest.raises(ValueError):
        validate_prepared_v2(prepared(last), experiment, previous)


@pytest.mark.parametrize("builtin", ["lightrag", "rag-anything", "hybrid-rag"])
@pytest.mark.parametrize(
    ("field", "left", "right"),
    [
        ("retrieval_candidate_k", 10, 20),
        ("final_context_k", 3, 5),
        ("max_context_tokens", 1024, 2048),
    ],
)
def test_fixed_native_query_overrides_preparation_limits(
    tmp_path, builtin, field, left, right
):
    decision = _compare(tmp_path, field, left, right, builtin=builtin)
    assert not decision.compatible and not decision.may_declare_winner
    assert decision.reasons


@pytest.mark.parametrize("field", ["top_k", "chunk_top_k"])
def test_rag_anything_uses_query_limits_even_for_its_own_field_names(tmp_path, field):
    decision = _compare(tmp_path, field, 10, 20, builtin="rag-anything")
    assert not decision.compatible and not decision.may_declare_winner
    assert decision.reasons


@pytest.mark.parametrize(
    ("builtin", "controls", "eligible"),
    [
        pytest.param("lightrag", {}, False, id="light-default-off"),
        pytest.param("lightrag", {"enable_rerank": False}, False, id="light-off"),
        pytest.param("lightrag", {"enable_rerank": True}, True, id="light-on"),
        pytest.param(
            "hybrid-rag",
            {"enable_rerank": False, "rerank_binding": "openai"},
            False,
            id="hybrid-off",
        ),
        pytest.param(
            "hybrid-rag", {"enable_rerank": True}, False, id="hybrid-default-lexical"
        ),
        pytest.param(
            "hybrid-rag",
            {"enable_rerank": True, "rerank_binding": "lexical_overlap"},
            False,
            id="hybrid-lexical",
        ),
        pytest.param(
            "hybrid-rag",
            {"enable_rerank": True, "rerank_binding": "jina"},
            True,
            id="hybrid-remote",
        ),
    ],
)
def test_rerank_model_requires_an_active_model_reranker(
    tmp_path, builtin, controls, eligible
):
    decision = _compare(
        tmp_path, "rerank_model", "first", "second", builtin=builtin, controls=controls
    )
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.parametrize(
    ("enabled", "other", "eligible"),
    [
        pytest.param(False, "lexical_overlap", False, id="disabled"),
        pytest.param(True, "jina", False, id="same-remote-protocol"),
        pytest.param(True, "lexical_overlap", True, id="different-algorithms"),
    ],
)
def test_hybrid_binding_must_change_the_reranking_algorithm(
    tmp_path, enabled, other, eligible
):
    decision = _compare(
        tmp_path,
        "rerank_binding",
        "openai",
        other,
        builtin="hybrid-rag",
        controls={"enable_rerank": enabled, "rerank_model": "fixed"},
    )
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.parametrize(
    ("binding", "eligible"), [("deterministic_hash", False), ("ollama", True)]
)
def test_hybrid_embedding_model_is_ignored_by_feature_hashing(
    tmp_path, binding, eligible
):
    models = [
        {
            "llm_binding": "deterministic",
            "llm_model": "fixed",
            "embedding_binding": binding,
            "embedding_model": name,
        }
        for name in ("first", "second")
    ]
    decision = _compare(tmp_path, "model", *models, builtin="hybrid-rag")
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generate", "model", "options", "sent", "eligible"),
    [
        pytest.param(True, {}, {}, [0.1, 0.8], True, id="adapter-controls-temperature"),
        pytest.param(
            True, {}, {"max_tokens": 32}, [0.1, 0.8], True, id="unrelated-override"
        ),
        pytest.param(
            True, {}, {"temperature": 0.5}, [0.5, 0.5], False, id="same-temperature"
        ),
        pytest.param(False, {}, {}, [], False, id="generation-disabled"),
        pytest.param(
            True, {"llm_binding": "deterministic"}, {}, [], False, id="offline"
        ),
        pytest.param(
            True,
            {"query_llm_binding": "deterministic"},
            {},
            [],
            False,
            id="offline-query",
        ),
        pytest.param(
            True,
            {"llm_binding": "deterministic", "query_llm_binding": "openai"},
            {},
            [0.1, 0.8],
            True,
            id="active-query-model",
        ),
    ],
)
async def test_generation_treatment_must_reach_the_query(
    tmp_path, monkeypatch, generate, model, options, sent, eligible
):
    configs = [
        {
            "model": {"llm_binding": "openai", "llm_model": "fixture", **model},
            "generation": {
                "temperature": temperature,
                "max_tokens": 512,
                "user_prompt": "Respond to this question",
            },
        }
        for temperature in (0.1, 0.8)
    ]
    decision, requests = await _closed_book_compare(
        tmp_path,
        monkeypatch,
        "adapter.generation",
        configs,
        [options, options],
        generate=generate,
    )
    assert [body["temperature"] for _, body in requests] == sent
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "values", "overrides", "sent", "eligible"),
    [
        pytest.param(
            "llm_model",
            ("first", "second"),
            {"query_llm_model": "shadowed"},
            [("/api/generate", "shadowed")] * 2,
            False,
            id="query-name-overrides",
        ),
        pytest.param(
            "llm_model",
            ("first", "second"),
            {},
            [("/api/generate", "first"), ("/api/generate", "second")],
            True,
            id="different-names",
        ),
        pytest.param(
            "llm_binding",
            ("ollama", "openai"),
            {"query_llm_binding": "ollama"},
            [("/api/generate", "fixture")] * 2,
            False,
            id="query-binding-overrides",
        ),
        pytest.param(
            "llm_binding",
            ("ollama", "openai"),
            {},
            [("/api/generate", "fixture"), ("/chat/completions", "fixture")],
            True,
            id="different-bindings",
        ),
        pytest.param(
            "llm_model",
            ("first", "second"),
            {"llm_binding": "deterministic"},
            [],
            False,
            id="offline",
        ),
        pytest.param(
            "llm_model",
            ("first", "second"),
            {"query_llm_binding": "deterministic"},
            [],
            False,
            id="offline-query",
        ),
    ],
)
async def test_closed_book_model_treatment_must_reach_the_query(
    tmp_path, monkeypatch, field, values, overrides, sent, eligible
):
    configs = [
        {
            "model": {
                "llm_binding": "ollama",
                "llm_model": "fixture",
                field: value,
                **overrides,
            }
        }
        for value in values
    ]
    decision, requests = await _closed_book_compare(
        tmp_path, monkeypatch, "adapter.model", configs, [{}, {}]
    )
    assert [(route, body["model"]) for route, body in requests] == sent
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("binding", "temperatures", "eligible"),
    [
        pytest.param("ollama", [0.0, -0.0], False, id="signed-zero"),
        pytest.param("deterministic", [0.1, 0.8], False, id="offline"),
        pytest.param("ollama", [0.1, 0.8], True, id="different-temperatures"),
    ],
)
async def test_closed_book_query_temperature_must_vary_in_generation(
    tmp_path, monkeypatch, binding, temperatures, eligible
):
    config = {"model": {"llm_binding": binding, "llm_model": "fixture"}}
    decision, requests = await _closed_book_compare(
        tmp_path,
        monkeypatch,
        "query.generation_options.temperature",
        [config, config],
        [{"temperature": value} for value in temperatures],
    )
    sent = [body["options"]["temperature"] for _, body in requests]
    # Confirm that even the sign of zero survived on the wire.
    expected = [] if binding == "deterministic" else temperatures
    assert digest_json(sent) == digest_json(expected)
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "eligible"),
    [
        pytest.param({"temperature": 0.0}, False, id="explicit-default-temperature"),
        pytest.param({"temperature": 0.1}, True, id="changed-temperature"),
        pytest.param({"max_tokens": 512}, False, id="explicit-default-length"),
        pytest.param({"max_tokens": 128}, True, id="changed-length"),
        pytest.param({"top_p": None}, False, id="null-sampling-option"),
        pytest.param(
            {"user_prompt": DEFAULT_INSTRUCTIONS}, False, id="explicit-default-prompt"
        ),
        pytest.param({"user_prompt": "Return one number."}, True, id="changed-prompt"),
    ],
)
async def test_query_options_are_compared_after_worker_defaults(
    tmp_path, monkeypatch, options, eligible
):
    config = {"model": {"llm_binding": "ollama", "llm_model": "fixture"}}
    decision, requests = await _closed_book_compare(
        tmp_path,
        monkeypatch,
        "query.generation_options",
        [config, config],
        [{}, options],
    )
    first, second = requests
    assert first[1]["options"] == {"temperature": 0.0, "num_predict": 512}
    assert (first != second) is eligible
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["deterministic", "ollama"])
async def test_whole_query_cannot_replace_a_specific_treatment(
    tmp_path, monkeypatch, binding
):
    config = {"model": {"llm_binding": binding, "llm_model": "fixture"}}
    decision, requests = await _closed_book_compare(
        tmp_path,
        monkeypatch,
        "query",
        [config, config],
        [{"temperature": 0.1}, {"temperature": 0.8}],
    )
    sent = [body["options"]["temperature"] for _, body in requests]
    assert sent == ([] if binding == "deterministic" else [0.1, 0.8])
    assert not decision.compatible and not decision.may_declare_winner
    assert decision.reasons


@pytest.mark.parametrize(
    ("defaults", "options", "eligible"),
    [
        pytest.param({}, {"user_prompt": None}, False, id="null-prompt"),
        pytest.param({}, {"nonexistent": "value"}, False, id="unknown-option"),
        pytest.param({}, {"response_type": None}, False, id="null-response"),
        pytest.param({}, {"seed": None}, False, id="null-seed"),
        pytest.param({}, {"temperature": None}, False, id="null-temperature"),
        pytest.param({"seed": 7}, {"seed": None}, False, id="fixed-seed"),
        pytest.param({}, {"user_prompt": "Be concise"}, True, id="new-prompt"),
        pytest.param(
            {"user_prompt": "Be concise"},
            {"user_prompt": None},
            True,
            id="remove-prompt",
        ),
    ],
)
def test_lightrag_query_uses_only_sent_prompt_and_prepare_sampling(
    tmp_path, defaults, options, eligible
):
    spec = _strict_spec().model_copy(
        update={"treatment_factors": ["query.generation_options"]}
    )
    runs = _runs(tmp_path, spec)
    summaries = {}
    config = {"generation": defaults}
    for i, run in enumerate(runs):
        query = run.plan.query_config.model_copy(
            update={"generate_answer": True, "generation_options": options if i else {}}
        )
        plan = run.plan.model_copy(
            update={"query_config": query, "system": _builtin(run.plan, "lightrag")}
        )
        runs[i] = _run(plan, run.run_id, run.record.experiment_id, spec, adapter=config)
        summaries[run.run_id] = {
            **_strict_summary(runs[i]),
            "adapter_field_digests": adapter_field_digests(config, config),
        }
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    assert decision.compatible is eligible, decision.reasons
    assert decision.may_declare_winner is eligible


async def _closed_book_compare(
    tmp_path, monkeypatch, factor, configs, options, *, generate=True
):
    requests = []

    async def capture(host, route, payload, api_key):
        requests.append((route, payload))
        if route == "/api/generate":
            return {"response": "42", "done": True, "done_reason": "stop"}
        return {"choices": [{"message": {"content": "42"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("rag_eval.adapters.generation.post_model", capture)
    spec = _strict_spec().model_copy(update={"treatment_factors": [factor]})
    runs = _runs(tmp_path, spec)
    document, base = stage_native_worker_input(tmp_path, run_id="run-1")
    summaries = {}
    for i, config in enumerate(configs):
        run = runs[i]
        resolved = ResolvedAdapterConfigV2.model_validate(
            {
                **base.model_dump(),
                "run_id": run.run_id,
                "adapter_config": config,
                "adapter_config_digest": digest_json(config),
            }
        )
        source = run.plan.original_document.model_copy(
            update={
                "source_sha256": document.source_sha256,
                "canonical_catalog_sha256": document.canonical_catalog_sha256,
            }
        )
        query = run.plan.query_config.model_copy(
            update={"generate_answer": generate, "generation_options": options[i]}
        )
        system = _builtin(run.plan, "closed-book")
        plan = run.plan.model_copy(
            update={
                "original_document": source,
                "system": system,
                "query_config": query,
                "seed": base.seed,
            }
        )
        runs[i] = _run(plan, run.run_id, run.record.experiment_id, spec, adapter=config)
        worker = load_factory(system.adapter_factory)().adapter
        try:
            prepared = await worker.prepare(document, resolved)
            for key, value in config.items():
                assert prepared.effective_config[key] == value
            result = await worker.query(
                prepared,
                NativeQueryV2(
                    case_id=plan.case_ids[0],
                    question="What is the value?",
                    **query.model_dump(),
                ),
            )
            if generate:
                assert (
                    result.trace.answer.completeness == ObservationCompleteness.COMPLETE
                )
        finally:
            await worker.close()
        # Supply the usual synthetic metric so only the treatment determines eligibility.
        summaries[run.run_id] = {
            **_summary(runs[i]),
            "ingestion_receipts": [prepared.ingestion_receipt.model_dump(mode="json")],
            "adapter_field_digests": adapter_field_digests(
                config, prepared.effective_config
            ),
        }
    if factor == "query" or factor.startswith("query."):
        assert runs[0].plan.adapter_config_digest == runs[1].plan.adapter_config_digest
        first, second = summaries.values()
        assert first["adapter_field_digests"] == second["adapter_field_digests"]
    decision = validate_artifact_comparison_v2(
        runs, ComparisonTier.STRICT_CONTROLLED, summaries=summaries, spec=spec
    )
    return decision, requests
