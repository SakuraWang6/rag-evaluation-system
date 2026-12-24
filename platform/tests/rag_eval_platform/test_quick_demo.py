"""Acceptance coverage for the development-only public dataset projection."""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest

from rag_eval.canonical.conformance import CanonicalConformanceSuite
from rag_eval.cli import main
from rag_eval.contracts.canonical import CanonicalObjectType
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.public_import import (
    PublicSourceMetadata,
    import_public_dataset,
    verify_public_import,
)
from rag_eval.datasets.quick_demo import build_quick_demo, run_quick_demo
from rag_eval.datasets.suites import SuiteRequest
from rag_eval.evaluation import answers
from rag_eval.evaluation.answers import ANSWER_SCORER_DIGEST, ANSWER_SCORER_VERSION
from rag_eval.runs import RunRecordStateV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import SystemRegistration


def test_clean_demo_rebuild_reproduces_native_releases_and_manifests(
    tmp_path: Path,
) -> None:
    left = PlatformService(PlatformPaths(tmp_path / "first"))
    right = PlatformService(PlatformPaths(tmp_path / "second"))
    first = {suite.domain: suite for suite in build_quick_demo(left)}
    second = {suite.domain: suite for suite in build_quick_demo(right)}

    assert first.keys() == second.keys() == {"qasper", "tatqa"}
    assert left.formal_datasets is not None and right.formal_datasets is not None
    assert len(left.formal_datasets.releases.list()) == 2
    for domain, suite in first.items():
        assert suite.manifest_digest == second[domain].manifest_digest
        assert suite.split == "dev" and suite.pool_key is None
        assert suite.post_partition.documents == 1
        assert suite.post_partition.cases == 5
        (member,) = suite.members
        (other,) = second[domain].members
        assert member.mapping_digest == other.mapping_digest
        a = left.formal_datasets.resolve_native_benchmark(member.release_id)
        b = right.formal_datasets.resolve_native_benchmark(other.release_id)
        assert a.release_digest == b.release_digest == member.release_digest
        assert a.snapshot_digest == b.snapshot_digest
        assert a.validation_report_digest == b.validation_report_digest
        assert a.source_identity.canonical_digest == b.source_identity.canonical_digest
        assert a.canonical_snapshot == b.canonical_snapshot
        assert a.original_docx_path.read_bytes() == b.original_docx_path.read_bytes()
        source_hash = hashlib.sha256(a.original_docx_path.read_bytes()).hexdigest()
        assert source_hash == a.source_identity.source_sha256 == member.source_digest
        assert a.source_identity.coordinate_system_version == "ooxml-structural-v1"
        assert left.formal_datasets.rebuild(member.release_id).reproducible
        conformance = CanonicalConformanceSuite().evaluate(a.canonical_snapshot)
        assert conformance == CanonicalConformanceSuite().evaluate(b.canonical_snapshot)
        for case in a.cases:
            for item in case.gold.evidence:
                conformance.require_gold_eligible(item.canonical_object_id)
                obj = a.canonical_snapshot.object_by_id(item.canonical_object_id)
                assert obj.canonical_value == item.canonical_value
                assert obj.provenance.source_spans == item.source_spans


