"""A new strict conclusion requires both historical evidence and current eligibility."""

import json
import sys

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.cli import main
from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.observation import AdapterCapabilitiesV2
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.datasets.family_reviews import FamilyReview
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import SystemRegistration
from tests.rag_eval_platform.test_comparison import (
    MODEL_LOCK,
    _formal_fields,
    _strict_spec,
)
from tests.rag_eval_platform.test_run_artifact_v2 import _trace_for_case
from tests.rag_eval_platform.test_run_record_v2 import _NativeClient, _NativeProvider
from tests.rag_eval_platform.test_suite_history import _bridge
from tests.rag_eval_platform.test_suites import _import, _paper, _request
from tests.rag_eval_platform.test_unified_evaluation_v2 import _text_extent, _trace


class _EmptyIndexClient(_NativeClient):
    """An observed empty index scores zero, with full primary metric coverage."""

    def __init__(self, snapshot):
        super().__init__(adapter_id="fake", system_id="fake-rag")
        self.capabilities = AdapterCapabilitiesV2(
            answer=True, ranked_retrieval=True, ingestion_catalog=True, provenance=True
        )
        extents = {
            obj.object_id: _text_extent(obj.object_id, end=len(obj.canonical_value))
            for obj in snapshot.objects
        }
        self.empty = _trace(
            chunks=(),
            edges=(),
            candidate=(),
            ranked=(),
            context=(),
            mapping_statuses=dict.fromkeys(extents, "missing"),
            expected_extents=extents,
        )

    def query(self, prepared, query):
        result = super().query(prepared, query)
        trace = result.trace.model_copy(
            update={
                "ranked_retrieval": self.empty.ranked_retrieval,
                "ingestion_catalog": self.empty.ingestion_catalog,
                "canonical_mapping_records": self.empty.canonical_mapping_records,
            }
        )
        return result.model_copy(
            update={"trace": _trace_for_case(trace, query.case_id)}
        )


def _query_spec():
    return _strict_spec().model_copy(
        update={
            "controlled_factors": ["query.retrieval_candidate_k"],
            "treatment_factors": ["query.final_context_k"],
        }
    )


def _completed_pair(service, benchmark, spec):
    service.systems.register(
        SystemRegistration(
            system_id="fake-rag",
            adapter_id="fake",
            python_executable=sys.executable,
            adapter_factory="rag_eval.adapters.fake:create_worker_definition",
        )
    )
    service.executor.provider = _NativeProvider(
        _EmptyIndexClient(benchmark.canonical_snapshot)
    )
    command = service.system_resolver.resolve("fake-rag").command
    for i, name in enumerate(spec.experiment_ids):
        context_k = 3 + i if "query.final_context_k" in spec.treatment_factors else 3
        experiment = ExperimentSpec(
            experiment_id=name,
            dataset_release_id=benchmark.release_id,
            case_selection_id=benchmark.case_selection_id,
            system_id="fake-rag",
            adapter_id="fake",
            adapter_config={
                "model_artifacts": MODEL_LOCK.model_dump(mode="json")["models"],
                "cache_policy": {"answer": False, "llm": False, "query": False},
            },
            query_config={
                "generate_answer": True,
                "retrieval_candidate_k": 5,
                "final_context_k": context_k,
                "max_context_tokens": 2048,
                "generation_options": {},
            },
            metric_config={"k_values": [1, 3, 5]},
            **_formal_fields(spec),
        )
        ref = service.admit_new_public_experiment(experiment)
        service.experiments.create(experiment)
        record = service.executor.execute(
            experiment,
            command,
            run_id=name,
            resolved_plan=service.resolved_run_plans.get(ref),
            resolved_plan_reference=ref,
        )
        assert record.state == "completed"


@pytest.mark.parametrize("review", ["confirmed", "false_link"])
def test_late_family_review_changes_strict_eligibility_but_preserves_runs(
    tmp_path, capsys, review
):
    paths = PlatformPaths(tmp_path / "home")
    service = PlatformService(paths, automatic_semantic_reviews=False)
    store = curation_store(service)
    dev, _ = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "one", split="dev"),
        _request(_import(store, _paper("two", "Dunes.")), "two"),
    )
    _publish_development(dev, store.formal, service.formal_datasets)
    benchmark = service.formal_datasets.resolve_native_benchmark(
        dev.members[0].release_id
    )
    spec = _query_spec()
    ids = spec.experiment_ids
    _completed_pair(service, benchmark, spec)
    original = [service.run_history.artifact_reader(key).manifest() for key in ids]

    def compare():
        return compare_persisted_runs_v2(
            service, ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
        )

    assert compare().may_declare_winner
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(_import(store, _bridge(), excluded=1))
    (pending,) = store.family_conflicts()
    assert pending["status"] == "pending"
    service = PlatformService(paths, automatic_semantic_reviews=False)
    blocked = compare()
    assert not blocked.compatible and not blocked.may_declare_winner
    assert all(not metric.winner_eligible for metric in blocked.metric_decisions)
    assert blocked.reasons == ("Benchmark Release is ineligible for strict comparison",)

    spec_path = tmp_path / "spec.json"
    spec_path.write_text(spec.model_dump_json())
    assert (
        main(
            [
                "--home",
                str(paths.home),
                "compare",
                spec.tier,
                *ids,
                "--spec",
                str(spec_path),
            ]
        )
        == 2
    )
    cli = json.loads(capsys.readouterr().out)
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/comparisons/validate",
        json={
            "tier": spec.tier,
            "run_ids": ids,
            "comparison_spec": spec.model_dump(mode="json"),
        },
    )
    assert response.status_code == 200
    for decision in (cli, response.json()):
        assert not decision["compatible"] and not decision["may_declare_winner"]
        assert decision["reasons"] == list(blocked.reasons)

    historical = compare_persisted_runs_v2(service, ids, ComparisonTier.TASK_COMPARABLE)
    assert historical.compatible and not historical.may_declare_winner
    assert [
        service.run_history.artifact_reader(key).manifest() for key in ids
    ] == original
    store.review_conflict(
        FamilyReview(
            conflict_digest=pending["conflict_digest"],
            decision=review,
            reviewer="custodian",
            reason="Checked document identity.",
        )
    )
    assert compare().may_declare_winner == (review == "false_link")
