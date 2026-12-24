"""Durable job acceptance and single-writer execution in the controlled store."""

from __future__ import annotations

import fcntl
import json
import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, current_thread
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException

from rag_eval.contracts.wire import WorkerHealthV2
from rag_eval.execution import RunExecutor
from rag_eval.execution_provider import ExecutionRequest
from rag_eval.managed.admission import Admission, Attempt, Dispatch, resolve
from rag_eval.managed.coordination import Execution, Rejected, Stopped
from rag_eval.managed.receipts import ReceiptStore, publication
from rag_eval.managed.research import GATEWAY_FACTORIES, managed_models, native_bindings
from rag_eval.managed.tokens import Scope, ServiceTokens
from rag_eval.runs.artifacts import ArtifactV2Reader
from rag_eval.runs.models import ARTIFACT_V2_DIRECTORY
from rag_eval.runs.plans import digest_json
from rag_eval.runs.records import RunRecordStateV2, RunRecordV2
from rag_eval.service import PlatformService
from rag_eval.storage.atomic import atomic_write_bytes
from rag_eval.worker.client import WorkerRemoteError
from rag_eval.worker.process import WorkerCommand

_LOG = logging.getLogger(__name__)


def gateway_command(
    command: WorkerCommand, models: dict[str, dict[str, object]]
) -> WorkerCommand:
    """Allow only logical routes. Even a health probe must not see provider secrets."""
    if (
        command.adapter_factory != GATEWAY_FACTORIES.get(command.adapter_id)
        or command.environment.get("RAG_EVAL_CONNECTION_MODE") != "managed_worker"
        or "RAG_EVAL_SERVICE_URL" in command.environment
    ):
        raise ValueError("expected a managed gateway Worker")
    environment = {
        "RAG_EVAL_CONNECTION_MODE": "managed_worker",
        "RAG_EVAL_MANAGED_WORKER": "1",
        "RAG_EVAL_MANAGED_MODELS": json.dumps(models),
    }
    for role in [*models, "query_llm"]:
        model = models["llm" if role == "query_llm" else role]
        environment[role.upper() + "_BINDING"] = "openai"
        environment[role.upper() + "_MODEL"] = str(model["model"])
    if cache := os.environ.get("TIKTOKEN_CACHE_DIR"):
        environment["TIKTOKEN_CACHE_DIR"] = cache
    return replace(command, environment=environment)


def _managed_command(command: WorkerCommand, admitted: Admission) -> WorkerCommand:
    """The gateway holds provider credentials. Workers receive only per-RPC permits."""
    if (
        admitted.experiment.adapter_id in GATEWAY_FACTORIES
        or command.adapter_id in GATEWAY_FACTORIES
        or command.adapter_factory in GATEWAY_FACTORIES.values()
    ):
        pin = admitted.research.pin
        experiment = admitted.experiment
        if (
            pin is None
            or command.adapter_factory != GATEWAY_FACTORIES.get(experiment.adapter_id)
            or command.adapter_id != experiment.adapter_id
            or pin.worker.adapter_id != command.adapter_id
            or command.environment.get("RAG_EVAL_CONNECTION_MODE") != "managed_worker"
            or "RAG_EVAL_SERVICE_URL" in command.environment
        ):
            raise ValueError("managed worker requires a pinned gateway profile")
        routes = {k.upper(): v for k, v in native_bindings(experiment).items()}
        if any(command.environment.get(k) != v for k, v in routes.items()):
            raise ValueError("resolved model routes differ from admission")
        return gateway_command(command, managed_models(experiment))
    environment = {
        key: value
        for key, value in command.environment.items()
        if not key.upper().endswith(("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD"))
        and not key.upper().startswith(("JOBS_", "GATEWAY_"))
        and key.upper() != "RAG_EVAL_MANAGED_MODELS"
    }
    environment["RAG_EVAL_MANAGED_WORKER"] = "1"
    return replace(command, environment=environment)


