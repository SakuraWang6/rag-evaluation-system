"""A standalone job and its verified Run agree at the publication boundary."""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.jobs import JobStatus
from rag_eval.runs import ArtifactV2Reader, RunRecordStateV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_adapter_manifests import DEMO
from tests.rag_eval_platform.test_bundle_v3 import _release_context
from tests.rag_eval_platform.test_executor_integration import require_loopback_bind
from tests.rag_eval_platform.test_resolved_run_plan_v2 import _native_experiment
from tests.rag_eval_platform.test_run_record_v2 import _NativeClient, _NativeProvider


@pytest.fixture
def demo_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[PlatformService, str]:
    require_loopback_bind()
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(DEMO.parent))
    monkeypatch.setenv("RAG_EVAL_DEMO_WORKER_PYTHON", sys.executable)
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    _, formal, release, _, _ = _release_context(tmp_path / "fixture")
    service.formal_datasets = service.executor.benchmark_service = formal
    client = TestClient(create_app(service, start_supervisor=False))
    profiles = client.get("/api/v1/product/profiles").json()
    demo = next(profile for profile in profiles if profile["profile_id"] == "demo")
    ids = {key: demo[key] for key in ("system_id", "profile_id", "profile_version")}
    saved = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                **ids,
                "display_name": demo["display_name"],
                "logical_endpoint_ref": demo["default_logical_endpoint"],
            }
        },
    )
    assert saved.status_code == 200, saved.text
    tested = client.post("/api/v1/product/systems/fake-rag/test")
    assert tested.json()["status"] == "passed", tested.text
    drafts = "/api/v1/product/evaluation-drafts"
    draft = client.post(drafts, json={**ids, "dataset_release_id": release.release_id})
    assert draft.status_code == 200, draft.text
    url = f"{drafts}/{draft.json()['draft_id']}"
    preview = client.get(f"{url}/preview")
    assert preview.status_code == 200, preview.text
    result = client.post(
        f"{url}/finalize", json={"preview_digest": preview.json()["preview_digest"]}
    )
    assert result.status_code == 200, result.text
    return service, result.json()["job"]["job_id"]


