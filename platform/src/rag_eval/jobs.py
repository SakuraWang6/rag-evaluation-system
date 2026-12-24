"""Persistent single-supervisor job state machine."""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.run import ExperimentSpec
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.runs.records import RunRecordStateV2, RunRecordStoreV2, RunRecordV2
from rag_eval.storage.atomic import atomic_write_json, exclusive_writer
from rag_eval.storage.history import HistoryEntry, HistoryIndex
from rag_eval.storage.ids import safe_id
from rag_eval.worker.process import terminate_process_group


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


TERMINAL_JOB_STATUSES = {
    JobStatus.CANCELLED,
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.INTERRUPTED,
}


class JobRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: JobStatus
    experiment: ExperimentSpec
    resolved_plan_path: str = Field(min_length=1)
    resolved_plan_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    created_at: datetime
    updated_at: datetime
    run_id: str | None = None
    worker_pid: int | None = Field(default=None, ge=1)
    execution_provider: str = Field(min_length=1)
    error: str | None = None

    def history_entry(self) -> HistoryEntry:
        active = None if self.status in TERMINAL_JOB_STATUSES else self.status.value
        return HistoryEntry(
            self.job_id,
            self.updated_at,
            active_state=active,
            experiment_id=self.experiment.experiment_id if active else None,
        )

    def matches_run(self, record: RunRecordV2) -> bool:
        return (
            self.run_id == record.run_id
            and self.experiment.experiment_id == record.experiment_id
            and self.resolved_plan_path == record.resolved_plan_path
            and self.resolved_plan_digest == record.resolved_plan_digest
        )


_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    JobStatus.QUEUED: {JobStatus.RUNNING, JobStatus.CANCELLED},
    JobStatus.RUNNING: {
        JobStatus.CANCELLING,
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.INTERRUPTED,
    },
    JobStatus.CANCELLING: {
        JobStatus.CANCELLED,
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.INTERRUPTED,
    },
    JobStatus.CANCELLED: set(),
    JobStatus.COMPLETED: set(),
    JobStatus.FAILED: set(),
    JobStatus.INTERRUPTED: set(),
}