def preflight(
    service: PlatformService,
    admitted: Admission,
    *,
    probes: dict[str, WorkerHealthV2] | None = None,
) -> None:
    """Probe the pinned executable before grant allocation, without staging any data."""
    pin = admitted.research.pin
    if not pin:
        if admitted.experiment.adapter_id in GATEWAY_FACTORIES:
            raise ValueError("managed deployment requires a verified pin and routes")
        return
    experiment = admitted.experiment
    resolved = service.system_resolver.resolve(
        service.system_resolver.experiment_key(experiment),
        provider=admitted.plan.system.execution_provider,
        runtime_model_selection=experiment.runtime_model_selection,
    )
    command = _managed_command(resolved.command, admitted)
    if probes is None:
        health = probe_worker(service, resolved.provider, command)
    else:
        # Cache only this request's health observation. Every plan still checks
        # its target source, installed worker, command and exact model routes.
        key = digest_json(
            {
                "provider": resolved.provider,
                "command": asdict(command),
                "connection_digest": experiment.connection_digest,
                "pin": pin.model_dump(mode="json"),
            }
        )
        if key not in probes:
            probes[key] = probe_worker(service, resolved.provider, command)
        health = probes[key]
    pin.check_health(health, experiment)


def probe_worker(
    service: PlatformService, provider: str, command: WorkerCommand
) -> WorkerHealthV2:
    with TemporaryDirectory(dir=service.paths.home) as temp:
        root = Path(temp)
        source, work = root / "source", root / "work"
        source.mkdir()
        work.mkdir()
        handle = service.providers.get(provider).start(
            ExecutionRequest(command, uuid4().hex, root / "worker.log", source, work)
        )
        try:
            # Both providers wait for this one-use worker to become ready.
            # Another /health would repeat native imports before stopping it.
            return handle.client.startup_health
        finally:
            handle.stop()


@contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """A process crash releases the lock, never the durable binding."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _verify_cases(
    reader: ArtifactV2Reader,
    receipts: ReceiptStore,
    attempts: tuple[Attempt, ...] | list[Attempt],
) -> None:
    expected = {
        (row.repetition, row.case_id): receipts.load(row)[0].case_digest
        for row in attempts
        if row.status == "VERIFIED"
    }
    if (
        not expected
        or not reader.verify().valid
        or expected
        != {
            (case.repetition, case.case_id): case.case_digest for case in reader.cases()
        }
    ):
        raise ValueError("publication differs from acknowledged cases")


class ManagedEngine:
    def __init__(self, service: PlatformService, control_url: str, secret: str) -> None:
        endpoint = urlsplit(control_url)
        if (
            not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
            or not (
                endpoint.scheme == "https"
                or endpoint.scheme == "http"
                and endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
            )
        ):
            raise ValueError("use HTTPS or loopback HTTP for the control plane")
        self.service = service
        self.tokens = ServiceTokens(secret)
        service.home_access.protect(secret)
        self._secret = secret
        self.control_url = control_url.rstrip("/")
        self._shutdown = Event()
        self._threads: set[Thread] = set()
        self._lock = Lock()

    def close(self) -> None:
        self._shutdown.set()
        with self._lock:
            threads = tuple(self._threads)
        for thread in threads:
            thread.join(timeout=5)

    def directory(self, run_id: str) -> Path:
        return self.service.paths.home / "managed" / run_id

    def accept(self, job_id: UUID, scope: Scope, dispatch: Dispatch) -> str:
        # Determinism also covers process death between writing the two files.
        run_id = job_id.hex
        root = self.directory(run_id)
        binding = root / "dispatch.json"
        if (
            scope.plan_digest != dispatch.plan_digest
            or scope.lease_epoch != dispatch.lease_epoch
        ):
            raise HTTPException(403, "INVALID_SCOPE")
        with _exclusive(root / "accept.lock"):
            previous = None
            if binding.exists():
                previous = Dispatch.model_validate_json(binding.read_bytes())
                if previous.authorization != dispatch.authorization:
                    raise HTTPException(409, "PLAN_DRIFT")
                if previous.lease_epoch > scope.lease_epoch:
                    raise HTTPException(409, "STALE_LEASE")
                if previous.lease_epoch == scope.lease_epoch:
                    return self.current(job_id, scope).run_id
            admitted = resolve(self.service, dispatch.experiment_id)
            if admitted.split == "sealed_test" and dispatch.grant_id is None:
                raise HTTPException(403, "GRANT_REQUIRED")
            admitted.validate(dispatch)
            admitted.registration(dispatch, run_id)
            records = self.service.run_records
            try:
                record = records.get(run_id)
            except FileNotFoundError:
                if previous:
                    raise HTTPException(409, "RUN_CONFLICT") from None
                record = None
            if record is not None and (
                record.run_id != run_id
                or record.resolved_plan_digest != scope.plan_digest
                or record.resolved_plan_path != dispatch.plan_ref
                or record.experiment_id != dispatch.experiment_id
                or record.state in (RunRecordStateV2.FAILED, RunRecordStateV2.CANCELLED)
                or (not previous and record.state != RunRecordStateV2.PENDING)
            ):
                raise HTTPException(409, "RUN_CONFLICT")

            def stopped() -> bool:
                return (
                    self._shutdown.is_set()
                    or (root / f"stop-{scope.lease_epoch}").exists()
                )

            execution = Execution(
                self.control_url,
                self.tokens,
                scope,
                dispatch,
                admitted,
                ReceiptStore(self.service.paths.home, run_id, self._secret),
                stopped,
            )
            with ExitStack() as pending:
                pending.callback(execution.close)
                # A signed dispatch can still be in transit when a grant is revoked.
                # Check the live lease before creating a Run or fencing an old writer.
                try:
                    response = execution.call(
                        "admit",
                        registration_id=str(dispatch.registration_id),
                        grant_id=str(dispatch.grant_id) if dispatch.grant_id else None,
                    )
                except httpx.HTTPStatusError as error:
                    status = error.response.status_code
                    if status in {401, 403, 409}:
                        raise HTTPException(status, "ADMISSION_DENIED") from None
                    raise HTTPException(503, "ADMISSION_UNAVAILABLE") from None
                except (Stopped, httpx.HTTPError):
                    raise HTTPException(503, "ADMISSION_UNAVAILABLE") from None
                if response.status_code != 200 or execution.cancelled():
                    raise HTTPException(503, "ADMISSION_UNAVAILABLE")
                if record is None:
                    records.create(
                        run_id=run_id,
                        experiment_id=dispatch.experiment_id,
                        resolved_plan=admitted.reference,
                    )
                if previous:
                    (root / f"stop-{previous.lease_epoch}").touch()
                atomic_write_bytes(binding, dispatch.model_dump_json().encode())
                thread = Thread(
                    target=self._run, args=(execution, admitted), daemon=True
                )
                with self._lock:
                    thread.start()
                    self._threads.add(thread)
                    pending.pop_all()  # The writer now owns the callback client.
        return run_id

    def current(self, job_id: UUID, scope: Scope) -> RunRecordV2:
        path = self.directory(job_id.hex) / "dispatch.json"
        if not path.is_file():
            raise HTTPException(404, "EXECUTION_NOT_FOUND")
        dispatch = Dispatch.model_validate_json(path.read_bytes())
        if dispatch.lease_epoch != scope.lease_epoch:
            raise HTTPException(409, "STALE_LEASE")
        record = self.service.run_records.get(job_id.hex)
        if (
            record.run_id != job_id.hex
            or dispatch.plan_digest != scope.plan_digest
            or record.resolved_plan_digest != scope.plan_digest
            or record.resolved_plan_path != dispatch.plan_ref
        ):
            raise HTTPException(409, "PLAN_DRIFT")
        return record

    def review(
        self, job_id: UUID, scope: Scope, attempts: list[Attempt], published: bool
    ) -> dict:
        """Read-only evidence for the current execution. Never accept a lease or launch a Worker."""
        record = self.current(job_id, scope)
        receipts = ReceiptStore(self.service.paths.home, record.run_id, self._secret)
        result = {
            "attempts": {
                str(row.attempt_id): receipts.inspect(row)
                for row in attempts
                if row.status == "UNKNOWN"
            }
        }
        if published:
            try:
                if record.state != RunRecordStateV2.COMPLETED:
                    raise ValueError("no original completed record")
                history = self.service.run_history
                reader = history.artifact_reader(record.run_id)
                _verify_cases(reader, receipts, attempts)
                result["publication"] = {
                    "state": "VERIFIED",
                    **publication(history, record),
                }
            except (ValueError, OSError, KeyError, RuntimeError, TypeError):
                result["publication"] = {"state": "INVALID"}
        return result

    def stop(self, job_id: UUID, scope: Scope, target: RunRecordStateV2 | None) -> None:
        root = self.directory(job_id.hex)
        with _exclusive(root / "accept.lock"):
            self.current(job_id, scope)
            (root / f"stop-{scope.lease_epoch}").touch()
            if target:
                with _exclusive(root / "writer.lock"):
                    record = self.current(job_id, scope)
                    if record.state in (
                        RunRecordStateV2.PENDING,
                        RunRecordStateV2.RUNNING,
                    ):
                        if target == RunRecordStateV2.FAILED:
                            record = self.service.run_records.mark_failed(
                                record.run_id, error="TERMINATED"
                            )
                        else:
                            record = self.service.run_records.mark_cancelled(
                                record.run_id
                            )
                    if record.state != target:
                        raise HTTPException(409, "RUN_CONFLICT")

    def _run(self, execution: Execution, admitted: Admission) -> None:
        try:
            with _exclusive(self.directory(execution.run_id) / "writer.lock"):
                execution.start()
                try:
                    execution.check_recovery()
                    record = self._execute(execution, admitted)
                    if record.state == RunRecordStateV2.COMPLETED:
                        projection = publication(self.service.run_history, record)
                        execution.call("artifact", **projection)
                except Rejected:
                    self.service.run_records.mark_failed(
                        execution.run_id, error="GATEWAY_REJECTED"
                    )
                except WorkerRemoteError as error:
                    # Query failures are coordinated per attempt. An exhausted
                    # ingestion/warmup rejection cannot produce a prepared Run.
                    if error.code == "gateway_rejected":
                        execution.heartbeat("FAILED", reason_code="GATEWAY_REJECTED")
                        self.service.run_records.mark_failed(
                            execution.run_id, error="GATEWAY_REJECTED"
                        )
                    else:
                        execution.heartbeat(
                            "NEEDS_REVIEW", reason_code="PREPARATION_INVALID"
                        )
                except (Stopped, httpx.HTTPError):
                    raise
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    TypeError,
                ) as error:
                    # Keep payloads and raw provider/worker errors out of ordinary logs.
                    _LOG.warning(
                        "Managed run %s paused (%s)",
                        execution.run_id,
                        type(error).__name__,
                    )
                    execution.heartbeat("NEEDS_REVIEW", reason_code="EXECUTION_INVALID")
        except (Stopped, httpx.HTTPError):
            # No local retry. A newer epoch must reconcile disk and PostgreSQL.
            _LOG.info("Managed run %s relinquished its lease", execution.run_id)
        finally:
            execution.close()
            with self._lock:
                self._threads.discard(current_thread())

    def _execute(self, execution: Execution, admitted: Admission) -> RunRecordV2:
        service = self.service
        run_id = execution.run_id
        record = service.run_records.get(run_id)
        artifact = service.run_records.run_directory(run_id) / ARTIFACT_V2_DIRECTORY
        if artifact.exists() or record.state == RunRecordStateV2.COMPLETED:
            # Includes a crash between the atomic rename and mark_completed.
            # Never start a Worker or overwrite an existing destination here.
            _verify_cases(
                ArtifactV2Reader(artifact),
                execution.receipts,
                execution.dispatch.recovery,
            )
            execution.publish()
            if record.state == RunRecordStateV2.RUNNING:
                return service.run_records.mark_completed(run_id)
            return record

        experiment = admitted.experiment
        resolved = service.system_resolver.resolve(
            service.system_resolver.experiment_key(experiment),
            provider=admitted.plan.system.execution_provider,
            runtime_model_selection=experiment.runtime_model_selection,
        )
        if admitted.research.pin:
            # The controller handshake can outlive a deployment or pin change.
            resolve(service, experiment.experiment_id).validate(execution.dispatch)
        executor = RunExecutor(
            admitted.catalog,
            service.run_records,
            service.providers.get(resolved.provider),
            index_snapshots=service.executor.index_snapshots,
        )
        return executor.execute(
            experiment,
            _managed_command(resolved.command, admitted),
            run_id=run_id,
            resolved_plan=admitted.plan,
            resolved_plan_reference=admitted.reference,
            index_registration=admitted.registration(execution.dispatch, run_id),
            resume=record.state == RunRecordStateV2.RUNNING,
            cancelled=execution.cancelled,
            managed=execution,
        )
