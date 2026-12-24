"""Concurrent discovery and human decisions share one target history."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnalysisJobPhase,
    AuthoringDataset,
    AuthoringState,
    DiscoveryJobPhase,
    DiscoveryJobStatus,
    DiscoveryMethod,
)
from rag_eval.authoring.quality import AdmissionState, AssessmentResult
from rag_eval.authoring.service import AuthoringService
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx


def _analyzed(authoring: AuthoringService) -> AuthoringDataset:
    uploaded = authoring.upload_docx(filename="source.docx", payload=mini_docx())
    return authoring.analyze(uploaded.authoring_dataset_id)


def test_accepted_correction_survives_discovery_final_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = PlatformService(PlatformPaths(tmp_path), product_enabled=True)
    authoring = platform.authoring
    assert authoring is not None
    dataset = _analyzed(authoring)
    dataset_id = dataset.authoring_dataset_id
    workflow = authoring.workflow
    initial = workflow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    original = next(item for item in initial if item.generation_eligible)
    job = workflow.create_discovery_job(dataset, provider=DiscoveryMethod.RULE)
    progress = authoring.store.discovery_job_path(dataset_id, job.job_id)
    ready, release = Event(), Event()
    replace = os.replace

    def pause_at_commit(source, dest):
        replace(source, dest)
        if (
            dest == progress
            and workflow.get_discovery_job(dataset, job.job_id).phase
            == DiscoveryJobPhase.SAVING_RESULTS
        ):
            ready.set()
            assert release.wait(10)

    monkeypatch.setattr(os, "replace", pause_at_commit)
    path = f"/api/v1/authoring/datasets/{dataset_id}/targets"
    client = TestClient(create_app(platform, start_supervisor=False))
    with ThreadPoolExecutor(max_workers=1) as pool:
        discovery = pool.submit(workflow.run_discovery_job, dataset, job_id=job.job_id)
        try:
            assert ready.wait(10)
            response = client.post(
                f"{path}/{original.target_id}/revisions",
                json={"reviewer": "editor", "reason": "revise target coverage"},
            )
            assert response.status_code == 201, response.text
            successor = response.json()["successor"]["target_id"]
            admitted = client.post(
                f"{path}/admission-reviews/batch",
                json={
                    "target_ids": [successor],
                    "reviewer": "peer",
                    "reason": "checked",
                },
            )
            assert admitted.status_code == 200, admitted.text
        finally:
            release.set()
        completed = discovery.result(timeout=10)
    assert completed.state == DiscoveryJobStatus.COMPLETED
    latest = {t.target_id: t for t in workflow.list_targets(dataset)}
    assert successor in latest
    assert latest[successor].generation_eligible
    assert latest[successor].admission_assessments[-1].assessor_identity == "peer"
    assert latest[original.target_id].superseded_by_target_id == successor
    assert not latest[original.target_id].generation_eligible
    assert completed.target_count == len(initial) + 1


def test_initial_rule_snapshot_and_correction_from_another_service_serialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = AuthoringService(tmp_path)
    editor = AuthoringService(tmp_path)
    dataset = _analyzed(authoring)
    dataset_id = dataset.authoring_dataset_id
    flow = authoring.workflow
    initial = flow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    original = next(item for item in initial if item.generation_eligible)
    path = authoring.store.target_path(dataset_id)
    saving, release, editing, committed = Event(), Event(), Event(), Event()
    replace = os.replace

    def pause_rule_save(source, dest):
        if dest == path and not saving.is_set():
            saving.set()
            assert release.wait(10)
        replace(source, dest)

    def correct():
        editing.set()
        result = editor.workflow.create_target_revision(
            dataset, target_id=original.target_id, reviewer="peer", reason="new scope"
        )
        committed.set()
        return result

    def proposals(url, **kwargs):
        assert committed.wait(10), "model I/O must not block human edits"
        return httpx.Response(
            200, json={"response": '{"targets":[]}'}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(os, "replace", pause_rule_save)
    monkeypatch.setattr(httpx, "post", proposals)
    with ThreadPoolExecutor(max_workers=2) as pool:
        discovery = pool.submit(
            flow.discover_targets, dataset, provider=DiscoveryMethod.OLLAMA
        )
        try:
            assert saving.wait(10)
            correction = pool.submit(correct)
            assert editing.wait(10)
            # An unlocked writer can finish inside the pending rename window.
            committed.wait(0.5)
        finally:
            release.set()
        _, successor = correction.result(timeout=10)
        discovery.result(timeout=10)
    current = {item.target_id: item for item in flow.list_targets(dataset)}
    assert current[original.target_id].superseded_by_target_id == successor.target_id
    assert not current[original.target_id].generation_eligible
    assert current[successor.target_id] == successor


def test_recreating_manual_target_cannot_restart_its_revision_history(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path)
    dataset = _analyzed(authoring)
    flow = authoring.workflow
    original = next(
        item
        for item in flow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
        if item.generation_eligible
    )

    def create():
        return flow.create_target(
            dataset,
            capability=original.capability,
            source_object_ids=original.source_object_ids,
            primary_object_ids=original.primary_object_ids,
            context_object_ids=original.context_object_ids,
            retrieval_route=original.retrieval_route,
        )

    manual = create()
    if not manual.generation_eligible:
        flow.batch_admit_targets(
            dataset, target_ids=[manual.target_id], reviewer="peer", reason="verified"
        )
    superseded, successor = flow.create_target_revision(
        dataset, target_id=manual.target_id, reviewer="editor", reason="correct scope"
    )
    assert create() == superseded
    current = {item.target_id: item for item in flow.list_targets(dataset)}
    assert current[manual.target_id] == superseded
    assert current[successor.target_id] == successor


def test_discovery_rejects_an_existing_id_without_a_matching_revision(
    tmp_path: Path,
) -> None:
    platform = PlatformService(PlatformPaths(tmp_path), product_enabled=True)
    authoring = platform.authoring
    assert authoring is not None
    dataset = _analyzed(authoring)
    dataset_id = dataset.authoring_dataset_id
    flow = authoring.workflow
    flow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    snapshot = authoring.store.target_path(dataset_id)
    records = json.loads(snapshot.read_bytes())
    item = records["targets"][0]
    item.update(
        primary_object_ids=[],
        context_object_ids=[],
        target_revision_digest=None,
        admission_assessments=[],
    )
    snapshot.write_text(json.dumps(records))
    before = flow.list_targets(dataset)

    response = TestClient(create_app(platform, start_supervisor=False)).post(
        f"/api/v1/authoring/datasets/{dataset_id}/targets/discover",
        json={"provider": "rule"},
    )
    assert response.status_code == 409
    assert item["target_id"] in response.json()["detail"]
    assert flow.list_targets(dataset) == before


def test_reassessment_detects_a_newer_decision_before_replacing_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform = PlatformService(PlatformPaths(tmp_path), product_enabled=True)
    authoring = platform.authoring
    assert authoring is not None
    dataset = _analyzed(authoring)
    dataset_id = dataset.authoring_dataset_id
    flow = authoring.workflow
    targets = flow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    terminal = next(item for item in targets if item.generation_eligible)
    snapshot = authoring.store.target_path(dataset_id)
    records = json.loads(snapshot.read_bytes())
    other = next(t for t in records["targets"] if t["target_id"] != terminal.target_id)
    other["admission_assessments"] = []
    snapshot.write_text(json.dumps(records))

    read_text = Path.read_text
    loaded, release = Event(), Event()

    def delayed_read(path, *args, **kwargs):
        value = read_text(path, *args, **kwargs)
        if path == snapshot and not loaded.is_set():
            loaded.set()
            assert release.wait(10)
        return value

    monkeypatch.setattr(Path, "read_text", delayed_read)
    path = f"/api/v1/authoring/datasets/{dataset_id}/targets"
    client = TestClient(create_app(platform, start_supervisor=False))
    with ThreadPoolExecutor(max_workers=1) as pool:
        reassessment = pool.submit(client.post, f"{path}/reassess")
        try:
            assert loaded.wait(10)
            _, successor = flow.create_target_revision(
                dataset, target_id=terminal.target_id, reviewer="peer", reason="correct"
            )
        finally:
            release.set()
        assert reassessment.result(timeout=10).status_code == 409
    assert successor in flow.list_targets(dataset)


@pytest.mark.parametrize("batch", [False, True])
def test_target_review_and_concurrent_correction_both_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    authoring = AuthoringService(tmp_path)
    dataset = _analyzed(authoring)
    flow = authoring.workflow
    initial = flow.discover_targets(dataset, provider=DiscoveryMethod.RULE)
    active = next(t for t in initial if t.generation_eligible)
    pending = next(t for t in initial if t.admission_state == AdmissionState.PENDING)
    path = authoring.store.target_path(dataset.authoring_dataset_id)
    saving, release = Event(), Event()
    replace = os.replace

    def pause_review(source, dest):
        if dest == path and not saving.is_set():
            saving.set()
            assert release.wait(10)
        replace(source, dest)

    def approve():
        if batch:
            return flow.batch_admit_targets(
                dataset,
                target_ids=[pending.target_id],
                reviewer="peer",
                reason="checked",
            )[0]
        return flow.review_target_admission(
            dataset,
            target_id=pending.target_id,
            decision=AssessmentResult.PASS,
            reviewer="peer",
            reason="checked",
        )

    monkeypatch.setattr(os, "replace", pause_review)
    with ThreadPoolExecutor(max_workers=2) as pool:
        approval = pool.submit(approve)
        try:
            assert saving.wait(10)
            correction = pool.submit(
                flow.create_target_revision,
                dataset,
                target_id=active.target_id,
                reviewer="editor",
                reason="correct",
            )
            wait([correction], timeout=0.5)
        finally:
            release.set()
        admitted = approval.result(timeout=10)
        superseded, successor = correction.result(timeout=10)
    latest = flow.list_targets(dataset)
    assert admitted in latest and superseded in latest and successor in latest


@pytest.mark.parametrize("aborted", [False, True])
def test_synchronous_analysis_cannot_reopen_an_archived_workspace(
    tmp_path: Path, aborted: bool
) -> None:
    authoring = AuthoringService(tmp_path)
    dataset_id = authoring.upload_docx(
        filename="archived.docx", payload=mini_docx()
    ).authoring_dataset_id

    def during_analysis(phase: AnalysisJobPhase, detail: str) -> None:
        if phase == AnalysisJobPhase.SAVING:
            AuthoringService(tmp_path).archive(dataset_id)
            if aborted:
                raise ValueError("analysis aborted")

    with pytest.raises(ValueError, match="analysis aborted" if aborted else "changed"):
        authoring.analyze(dataset_id, on_progress=during_analysis)
    assert authoring.get(dataset_id).state == AuthoringState.ARCHIVED