def test_cancel_after_atomic_publication_recovers_verified_completion(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    callbacks = []
    service.supervisor.on_run_completed = callbacks.append
    replace = os.replace
    replies = []

    def cancel_after_install(source, target):
        replace(source, target)
        if Path(target).name == "artifact-v2":
            replies.append(service.jobs.request_cancel(job_id).status)

    monkeypatch.setattr(os, "replace", cancel_after_install)
    assert service.supervisor.run_once()
    job = service.jobs.get(job_id)
    assert job.run_id
    artifact = ArtifactV2Reader(service.paths.runs / job.run_id / "artifact-v2")
    assert artifact.verify().valid
    assert service.run_records.get(job.run_id).state == RunRecordStateV2.COMPLETED
    assert job.status == JobStatus.COMPLETED, job.error
    assert replies == [JobStatus.COMPLETED]
    assert callbacks == [job.run_id]


def test_cancellation_during_staging_prevents_publication(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    client = TestClient(create_app(service, start_supervisor=False))
    callbacks = []
    service.supervisor.on_run_completed = callbacks.append
    replace = os.replace
    replies = []

    def cancel_at_manifest(source, target):
        replace(source, target)
        if Path(target).name == "artifact.json":
            replies.append(
                client.post(f"/api/v1/jobs/{job_id}/cancel").json()["status"]
            )

    monkeypatch.setattr(os, "replace", cancel_at_manifest)
    assert service.supervisor.run_once()
    assert replies == ["cancelling"]
    job = service.jobs.get(job_id)
    assert job.status == JobStatus.CANCELLED
    assert job.run_id
    assert service.run_records.get(job.run_id).state == RunRecordStateV2.CANCELLED
    assert not (service.paths.runs / job.run_id / "artifact-v2").exists()
    assert callbacks == []


class PowerLoss(BaseException):
    """Simulate loss of the process after a successful filesystem operation."""


def _crash_after(service, monkeypatch, cut: str) -> None:
    replace = os.replace

    def lose_power(source, target):
        replace(source, target)
        target = Path(target)
        if cut == "publication" and target.name == "artifact-v2":
            raise PowerLoss
        if cut == "completion" and target.name == "run-record.json":
            record = service.run_records.get(target.parent.name)
            if record.state == RunRecordStateV2.COMPLETED:
                raise PowerLoss

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", lose_power)
        with pytest.raises(PowerLoss):
            service.supervisor.run_once()


@pytest.mark.parametrize("cut", ["publication", "completion"])
def test_restart_finishes_published_artifact_without_a_worker(
    demo_job, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    service, job_id = demo_job
    callbacks = []
    service.supervisor.on_run_completed = callbacks.append
    _crash_after(service, monkeypatch, cut)
    interrupted = service.jobs.get(job_id)
    assert interrupted.status == JobStatus.RUNNING
    assert interrupted.run_id
    for _ in range(2):
        restarted = PlatformService(service.paths)
        restarted.supervisor.on_run_completed = callbacks.append
        with restarted.supervisor:
            job = restarted.jobs.get(job_id)
            assert job.status == JobStatus.COMPLETED, job.error
            assert job.run_id == interrupted.run_id
            assert (
                restarted.run_records.get(job.run_id).state
                == RunRecordStateV2.COMPLETED
            )
        assert len(restarted.run_records.list()) == 1
    assert callbacks == [interrupted.run_id]


def test_acknowledgement_error_after_install_cannot_fail_a_valid_publication(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    replace = os.replace
    callbacks = []
    service.supervisor.on_run_completed = callbacks.append

    def lose_acknowledgement(source, target):
        replace(source, target)
        if Path(target).name == "artifact-v2":
            raise OSError("publication acknowledgement failed")

    monkeypatch.setattr(os, "replace", lose_acknowledgement)
    assert service.supervisor.run_once()
    job = service.jobs.get(job_id)
    assert job.status == JobStatus.COMPLETED, job.error
    assert job.run_id
    assert service.run_records.get(job.run_id).state == RunRecordStateV2.COMPLETED
    assert callbacks == [job.run_id]


def test_recovery_isolates_a_corrupt_publication_and_keeps_the_supervisor_available(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    _crash_after(service, monkeypatch, "publication")
    run_id = service.jobs.get(job_id).run_id
    assert run_id
    artifact = service.paths.runs / run_id / "artifact-v2"
    (artifact / "artifact.json").write_text("{}", encoding="utf-8")
    restarted = PlatformService(service.paths)
    callbacks = []
    restarted.supervisor.on_run_completed = callbacks.append
    with restarted.supervisor:
        job = restarted.jobs.get(job_id)
        assert job.status == JobStatus.FAILED
        assert "verification" in job.error
        assert restarted.run_records.get(run_id).state == RunRecordStateV2.FAILED
    assert callbacks == []


def test_another_api_instance_cannot_cancel_inside_the_commit(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    other = PlatformService(service.paths)
    entered = Event()
    replace = os.replace
    replies = []

    def cancel():
        entered.set()
        return other.jobs.request_cancel(job_id)

    with ThreadPoolExecutor(max_workers=1) as pool:

        def pause_before_install(source, target):
            if Path(target).name == "artifact-v2":
                replies.append(pool.submit(cancel))
                assert entered.wait(10)
                # An unprotected writer can finish before the rename is released.
                wait(replies, timeout=0.5)
            replace(source, target)

        monkeypatch.setattr(os, "replace", pause_before_install)
        assert service.supervisor.run_once()
    assert len(replies) == 1
    assert replies[0].result().status == JobStatus.COMPLETED
    job = service.jobs.get(job_id)
    assert job.status == JobStatus.COMPLETED, job.error
    assert job.run_id
    assert service.run_records.get(job.run_id).state == RunRecordStateV2.COMPLETED


def test_lost_job_acknowledgement_notifies_once_after_verification(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, job_id = demo_job
    replace = os.replace
    callbacks = []
    service.supervisor.on_run_completed = callbacks.append

    def lose_job_ack(source, target):
        replace(source, target)
        if (
            Path(target).name == f"{job_id}.json"
            and service.jobs.get(job_id).status == JobStatus.COMPLETED
        ):
            raise OSError("lost completion acknowledgement")

    monkeypatch.setattr(os, "replace", lose_job_ack)
    assert service.supervisor.run_once()
    job = service.jobs.get(job_id)
    assert job.status == JobStatus.COMPLETED
    assert job.run_id
    with service.supervisor:
        assert callbacks == [job.run_id]


@pytest.mark.parametrize("cut", ["cancel_requested", "run_cancelled"])
def test_restart_converges_a_prepublication_cancellation(
    demo_job, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    service, job_id = demo_job
    replace = os.replace

    def lose_power(source, target):
        replace(source, target)
        target = Path(target)
        if target.name == "artifact.json":
            service.jobs.request_cancel(job_id)
            if cut == "cancel_requested":
                raise PowerLoss
        if (
            target.name == "run-record.json"
            and service.run_records.get(target.parent.name).state
            == RunRecordStateV2.CANCELLED
        ):
            raise PowerLoss

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", lose_power)
        with pytest.raises(PowerLoss):
            service.supervisor.run_once()
    restarted = PlatformService(service.paths)
    callbacks = []
    restarted.supervisor.on_run_completed = callbacks.append
    with restarted.supervisor:
        job = restarted.jobs.get(job_id)
        assert job.status == JobStatus.CANCELLED
        assert job.run_id
        assert restarted.run_records.get(job.run_id).state == RunRecordStateV2.CANCELLED
    assert callbacks == []


def test_run_is_recoverable_even_when_the_worker_has_no_host_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, spec, benchmark = _native_experiment(tmp_path)
    worker = _NativeClient(adapter_id=spec.adapter_id, system_id=spec.system_id)
    service.supervisor.providers = SimpleNamespace(
        get=lambda _: _NativeProvider(worker)
    )
    job = service.queue_new_public_experiment(spec)
    _crash_after(service, monkeypatch, "publication")

    restarted = PlatformService(service.paths)
    with restarted.supervisor:
        completed = restarted.jobs.get(job.job_id)
        assert completed.status == JobStatus.COMPLETED
        assert completed.run_id is not None
        assert completed.worker_pid is None
        assert worker.query_count == len(benchmark.cases)


def test_a_verified_artifact_from_another_run_cannot_repair_this_job(
    demo_job, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, first_id = demo_job
    assert service.supervisor.run_once()
    first = service.jobs.get(first_id)
    assert first.run_id
    second = service.queue_new_public_experiment(first.experiment)
    _crash_after(service, monkeypatch, "publication")
    second_run = service.jobs.get(second.job_id).run_id
    assert second_run

    first_artifact = service.paths.runs / first.run_id / "artifact-v2"
    second_artifact = service.paths.runs / second_run / "artifact-v2"
    second_artifact.rename(second_artifact.with_name("quarantine"))
    first_artifact.rename(second_artifact)
    assert ArtifactV2Reader(second_artifact).verify().valid
    restarted = PlatformService(service.paths)
    with restarted.supervisor:
        job = restarted.jobs.get(second.job_id)
        assert job.status == JobStatus.FAILED
        assert "another Run" in job.error
        assert restarted.run_records.get(second_run).state == RunRecordStateV2.FAILED
