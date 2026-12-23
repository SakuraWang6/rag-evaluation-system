from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from rag_eval.adapters.fake import create_worker_definition
from rag_eval.comparison import ArtifactComparisonRunV2, validate_artifact_comparison_v2
from rag_eval.contracts.native import (
    IngestionReceiptV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.research import ComparisonSpec
from rag_eval.contracts.run import ComparisonTier
from rag_eval.execution import stage_original_document
from rag_eval.runs import RunArtifactCaseV2, RunRecordStateV2
from rag_eval.runs.checkpoints import RoundCheckpoints
from rag_eval.runs.index_snapshots import (
    IndexRegistration,
    PreparedIndexStore,
    index_artifact_digest,
    index_build_config_digest,
    snapshot_details,
    verify_staged_index,
)
from rag_eval.runs.plans import digest_json
from rag_eval.systems import SystemRegistration
from tests.rag_eval_platform.test_resolved_run_plan_v2 import _native_experiment

REGISTRATION = IndexRegistration(
    group_id="development", experiment_ids=("A", "B"), source_run_id="native"
)
IDENTITY = create_worker_definition().identity
BUILD_INPUTS = {
    "parser": "docx-1",
    "chunking": {"size": 800},
    "embedding": "embed:v1",
    "extraction": "kg:v3",
    "entity_extraction_instruction_profile": "literal",
    "target_source_digest": "source-1",
}


def _build_digest(**updates):
    return index_build_config_digest(
        **{
            "source_sha256": "a" * 64,
            "identity": IDENTITY,
            "seed": 1,
            "adapter_config": {},
            "build_inputs": BUILD_INPUTS,
            **updates,
        }
    )


def test_query_only_changes_do_not_move_snapshot_lookup_key():
    baseline = _build_digest()
    assert baseline == _build_digest(
        adapter_config={
            "query_mode": "mix",
            "context_policy": "protected_text_kg",
            "generation": {"temperature": 0.0},
            "generation_options": {"seed": 15},
            "generation_prompt": "test",
            "model": {"query_llm_model": "generator:v1"},
            "protected_text_tokens": 500,
            "max_context_tokens": 4000,
            "max_entity_tokens": 100,
            "max_relation_tokens": 200,
            "retrieval_candidate_k": 15,
        }
    )
    for key in BUILD_INPUTS:
        assert baseline != _build_digest(build_inputs={**BUILD_INPUTS, key: "changed"})
    assert baseline != _build_digest(seed=2)
    assert baseline != _build_digest(source_sha256="b" * 64)
    assert baseline != _build_digest(
        identity=IDENTITY.model_copy(update={"adapter_version": "3"})
    )
    assert baseline != _build_digest(adapter_config={"new_unknown_build_option": True})


def test_manifest_pins_relative_paths_and_bytes_and_rejects_links(tmp_path):
    with pytest.raises(ValueError, match="empty"):
        index_artifact_digest(tmp_path)
    graph = tmp_path / "a"
    graph.write_bytes(b"\x00\xff")
    first = index_artifact_digest(tmp_path)
    (tmp_path / "response_cache.json").write_text("private")
    assert first == index_artifact_digest(tmp_path)
    graph.rename(tmp_path / "b")
    assert first != index_artifact_digest(tmp_path)
    graph.symlink_to("b")
    with pytest.raises(ValueError, match="ordinary files"):
        index_artifact_digest(tmp_path)


@pytest.fixture
def fixture(tmp_path):
    service, initial, benchmark = _native_experiment(tmp_path)
    platform = Path(__file__).resolve().parents[2]
    service.systems.register(
        SystemRegistration(
            system_id="fake-rag",
            adapter_id="fake",
            python_executable=sys.executable,
            adapter_factory="tests.rag_eval_platform.index_worker_fixture:worker",
            environment={
                "PYTHONPATH": os.pathsep.join(map(str, (platform, platform / "src")))
            },
        )
    )

    def execute(arm, run_id, *, resume=False, registration=REGISTRATION, repetitions=1):
        experiment = initial.model_copy(
            update={
                "experiment_id": arm,
                "system_id": "fake-rag",
                "adapter_id": "fake",
                "repetitions": repetitions,
                "adapter_config": {
                    "query_mode": "mix",
                    "context_policy": "native" if arm == "A" else "protected_text_kg",
                },
            }
        )
        reference = service.admit_new_public_experiment(experiment)
        command = service.system_resolver.resolve(experiment.system_id).command
        record = service.executor.execute(
            experiment,
            command,
            run_id=run_id,
            resolved_plan=service.resolved_run_plans.get(reference),
            resolved_plan_reference=reference,
            index_registration=registration,
            resume=resume,
        )
        reader = service.run_history.artifact_reader(record.run_id)
        assert (
            reader.verify().valid
            and record.artifact_digest == reader.manifest().artifact_digest
        )
        assert all(item.status == "completed" for item in reader.cases())
        return reader.manifest().ingestion_receipts[0]

    return service, benchmark, execute


def _strict(service, ids=("native", "protected"), *, alter=None):
    runs = [
        ArtifactComparisonRunV2(
            service.run_history.get(name), service.run_history.plan(name)
        )
        for name in ids
    ]
    summaries = {
        name: service.run_history.artifact_comparison_summary(name) for name in ids
    }
    if alter:
        alter(summaries[ids[-1]])
    return validate_artifact_comparison_v2(
        runs,
        ComparisonTier.STRICT_CONTROLLED,
        summaries=summaries,
        spec=ComparisonSpec(
            comparison_id="policy",
            experiment_ids=["A", "B"],
            tier="strict_controlled",
            controlled_factors=["query.final_context_k"],
            treatment_factors=["adapter.context_policy"],
            primary_metrics=["ranked_evidence_coverage@5"],
            model_lock_digest="sha256:" + "a" * 64,
            latency_protocol_digest="sha256:" + "b" * 64,
            analysis_contract_digest="sha256:" + "c" * 64,
        ),
    )


def test_registered_workers_mount_one_nondeterministic_graph_and_query_independently(
    fixture,
):
    service, benchmark, run = fixture
    a = run("A", "native")
    b = run("B", "protected")
    assert a.details["preparation_mode"] == "fresh_build"
    assert a.ingested_documents == 1 and b.ingested_documents == 0
    assert b.details["preparation_mode"] == "snapshot_mount"
    assert b.details["source_run_id"] == "native" and b.details["source_round"] == 1
    assert b.details["source_receipt_digest"] == a.receipt_digest
    assert a.index_artifact_digest == b.index_artifact_digest
    assert a.index_fingerprint == b.index_fingerprint
    assert b.details["snapshot_key"] == {
        "source_sha256": benchmark.source_identity.source_sha256,
        "index_build_config_digest": a.details["index_build_config_digest"],
    }
    store = service.executor.index_snapshots
    tree = store.artifact_path(a)
    assert [item.name for item in tree.iterdir()] == ["graph.bin"]
    assert len(list(service.paths.runs.rglob("built"))) == 1
    assert len(list(service.paths.runs.rglob("queries"))) == 2
    assert _strict(service).compatible
    assert not _strict(service, alter=lambda s: s.pop("ingestion_receipts")).compatible
    for bad in (None, [None], [{"details": None}], [{"details": {}}]):
        assert not _strict(
            service, alter=lambda s, v=bad: s.update(ingestion_receipts=v)
        ).compatible
    drift = _strict(
        service, alter=lambda s: s["adapter_field_digests"].update(model="changed")
    )
    assert "undeclared treatment/config drift: adapter.model" in drift.reasons
    external = IngestionReceiptV2.build(
        document_id=a.document_id,
        source_sha256=a.source_sha256,
        index_fingerprint="external",
        ingested_documents=0,
        details={"ingestion_performed": False, "external_preexisting_index": True},
    )
    assert not _strict(
        service, alter=lambda s: s.update(ingestion_receipts=[external.model_dump()])
    ).compatible

    # A second registered build of the same inputs must not supersede the first pin.
    c = run(
        "A",
        "other",
        registration=REGISTRATION.model_copy(
            update={"group_id": "another", "source_run_id": "other"}
        ),
    )
    assert c.details["snapshot_key"] == a.details["snapshot_key"]
    assert c.index_artifact_digest != a.index_artifact_digest
    assert not _strict(service, ids=("other", "protected")).compatible
    (tree / "graph.bin").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="index_artifact_digest"):
        run("B", "blocked")
    assert not list((service.paths.runs / "blocked").rglob("queries"))
    assert not list((service.paths.runs / "blocked").rglob("built"))


