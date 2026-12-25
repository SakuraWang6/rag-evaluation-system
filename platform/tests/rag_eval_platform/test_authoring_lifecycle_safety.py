"""Lifecycle race protection for mutable benchmark-authoring workspaces."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.models import (
    AnalysisJobPhase,
    AnalysisJobStatus,
    AuthoringAnalysisJob,
    AuthoringDiscoveryJob,
    AuthoringGenerationJob,
    AuthoringQualityAssessmentJob,
    AuthoringState,
    DiscoveryJobPhase,
    DiscoveryJobStatus,
    GenerationJobItem,
    GenerationJobItemState,
    GenerationJobStatus,
    QualityAssessmentJobItem,
)
from rag_eval.authoring.service import AuthoringService
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx


def _persist_active_job(
    authoring: AuthoringService,
    dataset_id: str,
    *,
    kind: str,
    running: bool,
) -> str:
    now = datetime.now(UTC)
    if kind == "analysis":
        job_id = "analysis-active"
        job = AuthoringAnalysisJob(
            job_id=job_id,
            authoring_dataset_id=dataset_id,
            state=(AnalysisJobStatus.RUNNING if running else AnalysisJobStatus.QUEUED),
            phase=(
                AnalysisJobPhase.CANONICALIZING if running else AnalysisJobPhase.QUEUED
            ),
            requested_at=now,
            phase_updated_at=now,
            started_at=now if running else None,
        )
        path = authoring.store.analysis_job_path(dataset_id, job_id)
    elif kind == "discovery":
        job_id = "discovery-active"
        job = AuthoringDiscoveryJob(
            job_id=job_id,
            authoring_dataset_id=dataset_id,
            state=(DiscoveryJobStatus.RUNNING if running else DiscoveryJobStatus.QUEUED),
            phase=(
                DiscoveryJobPhase.AWAITING_MODEL if running else DiscoveryJobPhase.QUEUED
            ),
            requested_at=now,
            started_at=now if running else None,
        )
        path = authoring.store.discovery_job_path(dataset_id, job_id)
    elif kind == "generation":
        job_id = "generation-active"
        job = AuthoringGenerationJob(
            job_id=job_id,
            authoring_dataset_id=dataset_id,
            state=(GenerationJobStatus.RUNNING if running else GenerationJobStatus.QUEUED),
            items=[
                GenerationJobItem(
                    target_id="target-active",
                    state=(
                        GenerationJobItemState.RUNNING
                        if running
                        else GenerationJobItemState.PENDING
                    ),
                )
            ],
            requested_at=now,
            started_at=now if running else None,
        )
        path = authoring.store.generation_job_path(dataset_id, job_id)
    elif kind == "quality":
        job_id = "quality-active"
        job = AuthoringQualityAssessmentJob(
            job_id=job_id,
            authoring_dataset_id=dataset_id,
            state=(GenerationJobStatus.RUNNING if running else GenerationJobStatus.QUEUED),
            items=[
                QualityAssessmentJobItem(
                    candidate_id="candidate-active",
                    state=(
                        GenerationJobItemState.RUNNING
                        if running
                        else GenerationJobItemState.PENDING
                    ),
                )
            ],
            requested_at=now,
            started_at=now if running else None,
        )
        path = authoring.store.quality_job_path(dataset_id, job_id)
    else:  # pragma: no cover - test helper exhaustiveness
        raise AssertionError(kind)
    authoring.store.save_model(path, job)
    return job_id


@pytest.mark.parametrize("kind", ["analysis", "discovery", "generation", "quality"])
@pytest.mark.parametrize("running", [False, True], ids=["queued", "running"])
def test_archive_rejects_every_active_background_job_kind(
    tmp_path: Path, kind: str, running: bool
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    job_id = _persist_active_job(
        authoring,
        dataset.authoring_dataset_id,
        kind=kind,
        running=running,
    )

    with pytest.raises(ValueError, match=f"{kind}:{job_id}"):
        authoring.archive(dataset.authoring_dataset_id)

    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.UPLOADED


def test_delete_rejects_an_active_job_even_for_an_already_archived_workspace(
    tmp_path: Path,
) -> None:
    authoring = AuthoringService(tmp_path / "authoring")
    dataset = authoring.upload_docx(filename="private.docx", payload=mini_docx())
    authoring.store.archive(dataset.authoring_dataset_id)
    job_id = _persist_active_job(
        authoring,
        dataset.authoring_dataset_id,
        kind="generation",
        running=True,
    )

    with pytest.raises(ValueError, match=f"generation:{job_id}"):
        authoring.delete(dataset.authoring_dataset_id)

    assert authoring.get(dataset.authoring_dataset_id).state == AuthoringState.ARCHIVED


def test_archive_and_delete_api_fail_closed_with_conflict_status(tmp_path: Path) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"),
        product_enabled=True,
    )
    assert service.authoring is not None
    dataset = service.authoring.upload_docx(
        filename="private.docx",
        payload=mini_docx(),
    )
    job_id = _persist_active_job(
        service.authoring,
        dataset.authoring_dataset_id,
        kind="analysis",
        running=False,
    )
    client = TestClient(create_app(service, start_supervisor=False))

    archive = client.post(
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}/archive"
    )
    assert archive.status_code == 409
    assert f"analysis:{job_id}" in archive.json()["detail"]

    service.authoring.store.archive(dataset.authoring_dataset_id)
    delete = client.delete(
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}"
    )
    assert delete.status_code == 409
    assert f"analysis:{job_id}" in delete.json()["detail"]


@pytest.mark.parametrize("kind", ["analysis", "discovery", "generation", "quality"])
@pytest.mark.parametrize("running", [False, True], ids=["queued", "running"])
def test_formal_publication_rejects_every_active_background_job_kind(
    tmp_path: Path, kind: str, running: bool
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"),
        product_enabled=True,
    )
    assert service.authoring is not None
    dataset = service.authoring.upload_docx(
        filename="private.docx",
        payload=mini_docx(),
    )
    job_id = _persist_active_job(
        service.authoring,
        dataset.authoring_dataset_id,
        kind=kind,
        running=running,
    )
    client = TestClient(create_app(service, start_supervisor=False))

    response = client.post(
        f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}/formal-releases",
        json={
            "case_ids": ["case-unreachable"],
            "selection_digest": "a" * 64,
            "display_name": "must-not-publish",
            "release_version": "1.0.0",
            "actor": "release-reviewer",
        },
    )

    assert response.status_code == 409
    assert f"{kind}:{job_id}" in response.json()["detail"]
    assert (
        service.authoring.get(dataset.authoring_dataset_id).state
        == AuthoringState.UPLOADED
    )


@pytest.mark.parametrize(
    "terminal_state",
    [AuthoringState.ARCHIVED, AuthoringState.FORMAL_RELEASED],
)
def test_stale_background_state_advance_cannot_revive_terminal_workspace(
    tmp_path: Path, terminal_state: AuthoringState
) -> None:
    authoring = AuthoringService(tmp_path / terminal_state.value / "authoring")
    stale = authoring.analyze(
        authoring.upload_docx(
            filename="private.docx",
            payload=mini_docx(),
        ).authoring_dataset_id
    )
    if terminal_state == AuthoringState.ARCHIVED:
        authoring.store.archive(stale.authoring_dataset_id)
    else:
        authoring.store.save(stale.model_copy(update={"state": terminal_state}))

    authoring.workflow._advance_state(stale, AuthoringState.TARGETS_READY)

    assert authoring.get(stale.authoring_dataset_id).state == terminal_state
