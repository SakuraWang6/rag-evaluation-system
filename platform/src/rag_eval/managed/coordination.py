"""Callbacks for one fenced execution. Java owns leases and the attempt set."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event, RLock, Thread
from uuid import UUID

import httpx

from rag_eval.contracts.benchmark import BenchmarkCaseV2
from rag_eval.contracts.native import PreparedSystemV2
from rag_eval.contracts.wire import WorkerHealthV2
from rag_eval.execution_provider import runtime_service_endpoint
from rag_eval.managed.admission import Admission, Attempt, Dispatch
from rag_eval.managed.gateway import configure_gateway
from rag_eval.managed.receipts import ReceiptStore, runtime_digest
from rag_eval.managed.tokens import Scope, ServiceTokens
from rag_eval.runs.artifacts import ArtifactV2Reader
from rag_eval.runs.models import RunArtifactCaseV2
from rag_eval.runs.plans import digest_json
from rag_eval.runs.records import artifact_plan_binding_errors
from rag_eval.worker.client import WorkerClient


class Stopped(Exception):
    """Loss of authority leaves the local Run recoverable."""


class Execution:
    def __init__(
        self,
        control_url: str,
        tokens: ServiceTokens,
        scope: Scope,
        dispatch: Dispatch,
        admission: Admission,
        receipts: ReceiptStore,
        stopped: Callable[[], bool],
    ) -> None:
        self.gateway_url = runtime_service_endpoint(
            control_url, admission.plan.system.execution_provider
        )
        self._tokens = tokens
        self._scope = scope
        self.dispatch = dispatch
        self._authorization = dispatch.authorization
        self.plan = admission.plan
        self._experiment = admission.experiment
        self._pin = admission.research.pin
        self.receipts = receipts
        self.run_id = receipts.run_id
        self._stopped = stopped
        self._attempts = {
            (row.repetition, row.case_id): row for row in dispatch.recovery
        }
        self._phase = "PREPARING"
        self._runtime: str | None = None
        self._lock = RLock()
        self._done = Event()
        self._interval = 1.0
        self._expires: datetime | None = None
        self._monitor = Thread(target=self._renew, daemon=True)
        self._client = httpx.Client(
            base_url=f"{control_url}/internal/v1/jobs/{scope.job_id}/",
            timeout=10,
            trust_env=False,
        )

    def cancelled(self) -> bool:
        return (
            self._done.is_set()
            or self._stopped()
            or (self._expires is not None and self._expires <= datetime.now(UTC))
        )

    def call(
        self, purpose: str, *, attempt: Attempt | None = None, **body: object
    ) -> httpx.Response:
        """Never retry a callback by issuing a new model request."""
        if self.cancelled():
            raise Stopped
        path = purpose
        if attempt:
            path = f"attempts/{attempt.attempt_id}/receipt"
            body["binding_digest"] = attempt.binding_digest
        response = self._client.request(
            "PUT" if purpose in {"artifact", "receipt"} else "POST",
            path,
            json={
                "run_id": self.run_id,
                "lease_epoch": self._scope.lease_epoch,
                **body,
            },
            headers=self._tokens.headers(self._scope, purpose),
        )
        response.raise_for_status()
        return response

    def heartbeat(self, phase: str | None = None, **fields: str | int) -> str | None:
        with self._lock:
            self._phase = phase or self._phase
            if self._runtime:
                fields["runtime_digest"] = self._runtime
            response = self.call("heartbeat", phase=self._phase, **fields)
            if self._phase in {"PREPARING", "RUNNING", "PUBLISHING"}:
                expiry = response.json().get("lease_until")
                if not isinstance(expiry, str):
                    raise Stopped
                self._expires = datetime.fromisoformat(expiry)
                ttl = (self._expires - datetime.now(UTC)).total_seconds()
                if ttl <= 0:
                    raise Stopped
                self._interval = min(10.0, max(0.1, ttl / 3))
            return response.headers.get("X-Gateway-Token")

    def _renew(self) -> None:
        while not self._done.wait(self._interval):
            try:
                self.heartbeat()
            except (Stopped, httpx.HTTPError, ValueError):
                self._done.set()

    def start(self) -> None:
        self.heartbeat()
        self._monitor.start()

    def close(self) -> None:
        self._done.set()
        if self._monitor.is_alive():
            self._monitor.join()
        self._client.close()

    def check_recovery(self) -> None:
        # A missing IN_FLIGHT receipt is ambiguous before any new preparation,
        # warmup or query. A missing VERIFIED receipt is a storage conflict.
        expected = {self.receipts.path(row) for row in self._attempts.values()}
        if set(self.receipts.directory.glob("*.json")) - expected:
            raise ValueError("recovery omitted a persisted attempt")
        for row in self._attempts.values():
            try:
                self.receipts.load(row)
            except (OSError, ValueError):
                if row.status == "IN_FLIGHT":
                    self.unknown(row)
                raise

    def unknown(self, attempt: Attempt) -> None:
        self.call(
            "receipt", attempt=attempt, status="UNKNOWN", reason_code="OUTCOME_UNKNOWN"
        )
        raise Stopped

    def preparing(
        self, client: WorkerClient, health: WorkerHealthV2, repetition: int
    ) -> None:
        if self._pin:
            self._pin.check_health(health, self._experiment)
        token = self.heartbeat(
            "PREPARING", model_phase="ingestion", repetition=repetition
        )
        configure_gateway(client, self.gateway_url, token, self._scope.trace_id)

    def run_round(
        self,
        client: WorkerClient,
        prepared: PreparedSystemV2,
        effective: dict[str, object],
        ordered: list[BenchmarkCaseV2],
        repetition: int,
        seed: int,
        evaluate: Callable[[BenchmarkCaseV2], RunArtifactCaseV2],
        warmup: Callable[[Callable[[int], None]], None],
    ) -> list[RunArtifactCaseV2]:
        if (
            prepared.source_identity.document_id
            != self.plan.original_document.document_id
            or prepared.source_identity.source_sha256
            != self.plan.original_document.source_sha256
        ):
            raise ValueError("prepared source identity changed")
        if self._pin:
            self._pin.check_prepared(self._experiment, prepared, effective)
        self._runtime = runtime_digest(prepared, effective)
        self.heartbeat("RUNNING")

        # Reconcile the entire round before allowing even a warmup query.
        results = {}
        pending = []
        for benchmark in ordered:
            attempt = self._attempts.get((repetition, benchmark.case_id))
            if attempt is None:
                pending.append(benchmark)
                continue
            if (
                self._binding(repetition, benchmark.case_id, seed)
                != attempt.binding_digest
            ):
                raise ValueError("round identity differs from the attempt")
            case, proof = self.receipts.load(attempt)
            if case.benchmark_case != benchmark:
                raise ValueError("checkpoint belongs to another release")
            if attempt.status != "VERIFIED":
                self.call("receipt", attempt=attempt, status="VERIFIED", **proof)
            results[case.case_id] = case

        if pending and self.dispatch.execution_policy.warmup_queries:

            def authorize_warmup(index: int) -> None:
                token = self.heartbeat(
                    model_phase="warmup", repetition=repetition, warmup_index=index
                )
                configure_gateway(client, self.gateway_url, token, self._scope.trace_id)

            warmup(authorize_warmup)

        def execute(benchmark: BenchmarkCaseV2) -> RunArtifactCaseV2:
            return self.query(client, prepared, benchmark, repetition, seed, evaluate)

        width = self.dispatch.execution_policy.concurrency
        if width == 1:
            for benchmark in pending:
                results[benchmark.case_id] = execute(benchmark)
        elif pending:
            # No queued backlog after a failed batch. Credentials are per RPC.
            with ThreadPoolExecutor(max_workers=width) as pool:
                for start in range(0, len(pending), width):
                    for case in pool.map(execute, pending[start : start + width]):
                        results[case.case_id] = case
        return [results[item.case_id] for item in ordered]

    def _binding(self, repetition: int, case_id: str, seed: int) -> str:
        return digest_json(
            {
                "authorization": self._authorization,
                "plan": self.dispatch.plan_digest,
                "release": self.plan.benchmark_release.model_dump(mode="json"),
                "runtime": self._runtime,
                "repetition": repetition,
                "case": case_id,
                "seed": seed,
            }
        )

    def query(
        self,
        client: WorkerClient,
        prepared: PreparedSystemV2,
        benchmark: BenchmarkCaseV2,
        repetition: int,
        seed: int,
        evaluate: Callable[[BenchmarkCaseV2], RunArtifactCaseV2],
    ) -> RunArtifactCaseV2:
        identity = {
            "case_id": benchmark.case_id,
            "repetition": repetition,
            "seed": seed,
            "binding_digest": self._binding(repetition, benchmark.case_id, seed),
        }
        response = self.call("attempts", **identity)
        permit = response.json()
        if permit.get("permitted") is not True:
            raise Stopped
        attempt = Attempt(
            **identity, attempt_id=UUID(permit["attempt_id"]), status="IN_FLIGHT"
        )
        configure_gateway(
            client,
            self.gateway_url,
            response.headers.get("X-Gateway-Token"),
            self._scope.trace_id,
        )
        if self.cancelled():
            raise Stopped
        try:
            result = evaluate(benchmark)
        except Exception:
            self.unknown(attempt)
            raise
        if result.error and result.error.code == "gateway_rejected":
            if self.dispatch.execution_policy.failure_policy == "fail":
                self.call(
                    "receipt",
                    attempt=attempt,
                    status="FAILED",
                    reason_code="GATEWAY_REJECTED",
                )
                raise Rejected
        elif (
            result.error
            or not result.adapter_result
            or result.adapter_result.trace.runtime_profile != prepared.runtime_profile
            or result.adapter_result.trace.observation_profile
            != prepared.observation_profile
            or result.adapter_result.trace.source_identity != prepared.source_identity
        ):
            self.unknown(attempt)
        self.receipts.save(attempt, result)
        case, proof = self.receipts.load(attempt)
        self.call("receipt", attempt=attempt, status="VERIFIED", **proof)
        return case

    def publish(self) -> None:
        with self._lock:
            self.call("publish")
            self._phase = "PUBLISHING"

    def authorize_commit(self, staged: ArtifactV2Reader) -> None:
        manifest = staged.manifest()
        if (
            manifest.run_id != self.run_id
            or manifest.experiment_id != self.plan.experiment_id
            or artifact_plan_binding_errors(staged, self.plan)
        ):
            raise ValueError("staged publication differs from the frozen run")
        # Staging and verification can take longer than a lease.
        self.heartbeat()


class Rejected(Exception):
    """Confirmed non-execution exhausted the registered retry budget."""