def test_mounted_identity_drift_blocks_queries_and_strict_comparison(
    fixture, monkeypatch
):
    service, _, run = fixture
    run("A", "native")
    mounted = run("B", "protected")

    def changed_receipt(receipt, field):
        fingerprint = receipt.index_fingerprint
        details = dict(receipt.details)
        if field == "index_fingerprint":
            fingerprint = "different"
        else:
            details[field] = "sha256:" + "f" * 64
        return IngestionReceiptV2.build(
            document_id=receipt.document_id,
            source_sha256=receipt.source_sha256,
            index_fingerprint=fingerprint,
            index_artifact_digest=receipt.index_artifact_digest,
            ingested_documents=0,
            details=details,
        )

    for field in (
        "index_fingerprint",
        "worker_identity_digest",
        "requested_build_digest",
    ):
        modified = changed_receipt(mounted, field)
        assert not _strict(
            service,
            alter=lambda s, receipt=modified: s.update(
                ingestion_receipts=[receipt.model_dump()]
            ),
        ).compatible

    store = service.executor.index_snapshots
    verify = store.verify_prepared

    def inject_change(registration, *, prepared, **kwargs):
        altered = PreparedSystemV2.build(
            effective_config=prepared.effective_config,
            source_identity=prepared.source_identity,
            runtime_profile=prepared.runtime_profile,
            observation_profile=prepared.observation_profile,
            ingestion_receipt=changed_receipt(
                prepared.ingestion_receipt, "index_fingerprint"
            ),
        )
        verify(registration, prepared=altered, **kwargs)

    monkeypatch.setattr(store, "verify_prepared", inject_change)
    with pytest.raises(ValueError, match="mounted index fingerprint"):
        run("B", "blocked")
    assert not list((service.paths.runs / "blocked").rglob("queries"))