class JobStore:
    def __init__(self, root: Path, run_records: RunRecordStoreV2) -> None:
        if run_records is None:
            raise TypeError("run_records is required for Job publication recovery")
        self.root = root
        self.run_records = run_records
        self.root.mkdir(parents=True, exist_ok=True)
        self._writer = root / ".history" / "writer"
        self._history = HistoryIndex(root, lambda: (job.history_entry() for job in self.list()))

    @staticmethod
    def idempotent_job_id(idempotency_key: str) -> str:
        """Derive the stable Job identity owned by one product submission."""

        return uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"rag-eval/evaluation-submission/{idempotency_key}",
        ).hex

    def create(
        self,
        experiment: ExperimentSpec,
        *,
        resolved_plan: ResolvedRunPlanReferenceV2,
        execution_provider: str,
        job_id: str | None = None,
    ) -> JobRecord:
        now = datetime.now(UTC)
        record = JobRecord(
            job_id=job_id or uuid.uuid4().hex,
            status=JobStatus.QUEUED,
            experiment=experiment,
            resolved_plan_path=resolved_plan.path,
            resolved_plan_digest=resolved_plan.digest,
            created_at=now,
            updated_at=now,
            execution_provider=execution_provider,
        )
        with exclusive_writer(self._writer):
            self._write(record)
        return record

    def create_or_get_active(
        self,
        experiment: ExperimentSpec,
        *,
        resolved_plan: ResolvedRunPlanReferenceV2,
        execution_provider: str,
        idempotency_key: str | None = None,
    ) -> JobRecord:
        """Atomically deduplicate retries while one Experiment job is active.

        Browser retries and double submissions must not launch the same frozen
        Experiment twice.  Generic callers may rerun after a terminal job;
        callers that supply a durable submission key always recover the exact
        original Job, including its terminal result.
        """

        with exclusive_writer(self._writer):
            durable_job_id = (
                self.idempotent_job_id(idempotency_key)
                if idempotency_key is not None
                else None
            )
            if durable_job_id is not None:
                path = self.root / f"{safe_id(durable_job_id)}.json"
                if path.is_file():
                    existing = self.get(durable_job_id)
                    if (
                        existing.experiment != experiment
                        or existing.resolved_plan_path != resolved_plan.path
                        or existing.resolved_plan_digest != resolved_plan.digest
                        or existing.execution_provider != execution_provider
                    ):
                        raise ValueError(
                            "job idempotency key is already bound to different immutable inputs"
                        )
                    # Submission retries return their original Job even after
                    # it reached a terminal state.  Only an explicit new
                    # submission may request a rerun.
                    return existing
            active_id = self._history.active_for_experiment(experiment.experiment_id)
            if active_id is not None:
                current = self.get(active_id)
                if (
                    current.status in TERMINAL_JOB_STATUSES
                    or current.experiment != experiment
                    or current.resolved_plan_path != resolved_plan.path
                    or current.resolved_plan_digest != resolved_plan.digest
                    or current.execution_provider != execution_provider
                ):
                    raise ValueError(
                        "active job for Experiment has different immutable inputs"
                    )
                if durable_job_id is not None and current.job_id != durable_job_id:
                    raise ValueError(
                        "an equivalent Experiment is already active under another submission"
                    )
                return current
            return self.create(
                experiment,
                resolved_plan=resolved_plan,
                execution_provider=execution_provider,
                job_id=durable_job_id,
            )

    def get(self, job_id: str) -> JobRecord:
        path = self.root / f"{safe_id(job_id)}.json"
        job = JobRecord.model_validate_json(path.read_text(encoding="utf-8"))
        if job.job_id != job_id:
            raise ValueError("Job record does not match its ID")
        return job

    def active(self) -> list[JobRecord]:
        with exclusive_writer(self._writer):
            return [
                job for identifier in self._history.active_ids()
                if (job := self.get(identifier)).status not in TERMINAL_JOB_STATUSES
            ]

    def page(self, cursor: str | None, limit: int) -> tuple[list[JobRecord], str | None]:
        with exclusive_writer(self._writer):
            ids, next_cursor = self._history.page_ids(cursor, limit)
            return [self.get(identifier) for identifier in ids], next_cursor

    def list(self) -> list[JobRecord]:
        return [
            JobRecord.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(self.root.glob("*.json"))
        ]

    def transition(
        self,
        job_id: str,
        status: JobStatus,
        *,
        run_id: str | None = None,
        worker_pid: int | None = None,
        error: str | None = None,
    ) -> JobRecord:
        with exclusive_writer(self._writer):
            current = self.get(job_id)
            if status not in _TRANSITIONS[current.status]:
                raise ValueError(f"invalid job transition: {current.status} -> {status}")
            updated = current.model_copy(
                update={
                    "status": status,
                    "updated_at": datetime.now(UTC),
                    "run_id": run_id if run_id is not None else current.run_id,
                    "worker_pid": worker_pid
                    if worker_pid is not None
                    else current.worker_pid,
                    "error": error,
                }
            )
            self._write(updated)
            return updated

    def update_worker(self, job_id: str, *, run_id: str, worker_pid: int | None) -> JobRecord:
        with exclusive_writer(self._writer):
            current = self.get(job_id)
            if current.status not in {JobStatus.RUNNING, JobStatus.CANCELLING}:
                raise ValueError("worker metadata can be attached only to an active job")
            updated = current.model_copy(
                update={
                    "run_id": run_id,
                    "worker_pid": worker_pid,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._write(updated)
            return updated

    def claim_next(self) -> JobRecord | None:
        with exclusive_writer(self._writer):
            # A queued Job's updated_at is its creation timestamp until claimed.
            job_id = self._history.oldest(JobStatus.QUEUED.value)
            return self.transition(job_id, JobStatus.RUNNING) if job_id else None

    @contextmanager
    def publication(self, job_id: str) -> Iterator[None]:
        """Serialize the last cancellation check and rename, excluding staging."""
        with exclusive_writer(self._writer):
            job = self.get(job_id)
            if job.status == JobStatus.CANCELLING:
                raise CancelledError
            if job.status != JobStatus.RUNNING:
                raise ValueError("only a running Job may publish an Artifact")
            yield

    def request_cancel(self, job_id: str) -> JobRecord:
        with exclusive_writer(self._writer):
            job = self.get(job_id)
            if job.status == JobStatus.QUEUED:
                return self.transition(job_id, JobStatus.CANCELLED)
            if job.status == JobStatus.RUNNING:
                resolved = self._resolve_run(job)
                if resolved is not None:
                    return resolved
                return self.transition(job_id, JobStatus.CANCELLING)
            return job

    def _resolve_run(self, job: JobRecord) -> JobRecord | None:
        if not job.run_id:
            return None
        try:
            if not job.matches_run(self.run_records.get(job.run_id)):
                raise ValueError("published Run does not belong to this Job")
            record = self.run_records.reconcile_publication(job.run_id)
        except (ValueError, OSError) as exc:
            return self.transition(job.job_id, JobStatus.FAILED, error=str(exc))
        if record.state == RunRecordStateV2.COMPLETED:
            return self.transition(job.job_id, JobStatus.COMPLETED)
        if record.state == RunRecordStateV2.FAILED:
            return self.transition(job.job_id, JobStatus.FAILED, error=record.execution_error)
        if job.status == JobStatus.CANCELLING:
            if record.state != RunRecordStateV2.CANCELLED:
                self.run_records.mark_cancelled(job.run_id)
            return self.transition(job.job_id, JobStatus.CANCELLED)
        return None

    def complete(self, job_id: str, run_id: str) -> JobRecord:
        with exclusive_writer(self._writer):
            job = self.get(job_id)
            if job.status == JobStatus.COMPLETED and job.run_id == run_id:
                return job
            return self.transition(job_id, JobStatus.COMPLETED, run_id=run_id)

    def resolve_error(self, job_id: str, error: str) -> JobRecord:
        """An exception can be a lost acknowledgement of a durable completion."""
        with exclusive_writer(self._writer):
            job = self.get(job_id)
            if job.status in TERMINAL_JOB_STATUSES:
                return job
            return self._finish_stopped(job, JobStatus.FAILED, error)

    def _finish_stopped(self, job: JobRecord, fallback: JobStatus, error: str) -> JobRecord:
        resolved = self._resolve_run(job)
        if resolved is not None:
            return resolved
        if job.status == JobStatus.CANCELLING:
            return self.transition(job.job_id, JobStatus.CANCELLED)
        return self.transition(job.job_id, fallback, error=error)

    def recover(self) -> list[JobRecord]:
        recovered: list[JobRecord] = []
        started = (JobStatus.RUNNING, JobStatus.CANCELLING)
        with exclusive_writer(self._writer):
            candidates = self._history.active_ids(*started)
        for job_id in candidates:
            job = self.get(job_id)
            if job.status not in started:
                continue
            if job.worker_pid is not None:
                terminate_verified_worker(job.worker_pid, job.run_id)
            with exclusive_writer(self._writer):
                current = self.get(job.job_id)
                if current.status in TERMINAL_JOB_STATUSES:
                    continue
                recovered.append(
                    self._finish_stopped(
                        current,
                        JobStatus.INTERRUPTED,
                        "supervisor restarted while job was active",
                    )
                )
        return recovered

    def _write(self, record: JobRecord) -> None:
        with self._history.publishing(record.history_entry()):
            atomic_write_json(
                self.root / f"{safe_id(record.job_id)}.json",
                record.model_dump(mode="json"),
            )


def terminate_verified_worker(pid: int, run_id: str | None) -> bool:
    """Terminate only a PID whose command still identifies this worker/run."""
    if not run_id:
        return False
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
    )
    command = result.stdout.strip()
    if "rag_eval.worker.main" not in command or run_id not in command:
        return False
    return terminate_process_group(pid)
