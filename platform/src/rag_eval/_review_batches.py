"""Durable, per-axis semantic review batches for the standalone API.

A short SQLite write transaction serializes each status transition. A second
SQLite reservation belongs to the executor until it publishes a terminal
state. Losing a process releases that reservation even after an abrupt exit.
Provider calls hold no status transaction or adjudication ledger lock.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.storage.ids import safe_id

if TYPE_CHECKING:
    from rag_eval.reviews import (
        AnswerSupportReviewStore,
        CaseReviewStore,
        SemanticAnswerReviewer,
        SemanticAnswerSupportReviewer,
    )
    from rag_eval.runs.models import RunArtifactCaseV2


class ReviewConflict(ValueError):
    """The request conflicts with a persisted or in-progress review."""


class _IndividualReviewBusy(ReviewConflict):
    """The batch must wait until a single-case proposal releases its claim."""


class SemanticReviewError(RuntimeError):
    """A model proposal could not be obtained or validated."""


class ModelResponseError(SemanticReviewError):
    """A fixed, public response-validation message without model-supplied text."""


class SemanticReviewRunState(StrEnum):
    NOT_STARTED = "not_started"
    NOT_CONFIGURED = "not_configured"
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    SKIPPED = "skipped"


State = SemanticReviewRunState
_ACTIVE = {State.QUEUED, State.RUNNING, State.CANCELLING}
_RETRYABLE = {State.CANCELLED, State.COMPLETED_WITH_ERRORS}


class SemanticReviewRunStatus(BaseModel):
    """Public progress for the current pass, separate from all case decisions."""

    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    run_id: str = Field(min_length=1)
    batch_id: int | None = Field(default=None, ge=1)
    state: State = State.NOT_STARTED
    candidate_count: int = Field(default=0, ge=0)
    processed_count: int = Field(default=0, ge=0)
    adjudicated_count: int = Field(default=0, ge=0)
    needs_human_count: int = Field(default=0, ge=0)
    error_count: int = Field(default=0, ge=0)
    cancel_requested: bool = False
    detail: str | None = Field(default=None, max_length=1200)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def check_progress(self) -> SemanticReviewRunStatus:
        if (
            self.processed_count > self.candidate_count
            or self.adjudicated_count > self.processed_count
            or self.needs_human_count > self.processed_count
        ):
            raise ValueError("inconsistent semantic-review progress")
        return self

    def api_view(self) -> dict[str, object]:
        return self.model_dump(mode="json")


class Submission(NamedTuple):
    status: SemanticReviewRunStatus
    accepted: bool


def _reserve(path: Path, *, timeout: float = 0) -> sqlite3.Connection | None:
    """Acquire a stable sibling reservation, shareable with one worker thread."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
    try:
        lock.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        lock.close()
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            return None
        raise
    return lock


@contextmanager
def review_lock(path: Path, *, proposal: bool = False) -> Iterator[None]:
    """Keep model exclusion independent of human access to the JSON ledger."""
    if proposal:
        lock = _reserve(path.with_suffix(".proposal"))
        if lock is None:
            raise ReviewConflict("a semantic proposal is already in progress")
    else:
        lock = _reserve(path.with_suffix(".lock"), timeout=10)
        if lock is None:
            raise ReviewConflict("review ledger is busy, retry the submission")
    with closing(lock):
        yield


class _Outcome(NamedTuple):
    state: str
    error: str | None = None


def _decision(record) -> _Outcome:
    latest = record.latest_human or record.latest
    if latest is None:
        return _Outcome("error", "model result missing after interruption")
    if latest.source == "human":
        return _Outcome("skipped")
    return _Outcome("uncertain" if latest.verdict == "needs_review" else "judged")