def test_registered_repetitions_use_distinct_seeded_builds(fixture):
    service, _, run = fixture
    run("A", "native", repetitions=2)
    run("B", "protected", repetitions=2)
    assert _strict(service).compatible
    left, right = [
        service.run_history.artifact_reader(name).manifest().ingestion_receipts
        for name in ("native", "protected")
    ]
    assert left[0].details["snapshot_key"] != left[1].details["snapshot_key"]
    for a, b in zip(left, right, strict=True):
        assert a.receipt_digest == b.details["source_receipt_digest"]
        assert a.index_artifact_digest == b.index_artifact_digest
    assert len(list(service.paths.runs.rglob("built"))) == 2
    assert len(list(service.paths.runs.rglob("queries"))) == 4


@pytest.mark.parametrize("interruption", ["verified", "edited", "pending"])
def test_interrupted_same_round_uses_isolated_mount_and_verified_case_checkpoint(
    fixture,
    monkeypatch,
    interruption,
):
    service, _, run = fixture

    class Interrupt(BaseException):
        pass

    finish = RoundCheckpoints.finish

    def interrupt(self, case):
        if interruption != "pending":
            finish(self, case)
        raise Interrupt

    monkeypatch.setattr(RoundCheckpoints, "finish", interrupt)
    with pytest.raises(Interrupt):
        run("A", "native")
    assert service.run_records.get("native").state == RunRecordStateV2.RUNNING
    monkeypatch.setattr(RoundCheckpoints, "finish", finish)
    prior_work = service.paths.runs / "native" / "work" / "rep-0001"
    prior_work.rename(prior_work.with_name("retired"))
    changed = REGISTRATION.model_copy(update={"group_id": "broader"})
    with pytest.raises(ValueError, match="registration changed"):
        run("A", "native", resume=True, registration=changed)
    if interruption == "edited":
        saved = next((service.paths.index_snapshots / "checkpoints").rglob("*.json"))
        case = RunArtifactCaseV2.model_validate_json(saved.read_bytes())
        edited = RunArtifactCaseV2.build(
            **{
                key: getattr(case, key) if key != "completed_at" else case.started_at
                for key in RunArtifactCaseV2.model_fields
                if key != "case_digest"
            }
        )
        assert case.case_digest != edited.case_digest
        saved.write_text(edited.model_dump_json())
    if interruption != "verified":
        with pytest.raises(ValueError, match="checkpoint digest|query outcome unknown"):
            run("A", "native", resume=True)
        assert len(list(service.paths.runs.rglob("queries"))) == 1
        return
    recovered = run("A", "native", resume=True)
    assert recovered.details["preparation_mode"] == "snapshot_mount"
    assert len(list(service.paths.runs.rglob("built"))) == 1
    assert len(list(service.paths.runs.rglob("queries"))) == 1
    assert len(list(service.paths.runs.rglob("graph.bin"))) == 2
    with pytest.raises(ValueError, match="running plan"):
        run("A", "native", resume=True)


