"""I/O bounds at the standalone HTTP and scheduler boundaries."""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.jobs import JobRecord, JobStatus
from rag_eval.runs import ArtifactV2Reader
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_artifact_presentation_v2 import _write_v2_run
from tests.rag_eval_platform.test_jobs_and_api import experiment

JOBS = "/api/v1/jobs"
RUNS = "/api/v1/runs"


def enqueue(service: PlatformService) -> JobRecord:
    return service.jobs.create(
        experiment("synthetic-release"),
        resolved_plan=ResolvedRunPlanReferenceV2(
            path="resolved-run-plans/experiment-1.json", digest="sha256:" + "a" * 64
        ),
        execution_provider="local",
    )


def with_history(tmp_path: Path) -> PlatformService:
    service = PlatformService(PlatformPaths(tmp_path))
    for _ in range(12):
        service.jobs.request_cancel(enqueue(service).job_id)
    return service


def count_reads(root: Path, monkeypatch: pytest.MonkeyPatch) -> Counter[Path]:
    reads: Counter[Path] = Counter()
    open_file = Path.open

    def counted(path, mode="r", *args, **kwargs):
        stream = open_file(path, mode, *args, **kwargs)
        if path.is_relative_to(root) and "r" in mode:
            reads[path] += 1
        return stream

    monkeypatch.setattr(Path, "open", counted)
    return reads


def submit(service: PlatformService, experiment_id: str) -> JobRecord:
    return service.jobs.create_or_get_active(
        experiment("synthetic-release").model_copy(update={"experiment_id": experiment_id}),
        resolved_plan=ResolvedRunPlanReferenceV2(
            path=f"resolved-run-plans/{experiment_id}.json", digest="sha256:" + "a" * 64
        ),
        execution_provider="local",
    )


def test_submissions_read_only_the_matching_active_experiment_across_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    other = PlatformService(service.paths)
    reads = count_reads(service.paths.jobs, monkeypatch)

    jobs = [submit(service, f"experiment-{i}") for i in range(12)]

    assert reads.total() == 0
    assert submit(other, "experiment-0") == jobs[0]
    assert reads == {service.paths.jobs / f"{jobs[0].job_id}.json": 1}