class _Batch:
    """One transaction on a single run and axis. Only safe error labels persist."""

    def __init__(self, db: sqlite3.Connection, run_id: str):
        self.db = db
        self.run_id = run_id
        db.execute(
            "CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY, status TEXT NOT NULL)"
        )
        db.execute("""
            CREATE TABLE IF NOT EXISTS candidates(
                batch INTEGER NOT NULL, position INTEGER NOT NULL,
                case_id TEXT NOT NULL, repetition INTEGER NOT NULL,
                digest TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                error TEXT, PRIMARY KEY(batch,position), UNIQUE(batch,case_id,repetition)
            )
        """)
        row = db.execute(
            "SELECT id,status FROM batches ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            self.batch_id = None
            self.status = SemanticReviewRunStatus(run_id=run_id)
        else:
            self.batch_id, raw = row
            # The row ID is the generation token for this Run and axis.
            self.status = SemanticReviewRunStatus.model_validate_json(raw).model_copy(
                update={"batch_id": self.batch_id}
            )
            if self.status.run_id != run_id:
                raise ReviewConflict("batch belongs to a different Run")

    def create(
        self,
        status: SemanticReviewRunStatus,
        cases: list[RunArtifactCaseV2] | None = None,
    ) -> SemanticReviewRunStatus:
        self.batch_id = self.db.execute(
            "INSERT INTO batches(status) VALUES (?)",
            (status.model_dump_json(exclude={"batch_id"}),),
        ).lastrowid
        self.status = status.model_copy(update={"batch_id": self.batch_id})
        if cases:
            self.db.executemany(
                "INSERT INTO candidates(batch,position,case_id,repetition,digest) VALUES (?,?,?,?,?)",
                (
                    (self.batch_id, i, c.case_id, c.repetition, c.case_digest)
                    for i, c in enumerate(cases)
                ),
            )
        return self.status

    def can_start(
        self, *, automatic: bool, resume_id: int | None, retry_of: int | None
    ) -> bool:
        state = self.status.state
        if resume_id is not None:
            return self.batch_id == resume_id and state in _ACTIVE
        if automatic:
            return state == State.NOT_STARTED
        if retry_of is not None:
            return state in _RETRYABLE and self.batch_id == retry_of
        # A late duplicate must not retry even a very fast provider failure.
        return state in {State.NOT_STARTED, State.NOT_CONFIGURED} or state in _ACTIVE

    def check_proposal(self, case: RunArtifactCaseV2, batch_id: int | None) -> None:
        claim = None
        if self.status.state in _ACTIVE:
            claim = self.db.execute(
                """
                SELECT state FROM candidates
                WHERE batch=? AND case_id=? AND repetition=? AND state IN ('pending','calling')
                """,
                (self.batch_id, case.case_id, case.repetition),
            ).fetchone()
        if batch_id is None:
            if claim is not None:
                raise ReviewConflict("an active batch is reviewing this case")
        elif batch_id != self.batch_id or claim != ("calling",):
            raise ReviewConflict("case is not assigned to this semantic review batch")

    def update(self, **changes: object) -> SemanticReviewRunStatus:
        self.status = SemanticReviewRunStatus.model_validate(
            {**self.status.model_dump(), **changes}
        )
        self.db.execute(
            "UPDATE batches SET status=? WHERE id=?",
            (self.status.model_dump_json(exclude={"batch_id"}), self.batch_id),
        )
        return self.status

    def begin_case(self, case: RunArtifactCaseV2) -> None:
        # Commit the in-flight marker *before* a possible external side effect.
        row = self.db.execute(
            """
            UPDATE candidates SET state='calling'
            WHERE batch=? AND position=? AND case_id=? AND repetition=?
              AND digest=? AND state='pending'
        """,
            (
                self.batch_id,
                self.status.processed_count,
                case.case_id,
                case.repetition,
                case.case_digest,
            ),
        )
        if row.rowcount != 1:
            raise ReviewConflict("candidate differs from the review batch")
        if self.status.state == State.QUEUED:
            self.update(
                state=State.RUNNING,
                started_at=datetime.now(UTC),
                detail="the local semantic-review model is adjudicating answers",
            )

    def record(self, outcome: _Outcome) -> None:
        current = self.status
        row = self.db.execute(
            """
            UPDATE candidates SET state=?,error=?
            WHERE batch=? AND position=? AND state='calling'
        """,
            (outcome.state, outcome.error, self.batch_id, current.processed_count),
        )
        if row.rowcount != 1:
            raise ReviewConflict("semantic-review candidate is not in flight")
        self.update(
            processed_count=current.processed_count + 1,
            adjudicated_count=current.adjudicated_count
            + int(outcome.state in {"judged", "uncertain"}),
            needs_human_count=current.needs_human_count
            + int(outcome.state in {"uncertain", "error"}),
            error_count=current.error_count + int(outcome.state == "error"),
            detail=outcome.error or current.detail,
        )

    def reconcile(self, store: CaseReviewStore | AnswerSupportReviewStore) -> None:
        """Check whether the decision committed before the previous owner died."""
        row = self.db.execute(
            """
            SELECT case_id,repetition,digest FROM candidates
            WHERE batch=? AND position=? AND state='calling'
        """,
            (self.batch_id, self.status.processed_count),
        ).fetchone()
        if row is None:
            return
        case_id, repetition, digest = row
        try:
            outcome = _decision(
                store.get(self.run_id, case_id, repetition, artifact_case_digest=digest)
            )
        except (OSError, ValueError):
            outcome = _Outcome(
                "error", "interrupted review could not verify its decision"
            )
        # A missing receipt is ambiguous. Never repeat this call automatically.
        self.record(outcome)

    def remaining(self, cases: list[RunArtifactCaseV2]) -> list[RunArtifactCaseV2]:
        indexed = {(case.case_id, case.repetition): case for case in cases}
        pending = []
        rows = self.db.execute(
            """
            SELECT case_id,repetition,digest FROM candidates
            WHERE batch=? AND state='pending' ORDER BY position
        """,
            (self.batch_id,),
        )
        for case_id, repetition, digest in rows:
            case = indexed.get((case_id, repetition))
            if case is None or case.case_digest != digest:
                raise ReviewConflict("review queue does not match completed cases")
            pending.append(case)
        if len(pending) != self.status.candidate_count - self.status.processed_count:
            raise ReviewConflict("incomplete semantic-review queue")
        return pending

    def finish(
        self, *, cancel: bool = False, failure: str | None = None
    ) -> SemanticReviewRunStatus:
        current = self.status
        if cancel or current.cancel_requested or current.state == State.CANCELLING:
            return self.update(
                state=State.CANCELLED,
                cancel_requested=True,
                completed_at=datetime.now(UTC),
                detail="semantic review cancelled. Completed decisions were retained.",
            )
        if not failure and current.processed_count < current.candidate_count:
            failure = (
                "semantic review was interrupted. Retry undecided cases explicitly."
            )
        if failure or current.error_count:
            return self.update(
                state=State.COMPLETED_WITH_ERRORS,
                completed_at=datetime.now(UTC),
                error_count=max(current.error_count, 1),
                detail=failure or current.detail,
            )
        return self.update(
            state=State.COMPLETED,
            completed_at=datetime.now(UTC),
            detail="semantic review completed with cases left for human confirmation"
            if current.needs_human_count
            else "semantic review completed",
        )


@contextmanager
def _transition(path: Path) -> Iterator[_Batch]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        try:
            db.execute("BEGIN IMMEDIATE")
            yield _Batch(db, path.stem)
        except sqlite3.Error as exc:
            raise ReviewConflict("semantic-review storage is unavailable") from exc


class ReviewBatchStore:
    """One queue per Run in each review ledger's own directory."""

    root: Path

    def _review_run_path(self, run_id: str) -> Path:
        return self.root / "_runs" / f"{safe_id(run_id)}.sqlite3"

    def _path(self, run_id: str, case_id: str, repetition: int) -> Path:
        return (
            self.root
            / safe_id(run_id)
            / f"rep-{repetition:04d}-{safe_id(case_id)}.json"
        )

    @contextmanager
    def reserve_proposal(
        self, run_id: str, case: RunArtifactCaseV2, *, batch_id: int | None
    ) -> Iterator[None]:
        """Admit a single proposal or a queued candidate under the same gate."""
        ledger = self._path(run_id, case.case_id, case.repetition)
        with ExitStack() as stack:
            with _transition(self._review_run_path(run_id)) as batch:
                batch.check_proposal(case, batch_id)
                stack.enter_context(review_lock(ledger, proposal=True))
            # Retain only the per-case proposal reservation during the model call.
            yield

    def check_individual_reviews(
        self, run_id: str, cases: list[RunArtifactCaseV2]
    ) -> None:
        """Called inside admission, which also gates all new single-case calls."""
        for case in cases:
            ledger = self._path(run_id, case.case_id, case.repetition)
            proposal = ledger.with_suffix(".proposal")
            if not proposal.exists() or ledger.exists():
                continue
            lock = _reserve(proposal)
            if lock is None:
                raise _IndividualReviewBusy(
                    "an individual semantic review is in progress, retry when it finishes"
                )
            lock.close()

    def review_run_status(self, run_id: str) -> SemanticReviewRunStatus:
        path = self._review_run_path(run_id)
        if not path.exists():
            return SemanticReviewRunStatus(run_id=run_id)
        with _transition(path) as batch:
            if batch.status.state in _ACTIVE:
                owner = _reserve(path.with_suffix(".owner"))
                if owner is not None:
                    with closing(owner):
                        batch.reconcile(self)
                        return batch.finish()
            return batch.status

    def save_review_run_status(
        self, status: SemanticReviewRunStatus
    ) -> SemanticReviewRunStatus:
        path = self._review_run_path(status.run_id)
        with _transition(path) as batch:
            owner = _reserve(path.with_suffix(".owner"))
            if owner is None:
                raise ReviewConflict("semantic review is active")
            with closing(owner):
                return batch.create(status)

    def review_run_statuses(self) -> list[SemanticReviewRunStatus]:
        values = []
        for path in sorted((self.root / "_runs").glob("*.sqlite3")):
            try:
                with _transition(path) as batch:
                    if batch.status.state != State.NOT_STARTED:
                        values.append(batch.status)
            except (OSError, ValueError, sqlite3.Error):
                # Product-side failures cannot invalidate immutable Runs.
                continue
        return values


class SemanticReviewCoordinator:
    """Serialize admission per axis while keeping local model work off the request."""

    def __init__(
        self,
        reviewer: SemanticAnswerReviewer | SemanticAnswerSupportReviewer,
        cases_for_run: Callable[[str], list[RunArtifactCaseV2]],
    ) -> None:
        self.reviewer = reviewer
        self.cases_for_run = cases_for_run
        # Local handles are useful for joining workers. They confer no ownership.
        self._threads: dict[str, threading.Thread] = {}

    def schedule(
        self, run_id: str, *, automatic: bool = False, retry_of: int | None = None
    ) -> Submission:
        return self._start(run_id, automatic=automatic, retry_of=retry_of)

    def _start(
        self,
        run_id: str,
        *,
        automatic: bool,
        resume_id: int | None = None,
        retry_of: int | None = None,
    ) -> Submission:
        resume = resume_id is not None
        path = self.reviewer.store._review_run_path(run_id)
        owner = None
        try:
            with _transition(path) as batch:
                state = batch.status.state
                if not batch.can_start(
                    automatic=automatic, resume_id=resume_id, retry_of=retry_of
                ):
                    return Submission(batch.status, False)
                owner = _reserve(path.with_suffix(".owner"))
                if owner is None:
                    return Submission(batch.status, False)
                if state in _ACTIVE:
                    batch.reconcile(self.reviewer.store)
                    if batch.status.cancel_requested or state == State.CANCELLING:
                        return Submission(batch.finish(cancel=True), False)
                    if (
                        not resume
                        or batch.status.processed_count == batch.status.candidate_count
                    ):
                        # Surface an orphan's outcome before allowing a deliberate
                        # retry. A duplicate first submission cannot restart it.
                        return Submission(batch.finish(), False)

                available, detail = self.reviewer.automatically_available()
                if not available:
                    if state in _RETRYABLE:
                        # Keep the failed generation until a retry can actually start.
                        raise ReviewConflict(
                            "a local review model is required to retry this batch"
                        )
                    if state == State.NOT_CONFIGURED and batch.status.detail == detail:
                        return Submission(batch.status, False)
                    if resume:
                        return Submission(
                            batch.finish(failure="local review model unavailable"),
                            False,
                        )
                    return Submission(
                        batch.create(
                            SemanticReviewRunStatus(
                                run_id=run_id,
                                state=State.NOT_CONFIGURED,
                                detail=detail,
                            )
                        ),
                        False,
                    )
                try:
                    cases = self.cases_for_run(run_id)
                    if resume:
                        candidates = batch.remaining(cases)
                    else:
                        # Check claims before reading the ledger. If a single request
                        # just released its lock, its decision is already visible.
                        self.reviewer.store.check_individual_reviews(run_id, cases)
                        candidates = [
                            c for c in cases if self.reviewer.eligible(run_id, c)
                        ]
                except _IndividualReviewBusy:
                    if automatic:
                        return Submission(batch.status, False)
                    raise
                except (OSError, ValueError, TypeError) as exc:
                    detail = "semantic review requires a completed, verified Artifact and matching reviews"
                    if resume:
                        return Submission(batch.finish(failure=detail), False)
                    raise ReviewConflict(detail) from exc

                if not candidates:
                    return Submission(
                        batch.create(
                            SemanticReviewRunStatus(
                                run_id=run_id,
                                state=State.SKIPPED,
                                completed_at=datetime.now(UTC),
                                detail="no unresolved cases are eligible for semantic review",
                            )
                        ),
                        False,
                    )
                if not resume:
                    batch.create(self._queued(run_id, len(candidates)), candidates)
                worker = threading.Thread(
                    target=self._execute,
                    args=(path, candidates, owner),
                    name=f"rag-eval-semantic-review-{run_id[:12]}",
                    daemon=True,
                )
                try:
                    worker.start()
                except (OSError, RuntimeError):
                    return Submission(
                        batch.finish(failure="semantic review could not start"), False
                    )
                self._threads[run_id] = worker
                owner = None  # The new worker now owns the reservation.
                return Submission(batch.status, True)
        finally:
            if owner is not None:
                owner.close()

    @staticmethod
    def _queued(run_id: str, count: int) -> SemanticReviewRunStatus:
        return SemanticReviewRunStatus(
            run_id=run_id,
            state=State.QUEUED,
            candidate_count=count,
            detail="waiting for the local semantic-review model",
        )

    def cancel(
        self, run_id: str, *, batch_id: int | None = None, orphan_only: bool = False
    ) -> SemanticReviewRunStatus:
        """Only a live worker may complete cancellation of an in-flight call."""
        path = self.reviewer.store._review_run_path(run_id)
        with _transition(path) as batch:
            if batch_id is not None and batch_id != batch.batch_id:
                return batch.status
            if batch.status.state not in _ACTIVE:
                return batch.status
            owner = _reserve(path.with_suffix(".owner"))
            if owner is not None:
                with closing(owner):
                    batch.reconcile(self.reviewer.store)
                    return batch.finish(cancel=True)
            if orphan_only or batch.status.cancel_requested:
                return batch.status
            return batch.update(
                state=State.CANCELLING,
                cancel_requested=True,
                detail="cancellation requested. The current bounded model call may finish.",
            )

    def cancel_pending(self) -> list[SemanticReviewRunStatus]:
        """Default startup cannot cancel another executor's live work."""
        return [
            self.cancel(item.run_id, batch_id=item.batch_id, orphan_only=True)
            for item in self.reviewer.store.review_run_statuses()
            if item.state in _ACTIVE
        ]

    def resume_pending(self) -> list[SemanticReviewRunStatus]:
        """Recheck current ownership after the directory scan under the same lock."""
        return [
            self._start(item.run_id, automatic=False, resume_id=item.batch_id).status
            for item in self.reviewer.store.review_run_statuses()
            if item.state in _ACTIVE
        ]

    def review_cases(
        self,
        run_id: str,
        cases: list[RunArtifactCaseV2],
        *,
        retry_of: int | None = None,
    ) -> SemanticReviewRunStatus:
        """Run an already-selected pass synchronously with identical exclusion."""
        path = self.reviewer.store._review_run_path(run_id)
        owner = None
        try:
            with _transition(path) as batch:
                if not batch.can_start(
                    automatic=False, resume_id=None, retry_of=retry_of
                ):
                    return batch.status
                owner = _reserve(path.with_suffix(".owner"))
                if owner is None:
                    return batch.status
                if batch.status.state in _ACTIVE:
                    batch.reconcile(self.reviewer.store)
                    return batch.finish()
                self.reviewer.store.check_individual_reviews(run_id, cases)
                batch.create(self._queued(run_id, len(cases)), cases)
            return self._execute(path, cases, owner)
        finally:
            if owner is not None:
                owner.close()

    def _review_one(
        self, run_id: str, case: RunArtifactCaseV2, batch_id: int
    ) -> _Outcome:
        try:
            if not self.reviewer.eligible(run_id, case):
                return _Outcome("skipped")
            record = self.reviewer.review(run_id, case, batch_id=batch_id)
            return _decision(record)
        except ModelResponseError as exc:
            detail = str(exc)
        except ReviewConflict:
            detail = "case review changed or another proposal is in progress"
        except Exception:  # noqa: BLE001 - isolate failure of one untrusted proposal
            # Never copy model output, validation input or provider exception
            # text into durable progress. Independent candidates can continue.
            detail = "semantic-review model result could not be recorded"
        # A human can still adjudicate during a model call, even if the call
        # failed. Reconcile the actual ledger before requesting human action.
        try:
            latest = self.reviewer.store.get(
                run_id,
                case.case_id,
                case.repetition,
                artifact_case_digest=case.case_digest,
            )
        except (OSError, ValueError):
            return _Outcome("error", "semantic-review decision could not be verified")
        return _decision(latest) if latest.decisions else _Outcome("error", detail)

    def _execute(
        self, path: Path, cases: list[RunArtifactCaseV2], owner: sqlite3.Connection
    ) -> SemanticReviewRunStatus:
        failure = None
        try:
            for case in cases:
                with _transition(path) as batch:
                    if batch.status.cancel_requested:
                        break
                    batch.begin_case(case)
                outcome = self._review_one(path.stem, case, batch.batch_id)
                with _transition(path) as batch:
                    batch.record(outcome)
                    if batch.status.cancel_requested:
                        break
        except (OSError, sqlite3.Error, ValueError):
            failure = (
                "semantic review interrupted. Check the review ledger before retrying."
            )
        finally:
            try:
                with _transition(path) as batch:
                    batch.reconcile(self.reviewer.store)
                    final = batch.finish(failure=failure)
                    # A retry cannot see terminal progress with a stale owner.
                    # The transaction continues to exclude it until commit.
                    owner.close()
            finally:
                owner.close()
        return final