def test_worker_and_controller_reject_changed_bindings_before_query(fixture, tmp_path):
    service, benchmark, run = fixture
    receipt = run("A", "native")
    original = stage_original_document(benchmark, tmp_path / "source")
    config = {"query_mode": "global", "context_policy": "protected_text_kg"}
    resolved = ResolvedAdapterConfigV2(
        run_id="isolated",
        work_dir=str(tmp_path / "isolated"),
        source_dir=str(tmp_path / "source"),
        platform_version="1",
        seed=0,
        repetition=1,
        adapter_config=config,
        adapter_config_digest=digest_json(config),
    )
    store = PreparedIndexStore(service.paths.index_snapshots)

    def stage(registration=REGISTRATION, **overrides):
        return store.stage(
            registration,
            **{
                "run_id": "other",
                "experiment_id": "B",
                "config": resolved,
                "identity": IDENTITY,
                "original": original,
                **overrides,
            },
        )

    for changed in (
        {"original": original.model_copy(update={"source_sha256": "b" * 64})},
        {"config": resolved.model_copy(update={"seed": 1})},
        {
            "config": resolved.model_copy(
                update={"adapter_config": {"chunking": {"size": 120}}}
            )
        },
        {"identity": IDENTITY.model_copy(update={"system_version": "2.0"})},
        {
            "registration": REGISTRATION.model_copy(
                update={"experiment_ids": ("A", "B", "X")}
            )
        },
    ):
        with pytest.raises(ValueError, match="registration, source"):
            stage(**changed)
    with pytest.raises(ValueError, match="outside"):
        stage(experiment_id="third-party")
    with pytest.raises(ValueError, match="unavailable"):
        stage(config=resolved.model_copy(update={"repetition": 2}))
    with pytest.raises(ValueError, match="external"):
        stage(
            config=resolved.model_copy(
                update={"adapter_config": {"connection_mode": "direct_service"}}
            )
        )
    staged = Path(resolved.source_dir) / original.source_path
    source_bytes = staged.read_bytes()
    staged.write_bytes(b"changed")
    with pytest.raises(ValueError, match="source bytes"):
        stage()
    staged.write_bytes(source_bytes)
    request = stage()
    mounted = resolved.model_copy(update={"index_snapshot": request})
    verify_staged_index(mounted)
    cache_path = Path(mounted.work_dir) / "storage" / "stale_response_cache.json"
    cache_path.write_text("stale")
    with pytest.raises(ValueError, match="cache files"):
        verify_staged_index(mounted)
    cache_path.unlink()
    with pytest.raises(ValueError, match="target identity"):
        snapshot_details(
            mounted, original, identity=IDENTITY, build_inputs={"parser": "new"}
        )
    (Path(mounted.work_dir) / "storage" / "graph.bin").write_bytes(b"overwritten")
    with pytest.raises(ValueError, match="index_artifact_digest"):
        verify_staged_index(mounted)
    assert (
        index_artifact_digest(store.artifact_path(receipt))
        == receipt.index_artifact_digest
    )

    pin = next((store.root / "pins").rglob("*.json"))
    data = json.loads(pin.read_bytes())
    data["details"]["source_round"] = 3
    pin.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="receipt digest"):
        stage()
    replacement = IngestionReceiptV2.build(
        document_id=receipt.document_id,
        source_sha256=receipt.source_sha256,
        index_artifact_digest=receipt.index_artifact_digest,
        index_fingerprint="different-source-receipt",
        details=receipt.details,
    )
    pin.write_text(replacement.model_dump_json())
    with pytest.raises(ValueError, match="receipt digest differs"):
        stage()