def test_demo_maps_source_paragraphs_and_logical_cells_without_leaking_gold(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    assert service.formal_datasets is not None
    suites = build_quick_demo(service)
    curator = curation_store(service).formal
    benchmarks = {
        suite.domain: service.formal_datasets.resolve_native_benchmark(
            suite.members[0].release_id
        )
        for suite in suites
    }
    mappings = {
        suite.domain: {
            item.source_path: item
            for item in verify_public_import(curator, suite.members[0].import_digest)
            .documents[0]
            .mapping
        }
        for suite in suites
    }
    root = files("rag_eval").joinpath("resources", "quick-demo")
    paper = json.loads(root.joinpath("qasper.json").read_bytes())[
        "synthetic-paper-reedbank"
    ]
    qasper = {case.case_id: case.gold for case in benchmarks["qasper"].cases}
    assert qasper["basin"].evidence[0].canonical_value == paper["abstract"]
    forecast = qasper["forecasts"].evidence[0]
    assert forecast.canonical_object_type == CanonicalObjectType.PARAGRAPH
    assert forecast.canonical_value == paper["full_text"][0]["paragraphs"][1]
    paragraph = mappings["qasper"]["/full_text/0/paragraphs/1"]
    assert paragraph.object_id == forecast.canonical_object_id
    assert paragraph.span == forecast.source_spans[0]
    labels = qasper["labels"].answer
    assert {labels.canonical, *labels.accepted_values} == {
        "manual inspection",
        "human review",
    }
    assert qasper["manufacturer"].answer.kind == "abstain"
    assert qasper["manufacturer"].negative_scope_object_ids
    assert qasper["manufacturer"].negative_rationale

    report = json.loads(root.joinpath("tatqa.json").read_bytes())[0]
    table = mappings["tatqa"]["/table/table"]
    assert table.object_type == CanonicalObjectType.TABLE
    for row, values in enumerate(report["table"]["table"]):
        for column, value in enumerate(values):
            mapping = mappings["tatqa"][f"/table/table/{row}/{column}"]
            assert mapping.source_uid == report["table"]["uid"]
            assert mapping.span.coordinates["table_id"] == table.object_id
            assert mapping.span.coordinates["row"] == row + 1
            assert mapping.span.coordinates["column"] == column + 1
            assert mapping.witness_sha256 == hashlib.sha256(value.encode()).hexdigest()
    tatqa = {case.case_id: case.gold for case in benchmarks["tatqa"].cases}
    growth = tatqa["growth-rate"]
    assert growth.answer.unit == "%" and growth.answer.canonical == "25"
    assert len(growth.mses_paths[0].clauses) == 2
    coordinates = {}
    for item in growth.evidence:
        assert item.canonical_object_type == CanonicalObjectType.LOGICAL_CELL
        position = item.source_spans[0].coordinates
        assert position["logical"] is True
        coordinates[position["row"], position["column"]] = item.canonical_value
    assert coordinates == {(2, 2): "120", (2, 3): "150"}
    combined = tatqa["reserves-ex-grant"]
    assert combined.answer.unit == "million USD"
    assert {item.canonical_value for item in combined.evidence} == {
        report["table"]["table"][3][2],
        report["paragraphs"][1]["text"],
    }
    with zipfile.ZipFile(benchmarks["tatqa"].original_docx_path) as archive:
        xml = archive.read("word/document.xml").decode()
    assert all(header in xml for header in report["table"]["table"][0])
    for question in report["questions"]:
        assert question["question"] not in xml
        if calculation := question["derivation"]:
            assert calculation not in xml
            assert calculation in tatqa[question["uid"]].dependencies[0].description


def test_quick_demo_runs_and_verifies_ten_dev_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("RAG_EVAL_AUTOMATIC_SEMANTIC_REVIEWS", "1")
    # Rebuilding in one home must keep both immutable suites. Running again
    # produces new artifacts without replacing a plan or contacting a judge.
    home = ["--home", str(tmp_path)]
    arguments = [*home, "quick-demo"]
    # Exercise the guide's first invocation on a truly empty home.
    assert not list(tmp_path.iterdir())
    assert main(arguments) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["split"] == "dev" and summary["adapter"] == "fake"
    assert summary["verified_cases"] == 10
    assert len(summary["runs"]) == 2
    assert main([*arguments, "--build-only"]) == 0
    initial = json.loads(capsys.readouterr().out)
    assert {item["manifest_digest"] for item in initial} == {
        run["manifest_digest"] for run in summary["runs"]
    }
    assert main(arguments) == 0
    repeat = json.loads(capsys.readouterr().out)
    assert repeat["verified_cases"] == 10
    assert {run["run_id"] for run in repeat["runs"]}.isdisjoint(
        run["run_id"] for run in summary["runs"]
    )

    service = PlatformService(PlatformPaths(tmp_path))
    store = curation_store(service)
    assert len(service.run_history.list()) == 4
    assert len(service.resolved_run_plans.list()) == 2
    for result in (summary, repeat):
        assert {run["suite_key"]: run["revision"] for run in result["runs"]} == {
            "quick-demo-qasper": 6,
            "quick-demo-tatqa": 6,
        }
        assert len(result["runs"]) == 2
    for run in summary["runs"] + repeat["runs"]:
        suite = store.verify(run["suite_key"], run["revision"], run["manifest_digest"])
        assert suite.pool_key is None and suite.split == "dev"
        assert (
            main(
                [
                    *home,
                    "verify-suite",
                    suite.suite_key,
                    str(suite.revision),
                    "--digest",
                    suite.manifest_digest,
                ]
            )
            == 0
        )
        verification = json.loads(capsys.readouterr().out)
        assert verification["manifest_digest"] == run["manifest_digest"]
        run_id = run["run_id"]
        assert main([*home, "verify-run", run_id]) == 0
        assert json.loads(capsys.readouterr().out)["valid"] is True
        plan = service.run_history.plan(run_id)
        assert plan.schema_version == "2.0"
        assert plan.system.adapter_id == "fake"
        assert (
            plan.benchmark_release.release_id
            == run["release_id"]
            == suite.members[0].release_id
        )
        assert service.run_history.get(run_id).state == RunRecordStateV2.COMPLETED
        reader = service.run_history.artifact_reader(run_id)
        assert reader.verify().valid
        manifest = reader.manifest()
        assert manifest.schema_version == "2.0"
        assert manifest.artifact_digest == run["artifact_digest"]
        assert (
            manifest.benchmark_identity.release_digest
            == suite.members[0].release_digest
        )
        cases = reader.cases()
        assert all(
            c.answer_judgment.scorer_version == ANSWER_SCORER_VERSION
            and c.answer_judgment.scorer_digest == ANSWER_SCORER_DIGEST
            for c in cases
        )
        assert len(cases) == run["verified_cases"] == 5
        assert sorted(case.case_id for case in cases) == list(plan.case_ids)
        for case in cases:
            assert case.status == "completed"
            assert case.adapter_result is not None
            assert case.adapter_result.telemetry["native_query_executions"] == 1
        source = service.paths.runs / run_id / "source"
        assert len(list(source.iterdir())) == 2
        assert all(
            case.question.encode() not in staged.read_bytes()
            for staged in source.iterdir()
            for case in cases
        )


def test_quick_demo_scorer_upgrade_keeps_the_original_runs(tmp_path, monkeypatch):
    service = PlatformService(PlatformPaths(tmp_path))
    original = run_quick_demo(service)["runs"]
    monkeypatch.setattr(answers, "ANSWER_SCORER_DIGEST", "sha256:" + "0" * 64)
    upgraded = run_quick_demo(service)["runs"]

    assert len(service.resolved_run_plans.list()) == 4
    assert {run["manifest_digest"] for run in original} == {
        run["manifest_digest"] for run in upgraded
    }
    for run in [*original, *upgraded]:
        reader = service.run_history.artifact_reader(run["run_id"])
        assert reader.verify().valid
        assert reader.manifest().artifact_digest == run["artifact_digest"]


def test_quick_demo_preserves_conflicting_worker_registration(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    user_worker = SystemRegistration(
        system_id="fake-rag",
        adapter_id="custom",
        adapter_factory="example.custom:create_worker_definition",
        python_executable=sys.executable,
    )
    service.systems.register(user_worker)

    with pytest.raises(ValueError, match="fake-rag"):
        run_quick_demo(service)

    assert service.systems.get("fake-rag") == user_worker
    assert service.run_history.list() == []


def test_quick_demo_cannot_run_a_previously_sealed_family(tmp_path: Path) -> None:
    """A separate report excerpt shares provenance with the bundled example."""

    service = PlatformService(PlatformPaths(tmp_path))
    assert service.formal_datasets is not None
    store = curation_store(service)
    source = json.dumps(
        [
            {
                "report_id": "synthetic-evergrove-fy2024",
                "table": {
                    "uid": "another-excerpt",
                    "table": [["Plant", "Region"], ["Kiln", "South"]],
                },
                "questions": [
                    {
                        "uid": "location",
                        "question": "In which region is the kiln?",
                        "answer_type": "span",
                        "answer": ["South"],
                        "scale": "",
                        "derivation": "",
                        "answer_from": "table",
                        "table_cells": [[1, 1]],
                        "rel_paragraphs": [],
                    }
                ],
                "paragraphs": [],
            }
        ]
    ).encode()
    result = import_public_dataset(
        store.formal,
        source=source,
        metadata=PublicSourceMetadata(
            dataset="tatqa",
            revision="test-fixture",
            source_sha256=hashlib.sha256(source).hexdigest(),
            license="Synthetic example",
            distribution_terms="Tests only",
            source_split="test",
            annotations_available=True,
            synthetic=True,
            reviewer="test-custodian",
        ),
    )
    (sealed,) = store.freeze(
        SuiteRequest(
            suite_key="sealed",
            revision=1,
            domain="tatqa",
            split="sealed_test",
            imports=(result,),
        )
    )

    with pytest.raises(ValueError, match="family"):
        run_quick_demo(service)

    assert service.resolved_run_plans.list() == []
    assert service.run_history.list() == []
    assert service.formal_datasets.releases.list() == []
    assert store.verify("sealed", 1, sealed.manifest_digest).pool_key == sealed.pool_key
    with pytest.raises((FileNotFoundError, ValueError)):
        store.verify("quick-demo-qasper", 3)