def test_missing_index_row_cannot_duplicate_an_active_job_or_skip_the_queue_head(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    head = submit(service, "head")
    tail = submit(service, "tail")
    index = service.paths.jobs / ".history" / "positions.sqlite3"
    stamp = index.stat()
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("DELETE FROM positions WHERE id = ?", (head.job_id,))
    os.utime(index, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    restarted = PlatformService(service.paths)

    assert submit(restarted, "head") == head
    assert restarted.jobs.claim_next().job_id == head.job_id
    assert service.jobs.claim_next().job_id == tail.job_id
    assert service.jobs.claim_next() is None


def test_corrupted_index_is_rebuilt_once_before_claiming_a_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    queued = submit(service, "queued")
    index = service.paths.jobs / ".history" / "positions.sqlite3"
    index.write_bytes(b"damaged SQLite file")

    assert service.jobs.claim_next().job_id == queued.job_id
    reads = count_reads(service.paths.jobs, monkeypatch)
    restarted = PlatformService(service.paths)
    assert restarted.jobs.claim_next() is None
    assert reads.total() == 0


def test_restart_reconciles_started_jobs_without_reading_the_waiting_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    running = submit(service, "running")
    cancelling = submit(service, "cancelling")
    service.jobs.claim_next()
    service.jobs.claim_next()
    service.jobs.request_cancel(cancelling.job_id)
    queued = [submit(service, f"waiting-{i}") for i in range(12)]
    reads = count_reads(service.paths.jobs, monkeypatch)

    restarted = PlatformService(service.paths)
    recovered = restarted.jobs.recover()

    assert {job.job_id: job.status for job in recovered} == {
        running.job_id: JobStatus.INTERRUPTED,
        cancelling.job_id: JobStatus.CANCELLED,
    }
    assert {path.stem for path in reads} == {running.job_id, cancelling.job_id}
    assert restarted.jobs.claim_next().job_id == queued[0].job_id


def test_active_job_poll_reads_only_current_jobs_across_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    client = TestClient(
        create_app(PlatformService(service.paths), start_supervisor=False)
    )
    running = enqueue(service)
    assert service.jobs.claim_next().job_id == running.job_id
    queued = enqueue(service)
    reads = count_reads(service.paths.jobs, monkeypatch)

    active = client.get(f"{JOBS}/active")

    assert active.status_code == 200
    assert [(job["job_id"], job["status"]) for job in active.json()] == [
        (queued.job_id, "queued"),
        (running.job_id, "running"),
    ]
    assert reads.total() == 2
    service.jobs.request_cancel(queued.job_id)
    service.jobs.request_cancel(running.job_id)
    reads.clear()
    cancelling = client.get(f"{JOBS}/active")
    assert [job["status"] for job in cancelling.json()] == ["cancelling"]
    assert reads.total() == 1
    service.jobs.transition(running.job_id, JobStatus.CANCELLED)
    reads.clear()
    assert client.get(f"{JOBS}/active").json() == []
    assert reads.total() == 0


def test_idle_scheduler_does_not_read_completed_jobs_and_sees_a_new_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    busy = enqueue(service)
    assert service.jobs.claim_next().job_id == busy.job_id
    restarted = PlatformService(service.paths)
    reads = count_reads(service.paths.jobs, monkeypatch)

    assert not restarted.supervisor.run_once()
    assert not restarted.supervisor.run_once()
    assert reads.total() == 0

    queued = enqueue(service)
    another = enqueue(service)
    claimed = restarted.jobs.claim_next()
    assert claimed is not None and claimed.job_id == queued.job_id
    assert all(path.stem in {queued.job_id, another.job_id} for path in reads)


def test_job_history_pages_read_only_requested_records_and_survive_newer_insertions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = with_history(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    expected = sorted(
        service.jobs.list(), key=lambda job: (job.updated_at, job.job_id), reverse=True
    )
    reads = count_reads(service.paths.jobs, monkeypatch)

    first = client.get(JOBS, params={"limit": 5}).json()

    assert reads.total() == 5
    assert first["items"] == [job.model_dump(mode="json") for job in expected[:5]]
    assert first["next_cursor"]
    enqueue(service)
    reads.clear()
    second = client.get(JOBS, params={"cursor": first["next_cursor"]}).json()
    assert second["items"] == [job.model_dump(mode="json") for job in expected[5:]]
    assert second["next_cursor"] is None
    assert reads.total() == 7
    assert client.get(JOBS, params={"limit": 0}).status_code == 422
    assert client.get(JOBS, params={"limit": 101}).status_code == 422
    assert client.get(JOBS, params={"cursor": "../bad"}).status_code == 400


def test_run_pages_order_ties_and_read_each_record_and_shared_plan_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    _write_v2_run(service, "a")
    source = service.run_records.get("a")
    for name in ("b", "d", "c", "e"):
        service.run_records.create(
            run_id=name,
            experiment_id=source.experiment_id,
            resolved_plan=ResolvedRunPlanReferenceV2(
                path=source.resolved_plan_path, digest=source.resolved_plan_digest
            ),
            created_at=source.created_at,
        )
    client = TestClient(
        create_app(PlatformService(service.paths), start_supervisor=False)
    )
    reads = count_reads(service.paths.home, monkeypatch)

    first = client.get(RUNS, params={"limit": 2}).json()

    assert reads.total() == 3
    assert [item["run_id"] for item in first["items"]] == ["e", "d"]
    assert first["items"][0]["system_id"] == "system-under-test"
    assert first["items"][0]["benchmark_release_id"] == "dataset-release-1"
    reads.clear()
    rest = client.get(RUNS, params={"cursor": first["next_cursor"]}).json()
    assert [item["run_id"] for item in rest["items"]] == ["c", "b", "a"]
    assert rest["next_cursor"] is None
    assert reads.total() == 4
    reads.clear()
    single = client.get(f"{RUNS}/a")
    assert single.json() == rest["items"][-1]
    assert reads.total() == 2
    assert client.get(RUNS, params={"cursor": "bad"}).status_code == 400


COMPARISON = "/api/v1/comparisons/validate"
ARMS = {"run_ids": ["run-1", "run-2"], "tier": "task_comparable"}


@pytest.mark.parametrize("operation", ["report", "comparison"])
def test_blocked_artifact_io_does_not_stop_health_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    _write_v2_run(service, "run-1")
    _write_v2_run(service, "run-2")
    open_file = Path.open
    reading = Event()
    resumed = Event()

    def blocked(path, mode="r", *args, **kwargs):
        if path.name == "artifact.json" and "r" in mode:
            reading.set()
            assert resumed.wait(10)
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked)
    with (
        TestClient(create_app(service, start_supervisor=False)) as client,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        if operation == "comparison":
            result = pool.submit(client.post, COMPARISON, json=ARMS)
        else:
            result = pool.submit(client.get, f"{RUNS}/run-1/report")
        try:
            assert reading.wait(10)
            health = pool.submit(client.get, "/api/v1/health")
            ready, _ = wait([health], timeout=1)
        finally:
            resumed.set()
        assert health in ready
        assert health.result().json()["status"] == "ok"
        assert result.result().status_code == 200


def test_case_reads_each_member_once_and_rechecks_same_size_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    run = _write_v2_run(service)
    client = TestClient(create_app(service, start_supervisor=False))
    detail = f"{RUNS}/run-1/cases/case-1"
    path = run / "artifact-v2" / "cases" / "rep-0001-case-1.json"
    stat = path.stat()
    payload = path.read_bytes()
    reads = count_reads(service.paths.home, monkeypatch)

    first = client.get(detail).json()

    assert first["availability"] == "available"
    assert len(reads) == reads.total() == 6
    reads.clear()
    assert client.get(detail).json() == first
    assert reads.total() <= 6
    path.write_bytes(payload.replace(b"case-1", b"case-2"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size
    corrupted = client.get(detail).json()
    assert corrupted["availability"] == "corrupted"
    assert corrupted["artifact_case"] is None


def test_report_renders_the_verified_snapshot_and_rejects_substituted_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    run = _write_v2_run(service)
    client = TestClient(create_app(service, start_supervisor=False))
    url = f"{RUNS}/run-1/report"
    summary = run / "artifact-v2" / "summary.json"
    stat = summary.stat()
    original = summary.read_bytes()
    reads = count_reads(service.paths.home, monkeypatch)

    report = client.get(url)

    assert report.status_code == 200
    assert "Persisted Cases" in report.text
    assert len(reads) == reads.total() == 6
    assert client.get(url).text == report.text
    substituted = tmp_path / "substituted.json"
    substituted.write_bytes(original[:-1] + b" ")
    os.utime(substituted, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    substituted.replace(summary)
    assert summary.stat().st_size == stat.st_size
    assert client.get(url).status_code == 404
    summary.unlink()
    assert client.get(url).status_code == 404


def test_comparison_reuses_each_verified_run_for_both_decision_and_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    _write_v2_run(service, "run-1")
    run = _write_v2_run(service, "run-2")
    client = TestClient(create_app(service, start_supervisor=False))
    reads = count_reads(service.paths.home, monkeypatch)

    decision = client.post(COMPARISON, json=ARMS).json()

    assert decision["compatible"] is True
    assert decision["may_declare_winner"] is False
    assert len(reads) == reads.total() == 12
    assert client.post(COMPARISON, json=ARMS).json() == decision
    case = run / "artifact-v2" / "cases" / "rep-0001-case-1.json"
    case.unlink()
    damaged = client.post(COMPARISON, json=ARMS).json()
    assert damaged["compatible"] is False
    assert damaged["may_declare_winner"] is False
    assert damaged["runs"][1]["summary"]["availability"] == "corrupted"
    assert damaged["runs"][1]["summary"]["summary"] is None


def test_first_page_rebuilds_missing_index_once_from_the_record_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = with_history(tmp_path / "source")
    latest = enqueue(source)
    restored = PlatformService(PlatformPaths(tmp_path / "restored"))
    for path in source.paths.jobs.glob("*.json"):
        shutil.copy2(path, restored.paths.jobs)
    client = TestClient(create_app(restored, start_supervisor=False))
    assert len(client.get(JOBS).json()["items"]) == 13
    reads = count_reads(restored.paths.jobs, monkeypatch)

    assert client.get(f"{JOBS}/active").json() == [latest.model_dump(mode="json")]
    assert reads.total() == 1


def test_history_rejects_replacing_a_member_with_an_external_link(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    run = _write_v2_run(service)
    client = TestClient(create_app(service, start_supervisor=False))
    original = run / "artifact-v2" / "summary.json"
    outside = tmp_path / "copied-summary.json"
    assert client.get(f"{RUNS}/run-1/summary").json()["availability"] == "available"

    original.replace(outside)
    original.symlink_to(outside)

    summary = client.get(f"{RUNS}/run-1/summary").json()
    assert summary["availability"] == "corrupted"
    assert summary["summary"] is None
    assert client.get(f"{RUNS}/run-1/report").status_code == 404


def test_full_artifact_verification_checks_one_consistent_read_per_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    artifact = _write_v2_run(service) / "artifact-v2"
    reader = ArtifactV2Reader(artifact)
    reads = count_reads(artifact, monkeypatch)

    assert reader.verify().valid
    assert len(reads) == reads.total() == 4
    (artifact / "case-index.json").unlink()
    result = reader.verify()
    assert result.valid is False
    assert result.missing == ("case-index.json",)
