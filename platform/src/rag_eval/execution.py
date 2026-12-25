"""Native v2 Run execution through an isolated Adapter Worker."""

from __future__ import annotations

import hashlib
import shutil
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING

import httpx

from rag_eval import __version__
from rag_eval.adapters.evidence import adapter_field_digests
from rag_eval.artifact_contract import artifact_digest as contract_digest
from rag_eval.contracts.benchmark import (
    BenchmarkCaseV2,
    NativeBenchmarkReleaseV2,
    native_canonical_catalog_bytes,
)
from rag_eval.contracts.native import (
    IngestionReceiptV2,
    NativeQueryV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import ObservationStatus
from rag_eval.contracts.research import LatencyProtocol, ModelArtifactIdentity
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.evaluation.unified import EvaluationProfile
from rag_eval.execution_provider import (
    ExecutionProvider,
    ExecutionRequest,
    LocalProcessProvider,
    WorkerHandle,
)
from rag_eval.runs import (
    AdapterSession,
    ArtifactCaseErrorV2,
    ArtifactWriter,
    BenchmarkResolver,
    EvaluationEngine,
    NativeCaseOrchestrator,
    RunArtifactCaseV2,
    TraceValidationRecordV2,
    TraceValidationResult,
    TraceValidator,
    benchmark_identity_from_release,
)
from rag_eval.runs.checkpoints import RoundCheckpoints
from rag_eval.runs.index_snapshots import IndexRegistration, PreparedIndexStore
from rag_eval.runs.plans import (
    PrimaryScope,
    ResolvedRunPlanReferenceV2,
    ResolvedRunPlanV2,
    digest_json,
    formal_metric_descriptors,
)
from rag_eval.runs.records import RunRecordStateV2, RunRecordStoreV2, RunRecordV2
from rag_eval.worker.client import WorkerProtocolError, WorkerRemoteError
from rag_eval.worker.process import WorkerCommand

if TYPE_CHECKING:
    from rag_eval.managed.coordination import Execution


class RunExecutor:
    """Execute one admitted Native v2 plan and publish one Artifact 2.0."""

    def __init__(
        self,
        benchmark_service: FormalDatasetReleaseService | None,
        run_records: RunRecordStoreV2,
        provider: ExecutionProvider | None = None,
        *,
        index_snapshots: PreparedIndexStore | None = None,
        require_active_release: Callable[[str], None] | None = None,
    ) -> None:
        self.benchmark_service = benchmark_service
        self.run_records = run_records
        self.provider = provider or LocalProcessProvider()
        self.index_snapshots = index_snapshots
        self.require_active_release = require_active_release

    def execute(
        self,
        experiment: ExperimentSpec,
        command: WorkerCommand,
        *,
        run_id: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        worker_started: Callable[[str, int | None], None] | None = None,
        commit_guard: AbstractContextManager[None] | None = None,
        resolved_plan: ResolvedRunPlanV2 | None = None,
        resolved_plan_reference: ResolvedRunPlanReferenceV2 | None = None,
        index_registration: IndexRegistration | None = None,
        resume: bool = False,
        managed: Execution | None = None,
    ) -> RunRecordV2:
        run_id = run_id or uuid.uuid4().hex
        cancelled = cancelled or (lambda: False)
        if resolved_plan is None or resolved_plan_reference is None:
            raise ValueError(
                "RunExecutor accepts only an admitted Native v2 resolved plan"
            )

        # A late conflict must also block queued jobs and direct reuse of an
        # earlier plan before opening the document or starting a Worker.
        if self.require_active_release is not None:
            self.require_active_release(experiment.dataset_release_id)
        benchmark = self._resolve_benchmark(experiment, resolved_plan)
        self._validate_plan_inputs(
            experiment,
            command,
            benchmark,
            resolved_plan,
            resolved_plan_reference,
        )
        cases = list(benchmark.cases)
        question_orders = {
            seed: order_cases(cases, seed)
            for seed in (
                experiment.seed + offset
                for offset in range(experiment.repetitions)
            )
        }
        if index_registration and self.index_snapshots is None:
            raise ValueError("registered index reuse requires a controlled index store")
        if index_registration:
            members = set(index_registration.experiment_ids)
            if experiment.experiment_id not in members:
                raise ValueError("experiment is outside the index registration")
            if experiment.formal and (
                experiment.comparison_spec is None
                or not members.issubset(experiment.comparison_spec.experiment_ids)
            ):
                raise ValueError("index registration exceeds the frozen ComparisonSpec")
        if resume:
            existing = self.run_records.get(run_id)
            if (
                (not index_registration and managed is None)
                or existing.state != RunRecordStateV2.RUNNING
                or existing.resolved_plan_digest != resolved_plan_reference.digest
                or existing.experiment_id != experiment.experiment_id
            ):
                raise ValueError("recovery requires the same running plan and registered index")
        elif managed is None:
            self.run_records.create(
                run_id=run_id,
                experiment_id=experiment.experiment_id,
                resolved_plan=resolved_plan_reference,
            )

        checkpoint_dir = None
        if index_registration:
            assert self.index_snapshots is not None
            checkpoint_dir = self.index_snapshots.bind_run(
                index_registration,
                run_id=run_id,
                experiment_id=experiment.experiment_id,
                plan_digest=resolved_plan_reference.digest,
                resume=resume,
                pending=managed is not None and not resume,
            )

        artifact_cases: list[RunArtifactCaseV2] = []
        ingestion_receipts: list[IngestionReceiptV2] = []
        first_worker_identity: WorkerIdentityV2 | None = None
        validation_effective_config: dict[str, object] | None = None
        cancelled_run = False
        resolved_adapter_config = dict(experiment.adapter_config)
        try:
            run_dir = self.run_records.prepare_execution_layout(run_id)
            source_dir = run_dir / "source"
            original_docx = stage_original_document(benchmark, source_dir)
            validate_original_document(original_docx, resolved_plan)

            for repetition in range(1, experiment.repetitions + 1):
                if cancelled():
                    cancelled_run = True
                    break
                repetition_seed = experiment.seed + repetition - 1
                worker_run_id = f"{run_id}-rep-{repetition:04d}"
                seeded_command = command_for_seed(command, repetition_seed)
                work_dir = run_dir / "work" / f"rep-{repetition:04d}"
                if resume:
                    work_dir = work_dir.with_name(f"{work_dir.name}-{uuid.uuid4().hex}")
                handle = self.provider.start(
                    ExecutionRequest(
                        command=seeded_command,
                        run_id=worker_run_id,
                        log_path=(
                            run_dir
                            / "worker"
                            / f"rep-{repetition:04d}.worker.log"
                        ),
                        source_dir=source_dir,
                        work_dir=work_dir,
                    )
                )
                watcher_done = Event()
                watcher: Thread | None = None
                try:
                    client = handle.client
                    if worker_started is not None:
                        worker_started(run_id, handle.worker_pid)
                    watcher = Thread(
                        target=watch_cancellation,
                        args=(cancelled, watcher_done, handle),
                        name=f"rag-eval-cancel-{worker_run_id}",
                        daemon=True,
                    )
                    watcher.start()

                    health = client.health()
                    worker_identity = health.identity
                    validate_worker_identity(
                        worker_identity,
                        experiment,
                        first_worker_identity,
                    )
                    if first_worker_identity is None:
                        first_worker_identity = worker_identity
                        if not resume and managed is None:
                            self.run_records.mark_running(run_id)

                    if managed:
                        managed.preparing(client, health, repetition)
                    host_config = ResolvedAdapterConfigV2(
                        run_id=worker_run_id,
                        work_dir=str(work_dir),
                        source_dir=str(source_dir),
                        platform_version=__version__,
                        seed=repetition_seed,
                        repetition=repetition,
                        adapter_config=resolved_adapter_config,
                        adapter_config_digest=resolved_plan.adapter_config_digest,
                    )
                    if index_registration:
                        assert self.index_snapshots is not None
                        request = self.index_snapshots.stage(
                            index_registration,
                            run_id=run_id,
                            experiment_id=experiment.experiment_id,
                            original=original_docx,
                            config=host_config,
                            identity=worker_identity,
                            resume=resume,
                        )
                        host_config = host_config.model_copy(update={"index_snapshot": request})
                    direct_config = handle.resolve_adapter_config(host_config)
                    if managed and not resume and repetition == 1:
                        self.run_records.mark_running(run_id)
                    prepared = client.prepare(
                        original_docx,
                        direct_config,
                        timeout=ingestion_rpc_timeout(
                            seeded_command,
                            resolved_adapter_config,
                        ),
                    )
                    validate_prepared_v2(
                        prepared,
                        experiment,
                        validation_effective_config,
                    )
                    ingestion_receipts.append(prepared.ingestion_receipt)
                    effective = stable_effective_config(prepared.effective_config)
                    checkpoints = None
                    if index_registration:
                        assert self.index_snapshots is not None and checkpoint_dir is not None
                        self.index_snapshots.verify_prepared(
                            index_registration,
                            config=host_config,
                            original=original_docx,
                            identity=worker_identity,
                            prepared=prepared,
                        )
                        if managed is None:
                            checkpoints = RoundCheckpoints(
                                checkpoint_dir,
                                plan_digest=resolved_plan_reference.digest,
                                prepared=prepared,
                                effective_config=effective,
                                repetition=repetition,
                                seed=repetition_seed,
                            )
                    current_effective = {
                        "adapter": effective,
                        "query": experiment.query_config,
                        "metrics": experiment.metric_config,
                        "execution": {
                            "base_seed": experiment.seed,
                            "repetitions": experiment.repetitions,
                        },
                    }
                    if validation_effective_config is None:
                        validation_effective_config = current_effective
                    elif digest_json(current_effective) != digest_json(
                        validation_effective_config
                    ):
                        raise ValueError(
                            "effective configuration changed across repetitions"
                        )

                    if experiment.latency_protocol is not None:
                        validate_latency_runtime(
                            prepared.effective_config,
                            experiment.latency_protocol,
                        )
                    evaluate = partial(
                        execute_native_case,
                        client,
                        prepared,
                        experiment=experiment,
                        cancelled=cancelled,
                        repetition=repetition,
                        seed=repetition_seed,
                        profile=resolved_plan.evaluation_profile,
                        expected_identity=worker_identity,
                    )
                    ordered = question_orders[repetition_seed]
                    if managed:
                        artifact_cases.extend(managed.run_round(
                            client,
                            prepared,
                            effective,
                            ordered,
                            repetition,
                            repetition_seed,
                            evaluate,
                            partial(run_latency_warmup, client, prepared, experiment),
                        ))
                        continue
                    if experiment.latency_protocol is not None:
                        run_latency_warmup(client, prepared, experiment)

                    for benchmark_case in ordered:
                        if cancelled():
                            cancelled_run = True
                            break
                        if checkpoints:
                            previous = checkpoints.start(benchmark_case)
                            if previous is not None:
                                artifact_cases.append(previous)
                                continue
                        artifact_case = evaluate(benchmark_case)
                        if checkpoints:
                            checkpoints.finish(artifact_case)
                        artifact_cases.append(artifact_case)
                        if artifact_case.status == "cancelled":
                            cancelled_run = True
                            break
                finally:
                    watcher_done.set()
                    handle.stop()
                    if watcher is not None:
                        watcher.join(timeout=1)
                if cancelled_run:
                    break

            if cancelled_run:
                if managed:
                    return self.run_records.get(run_id)
                return self.run_records.mark_cancelled(run_id)
            if first_worker_identity is None:
                raise RuntimeError("run did not start")
            expected_cases = len(cases) * experiment.repetitions
            if len(artifact_cases) != expected_cases:
                raise ValueError(
                    "Native v2 Run did not produce one Artifact case per planned execution"
                )
            benchmark_identity = benchmark_identity_from_release(
                benchmark,
                tuple(artifact_cases),
            )
            running = self.run_records.get(run_id)
            if running.started_at is None:
                raise ValueError("running RunRecordV2 has no start timestamp")
            if managed:
                managed.publish()
            ArtifactWriter(run_dir).publish(
                run_id=run_id,
                experiment_id=experiment.experiment_id,
                benchmark_identity=benchmark_identity,
                cases=tuple(artifact_cases),
                started_at=running.started_at,
                completed_at=datetime.now(UTC),
                ingestion_receipts=tuple(ingestion_receipts),
                adapter_field_digests=adapter_field_digests(resolved_adapter_config, effective),
                before_commit=managed.authorize_commit if managed else None,
                commit_guard=commit_guard,
            )
            # The store verifies the atomically published Artifact and its
            # immutable plan binding before exposing COMPLETED.
            return self.run_records.mark_completed(run_id)
        except Exception as exc:
            if managed:
                # Lost authority or a lost callback must not irreversibly
                # terminate a recoverable managed Run.
                raise
            if self.run_records.has_publication(run_id):
                # A filesystem acknowledgement can fail after the rename.
                return self.run_records.mark_completed(run_id)
            try:
                if cancelled():
                    record = self.run_records.mark_cancelled(run_id)
                    if isinstance(exc, CancelledError):
                        return record
                else:
                    self.run_records.mark_failed(
                        run_id,
                        error=str(exc) or type(exc).__name__,
                    )
            except (FileNotFoundError, ValueError):
                # Never mask the execution failure. A terminal/completed
                # record cannot be rewritten by this defensive boundary.
                pass
            raise

    @staticmethod
    def _validate_plan_inputs(
        experiment: ExperimentSpec,
        command: WorkerCommand,
        benchmark: NativeBenchmarkReleaseV2,
        plan: ResolvedRunPlanV2,
        reference: ResolvedRunPlanReferenceV2,
    ) -> None:
        if not plan.matches_experiment(experiment):
            raise ValueError("Experiment does not match its immutable resolved plan")
        if (
            command.adapter_id != plan.system.adapter_id
            or command.adapter_factory != plan.system.adapter_factory
            or command.request_timeout_seconds
            != plan.system.worker_request_timeout_seconds
        ):
            raise ValueError("Worker command does not match the immutable resolved plan")
        if plan.metric_descriptors != formal_metric_descriptors(
            plan.evaluation_profile
        ):
            raise ValueError(
                "resolved plan scorer descriptors do not match the running Platform"
            )
        if reference.digest != contract_digest(plan):
            raise ValueError("resolved plan reference digest mismatch")
        if (
            benchmark.release_id != plan.benchmark_release.release_id
            or benchmark.release_digest != plan.benchmark_release.release_digest
            or benchmark.validation_report_digest
            != plan.benchmark_release.validation_report_digest
            or benchmark.payload_snapshot_digest
            != plan.benchmark_release.payload_snapshot_digest
            or benchmark.snapshot_digest
            != plan.benchmark_release.benchmark_snapshot_digest
            or benchmark.case_selection_id != plan.case_selection_id
            or benchmark.case_ids != plan.case_ids
            or plan.primary_scope != PrimaryScope.from_benchmark(benchmark)
            or benchmark.source_identity.document_id
            != plan.original_document.document_id
            or benchmark.source_identity.source_sha256
            != plan.original_document.source_sha256
            or benchmark.source_identity.canonical_digest
            != plan.original_document.canonical_digest
            or benchmark.source_identity.canonical_catalog_sha256
            != plan.original_document.canonical_catalog_sha256
            or benchmark.source_identity.media_type
            != plan.original_document.mime_type
        ):
            raise ValueError(
                "resolved Benchmark snapshot does not match the immutable Run plan"
            )

    def _resolve_benchmark(
        self,
        experiment: ExperimentSpec,
        plan: ResolvedRunPlanV2,
    ) -> NativeBenchmarkReleaseV2:
        if self.benchmark_service is None:
            raise ValueError("immutable Benchmark Releases are unavailable")
        return self.benchmark_service.resolve_native_benchmark(
            experiment.dataset_release_id,
            case_ids=(
                None if experiment.case_ids is None else tuple(experiment.case_ids)
            ),
            seed=experiment.seed,
            expected_case_selection_id=plan.case_selection_id,
        )


def validate_worker_identity(
    identity: WorkerIdentityV2,
    experiment: ExperimentSpec,
    first: WorkerIdentityV2 | None,
) -> None:
    if identity.adapter_id != experiment.adapter_id:
        raise ValueError("worker adapter_id does not match ExperimentSpec")
    if identity.system_id != experiment.system_id:
        raise ValueError("worker system_id does not match ExperimentSpec")
    if first is not None and identity != first:
        raise ValueError("worker identity changed across repetitions")


def stable_effective_config(config: dict[str, object]) -> dict[str, object]:
    """Ignore model observation times while retaining actual revisions and flags."""

    artifacts = config.get("model_artifacts")
    if not isinstance(artifacts, dict):
        return config
    stable = {
        role: {key: value for key, value in item.items() if key != "resolved_at"}
        if isinstance(item, dict) else item
        for role, item in artifacts.items()
    }
    return {**config, "model_artifacts": stable}


def validate_prepared_v2(
    prepared: PreparedSystemV2,
    experiment: ExperimentSpec,
    previous_effective: dict[str, object] | None,
) -> None:
    if (
        experiment.query_config.get("generate_answer", True)
        and not prepared.observation_profile.capabilities.answer
    ):
        raise ValueError(
            "experiment requests answer generation but adapter lacks answer capability"
        )
    if previous_effective is not None:
        previous_adapter = previous_effective.get("adapter")
        # The final field receipt represents every repetition. Compare the
        # same JSON types it commits to, including nested booleans vs numbers.
        if not isinstance(previous_adapter, dict) or digest_json(
            stable_effective_config(prepared.effective_config)
        ) != digest_json(stable_effective_config(previous_adapter)):
            raise ValueError("adapter effective config changed across repetitions")
    if experiment.formal:
        raw_artifacts = prepared.effective_config.get("model_artifacts")
        if not isinstance(raw_artifacts, dict) or not raw_artifacts:
            raise ValueError(
                "formal worker prepare response lacks model artifact identities"
            )
        actual = prepared_model_artifacts(prepared, experiment)
        if set(actual) != set(experiment.model_artifacts):
            raise ValueError(
                "worker model identities do not match the frozen model lock"
            )
        for name, expected in experiment.model_artifacts.items():
            observed = actual[name]
            if not observed.verified or observed.identity != expected.identity:
                raise ValueError(
                    f"worker model identity drift for {name}: "
                    f"expected {expected.identity}, observed {observed.identity}"
                )


def validate_latency_runtime(
    effective_config: dict[str, object],
    protocol: LatencyProtocol,
) -> None:
    cache_policy = effective_config.get("cache_policy")
    if not isinstance(cache_policy, dict):
        raise TypeError("latency protocol requires an observed adapter cache_policy")
    expected = {
        "answer": protocol.answer_cache_enabled,
        "query": protocol.query_cache_enabled,
        "llm": protocol.llm_cache_enabled,
    }
    observed = {name: cache_policy.get(name) for name in expected}
    if observed != expected:
        raise ValueError(
            "adapter cache policy differs from frozen latency protocol: "
            f"expected {expected}, observed {observed}"
        )


def run_latency_warmup(
    client,
    prepared: PreparedSystemV2,
    experiment: ExperimentSpec,
    before_query: Callable[[int], None] | None = None,
) -> None:
    assert experiment.latency_protocol is not None
    protocol = experiment.latency_protocol
    for index in range(protocol.warmup_queries):
        if before_query:
            before_query(index + 1)
        result = client.query(
            prepared,
            NativeQueryV2(
                case_id=f"__rag_eval_warmup_{index + 1}",
                question=protocol.warmup_question,
                generate_answer=False,
                retrieval_candidate_k=experiment.query_config[
                    "retrieval_candidate_k"
                ],
                final_context_k=experiment.query_config["final_context_k"],
                max_context_tokens=experiment.query_config["max_context_tokens"],
                generation_options=experiment.query_config["generation_options"],
            ),
        )
        TraceValidator().validate(
            result,
            expected_case_id=f"__rag_eval_warmup_{index + 1}",
            expected_adapter_id=prepared.observation_profile.adapter_id,
            expected_adapter_version=prepared.observation_profile.adapter_version,
            expected_system_id=prepared.runtime_profile.system_id,
            expected_system_version=prepared.runtime_profile.system_version,
        )


def prepared_model_artifacts(
    prepared: PreparedSystemV2,
    experiment: ExperimentSpec,
) -> dict[str, ModelArtifactIdentity]:
    raw = prepared.effective_config.get("model_artifacts", {})
    if not raw:
        return experiment.model_artifacts
    if not isinstance(raw, dict):
        raise TypeError("adapter model_artifacts must be an object")
    try:
        return {
            str(name): ModelArtifactIdentity.model_validate(value)
            for name, value in raw.items()
        }
    except Exception as exc:
        raise ValueError("adapter returned invalid model artifact identities") from exc


def execute_native_case(
    client,
    prepared: PreparedSystemV2,
    benchmark_case: BenchmarkCaseV2,
    experiment: ExperimentSpec,
    cancelled: Callable[[], bool],
    repetition: int,
    seed: int,
    *,
    profile: EvaluationProfile,
    expected_identity: WorkerIdentityV2,
) -> RunArtifactCaseV2:
    """Execute one Direct Wire 2.0 query and produce unified evaluation."""

    started = datetime.now(UTC)
    resolver = BenchmarkResolver(
        cases={benchmark_case.case_id: benchmark_case},
    )
    query = NativeQueryV2(
        case_id=benchmark_case.case_id,
        question=benchmark_case.question,
        generate_answer=experiment.query_config["generate_answer"],
        retrieval_candidate_k=experiment.query_config["retrieval_candidate_k"],
        final_context_k=experiment.query_config["final_context_k"],
        max_context_tokens=experiment.query_config["max_context_tokens"],
        generation_options=experiment.query_config["generation_options"],
    )
    flow = NativeCaseOrchestrator(
        benchmark_resolver=resolver,
        adapter_session=AdapterSession(client),
        trace_validator=TraceValidator(),
        evaluation_engine=EvaluationEngine(profile),
        expected_adapter_id=expected_identity.adapter_id,
        expected_adapter_version=expected_identity.adapter_version,
        expected_system_id=expected_identity.system_id,
        expected_system_version=expected_identity.system_version,
    )
    try:
        return flow.execute(
            case_id=benchmark_case.case_id,
            prepared_system=prepared,
            query=query,
            repetition=repetition,
            seed=seed,
            started_at=started,
        ).artifact_case
    except httpx.TimeoutException as exc:
        was_cancelled = cancelled()
        status = "cancelled" if was_cancelled else "timeout"
        code = "cancelled" if was_cancelled else "timeout"
        message = str(exc) or "adapter query timed out"
    except (WorkerProtocolError, WorkerRemoteError, httpx.HTTPError) as exc:
        was_cancelled = cancelled()
        status = "cancelled" if was_cancelled else "system_error"
        if was_cancelled:
            code = "cancelled"
        elif isinstance(exc, WorkerProtocolError):
            code = "worker_protocol_error"
        else:
            code = getattr(exc, "code", "adapter_error")
        message = str(exc)
    return EvaluationEngine(profile).evaluate(
        resolver.resolve(benchmark_case.case_id),
        TraceValidationResult(
            record=TraceValidationRecordV2(
                status=ObservationStatus.FAILED,
                reason=message,
            )
        ),
        started_at=started,
        completed_at=datetime.now(UTC),
        repetition=repetition,
        seed=seed,
        status=status,
        error=ArtifactCaseErrorV2(code=code, message=message),
    )


def command_for_seed(command: WorkerCommand, seed: int) -> WorkerCommand:
    environment = dict(command.environment)
    environment.update(
        {
            "PYTHONHASHSEED": str(seed),
            "RAG_EVAL_SEED": str(seed),
        }
    )
    return replace(command, environment=environment)


def watch_cancellation(
    cancelled: Callable[[], bool],
    done: Event,
    process: WorkerHandle,
) -> None:
    while not done.wait(0.05):
        if cancelled():
            process.cancel()
            return


def order_cases(
    cases: list[BenchmarkCaseV2], seed: int
) -> list[BenchmarkCaseV2]:
    """Generate a stable per-seed order without changing selection."""

    def order_key(case: BenchmarkCaseV2) -> tuple[str, str]:
        payload = f"{seed}\0{case.case_id}".encode()
        return hashlib.sha256(payload).hexdigest(), case.case_id

    return sorted(cases, key=order_key)


INGESTION_RPC_RESPONSE_GRACE_SECONDS = 30.0


def ingestion_rpc_timeout(
    command: WorkerCommand,
    adapter_config: Mapping[str, object],
) -> float:
    """Keep the Platform-to-Worker ingest request aligned with Adapter budget."""

    def declared_timeout(key: str) -> float | None:
        value = adapter_config.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            return float(value)
        return None

    candidates = [command.request_timeout_seconds]
    for key in ("ingestion_timeout_seconds", "ingestion_run_timeout_seconds"):
        configured = declared_timeout(key)
        if configured is not None:
            candidates.append(configured + INGESTION_RPC_RESPONSE_GRACE_SECONDS)
    return max(candidates)


def stage_original_document(
    benchmark: NativeBenchmarkReleaseV2,
    source_dir: Path,
) -> OriginalDocumentV2:
    """Stage the Benchmark's one original DOCX and Canonical Catalog."""

    source_dir.mkdir(parents=True, exist_ok=True)
    original = benchmark.original_docx_path
    if original.suffix.lower() != ".docx":
        raise ValueError("Direct Wire 2.0 accepts only an original DOCX")

    source = benchmark.source_identity
    safe_digest = hashlib.sha256(source.document_id.encode()).hexdigest()[:12]
    sandbox_path = source_dir / f"source-00000-{safe_digest}.docx"
    shutil.copyfile(original, sandbox_path)
    if hashlib.sha256(sandbox_path.read_bytes()).hexdigest() != source.source_sha256:
        sandbox_path.unlink(missing_ok=True)
        raise ValueError("staged DOCX differs from the immutable Benchmark identity")
    canonical_sandbox_path = source_dir / f"canonical-00000-{safe_digest}.jsonl"
    canonical_payload = native_canonical_catalog_bytes(benchmark.canonical_snapshot)
    canonical_sandbox_path.write_bytes(canonical_payload)
    canonical_digest = hashlib.sha256(canonical_payload).hexdigest()
    if canonical_digest != source.canonical_catalog_sha256:
        raise ValueError("Canonical observation sidecar differs from Benchmark identity")
    return OriginalDocumentV2(
        document_id=source.document_id,
        source_path=sandbox_path.name,
        source_sha256=source.source_sha256,
        media_type=source.media_type,
        original_name=original.name,
        canonical_catalog_path=canonical_sandbox_path.name,
        canonical_catalog_sha256=canonical_digest,
    )


def validate_original_document(
    document: OriginalDocumentV2,
    plan: ResolvedRunPlanV2,
) -> None:
    """Verify that staged input is exactly the document admitted by the Plan."""

    if (
        document.document_id != plan.original_document.document_id
        or document.source_sha256 != plan.original_document.source_sha256
        or document.media_type != plan.original_document.mime_type
        or document.canonical_catalog_sha256
        != plan.original_document.canonical_catalog_sha256
    ):
        raise ValueError("staged DOCX identity differs from the resolved plan")


__all__ = [
    "RunExecutor",
    "command_for_seed",
    "ingestion_rpc_timeout",
    "order_cases",
    "prepared_model_artifacts",
    "run_latency_warmup",
    "stage_original_document",
    "validate_latency_runtime",
    "validate_original_document",
    "validate_prepared_v2",
    "validate_worker_identity",
]
