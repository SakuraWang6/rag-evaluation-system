"""Standalone FastAPI surface for the local evaluation platform."""

from __future__ import annotations

import json
import logging
import shutil
import sys
import zipfile
from asyncio import CancelledError, Lock as AsyncLock, Task, create_task, gather
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as ThreadEvent
from typing import Any, Literal
from urllib.parse import unquote_to_bytes

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from rag_eval.artifact_contract import artifact_digest
from rag_eval.authoring.models import (
    AnalysisJobStatus,
    AnswerEvidenceCandidate,
    AuthoringState,
    DiscoveryJobStatus,
    DiscoveryMethod,
    GenerationJobStatus,
)
from rag_eval.authoring.storage import MAX_DOCX_BYTES, AuthoringStorageError
from rag_eval.authoring.workflow import (
    AuthoringJobConflictError,
    AuthoringWorkflowError,
    CandidateConflictError,
)
from rag_eval.authoring.quality import (
    AdmissionState,
    AssessmentResult,
    HumanQualityDecisionInput,
)
from rag_eval.comparison import (
    ArtifactComparisonRunV2,
    validate_artifact_comparison_v2,
)
from rag_eval.contracts.research import ComparisonSpec
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec, RuntimeModelSelection
from rag_eval.datasets.docx_render import render_docx_html
from rag_eval.datasets.formal import FormalDatasetError
from rag_eval.execution_provider import ExecutionRequest, cleanup_managed_run
from rag_eval.jobs import TERMINAL_JOB_STATUSES
from rag_eval.products import (
    ConnectionComponentStatus,
    EvaluationDraft,
    EvaluationSubmission,
    ProductMode,
    SystemConnection,
    SystemConnectionReadiness,
    canonical_experiment,
    readiness_api_view,
)
from rag_eval.runtime_admission import (
    NewRunAdmissionError,
    require_no_public_corpus_selector,
)
from rag_eval.service import PlatformService
from rag_eval.secrets import persist_with_secret_rotation
from rag_eval.storage.ids import safe_id
from rag_eval.systems import probe_external_lightrag_service, probe_model_requirement
from rag_eval.llm import (
    LLMConfigurationConflict,
    LLMProviderConfig,
    LLMProviderKind,
    LLMStage,
    LLMStageBinding,
    provider_api_view,
    revision_api_view,
    runtime_provider_config_digest,
)
from rag_eval.reviews import (
    AnswerSupportVerdict,
    CaseReviewSource,
    CaseReviewVerdict,
    SemanticReviewError,
    case_review_overlay_api_view,
    run_review_summary_api_view,
)
from rag_eval.runs.views import (
    RunArtifactCaseCollectionView,
    RunArtifactCaseIndexView,
    RunArtifactCaseView,
    RunArtifactOverviewView,
    RunRecordViewV2,
)


_LOGGER = logging.getLogger(__name__)


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


_PRODUCT_SYSTEM_SECRET_KEYS = frozenset(
    {
        "LLM_BINDING_API_KEY",
        "QUERY_LLM_BINDING_API_KEY",
        "EMBEDDING_BINDING_API_KEY",
        "LIGHTRAG_API_KEY",
    }
)


def _validated_product_system_secrets(values: dict[str, str]) -> dict[str, str]:
    unknown = sorted(set(values).difference(_PRODUCT_SYSTEM_SECRET_KEYS))
    if unknown:
        raise ValueError(
            "unsupported system credential environment key(s): "
            + ", ".join(unknown)
        )
    empty = sorted(key for key, value in values.items() if not value)
    if empty:
        raise ValueError("system credential values cannot be empty: " + ", ".join(empty))
    return dict(values)


class SystemConnectionRequest(APIModel):
    connection: SystemConnection
    secrets: dict[str, str] = {}
    # Existing records require an exact compare-and-swap token so a stale
    # browser tab cannot silently replace a newer system connection.
    expected_updated_at: datetime | None = None

    @model_validator(mode="after")
    def validate_native_route(self) -> SystemConnectionRequest:
        require_no_public_corpus_selector(self.connection.adapter_overrides)
        return self


class LLMProviderRequest(APIModel):
    provider_id: str
    display_name: str
    kind: LLMProviderKind
    endpoint: str
    model: str = ""
    embedding_model: str | None = None
    enabled: bool = True


class LLMStageBindingRequest(APIModel):
    stage: LLMStage
    provider_id: str
    model: str | None = None
    enabled: bool = True
    fallback_provider_id: str | None = None


class LLMConfigurationRequest(APIModel):
    # The WebUI edits the whole provider/binding table.  Requiring its loaded
    # base revision prevents a stale tab from replacing a newer table.
    base_revision_id: str = Field(pattern=r"^llm-config-[a-z0-9-]+$")
    providers: list[LLMProviderRequest]
    bindings: list[LLMStageBindingRequest]
    actor: str = "local-user"
    reason: str = "updated model configuration"
    # Keys are provider IDs. Values are accepted only on the write path and
    # are immediately moved to the local SecretStore; never echo them back.
    secrets: dict[str, str] = {}


class EvaluationFinalizeRequest(APIModel):
    queue: bool = True


class NativeEvaluationDraftRequest(APIModel):
    """Normal product write contract for one release-bound native DOCX run."""

    draft_id: str | None = None
    mode: ProductMode = ProductMode.BASIC
    dataset_release_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    system_id: str = Field(min_length=1)
    profile_id: str = Field(min_length=1)
    profile_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    display_name: str = ""
    adapter_overrides: dict[str, Any] = Field(default_factory=dict)
    query_overrides: dict[str, Any] = Field(default_factory=dict)
    metric_overrides: dict[str, Any] = Field(default_factory=dict)
    # The browser submits only logical provider IDs and model names.  Endpoint
    # URLs, credentials, provider kinds, and configuration digests are resolved
    # from the server-owned, health-checked LLM catalogue before persistence.
    generation_provider_id: str | None = None
    generation_model: str | None = None
    embedding_provider_id: str | None = None
    embedding_model: str | None = None
    case_ids: list[str] | None = None
    seed: int = 0
    repetitions: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def validate_native_route(self) -> NativeEvaluationDraftRequest:
        require_no_public_corpus_selector(self.adapter_overrides)
        runtime_fields = (
            self.generation_provider_id,
            self.generation_model,
            self.embedding_provider_id,
            self.embedding_model,
        )
        if any(value is not None for value in runtime_fields) and not all(
            isinstance(value, str) and value.strip() for value in runtime_fields
        ):
            raise ValueError(
                "generation and embedding provider/model selections must be supplied together"
            )
        if all(isinstance(value, str) and value.strip() for value in runtime_fields):
            if "model" in self.adapter_overrides:
                raise ValueError(
                    "typed runtime model selections cannot be combined with adapter model overrides"
                )
        return self

    def to_stored_draft(
        self,
        *,
        runtime_model_selection: RuntimeModelSelection | None = None,
    ) -> EvaluationDraft:
        values = self.model_dump(
            mode="python",
            exclude={
                "generation_provider_id",
                "generation_model",
                "embedding_provider_id",
                "embedding_model",
            },
        )
        if self.draft_id is None:
            values.pop("draft_id")
        return EvaluationDraft(
            **values,
            formal=False,
            runtime_model_selection=runtime_model_selection,
        )


class ComparisonRequest(APIModel):
    run_ids: list[str]
    tier: ComparisonTier
    comparison_spec: ComparisonSpec | None = None


class AuthoringDiscoveryRequest(APIModel):
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = False
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringQuestionRequest(APIModel):
    target_id: str
    question: str
    language: str = "zh-CN"


class AuthoringTargetRequest(APIModel):
    capability: str
    source_object_ids: list[str]
    primary_object_ids: list[str] | None = None
    context_object_ids: list[str] | None = None
    retrieval_route: list[str]
    distractor_object_ids: list[str] = []
    rationale: str = "manual reviewer target"


class AuthoringQuestionGenerationRequest(APIModel):
    target_id: str
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = False


class AuthoringBatchGenerationRequest(APIModel):
    target_ids: list[str]
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = False
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringGenerationRetryRequest(APIModel):
    target_ids: list[str] | None = None
    remote_consent: bool = False


class AuthoringResolutionRequest(APIModel):
    expected_candidate_version: int = Field(ge=1)
    resolution: AnswerEvidenceCandidate


class AuthoringResolutionGenerationRequest(APIModel):
    expected_candidate_version: int = Field(ge=1)
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = False


class AuthoringReviewRequest(APIModel):
    expected_candidate_version: int = Field(ge=1)
    decision: str
    reviewer: str
    note: str = ""
    edited_question: str | None = None
    edited_resolution: AnswerEvidenceCandidate | None = None
    quality_decision: HumanQualityDecisionInput | None = None


class AuthoringTargetAdmissionReviewRequest(APIModel):
    decision: AssessmentResult
    reviewer: str
    reason: str


class AuthoringTargetBatchAdmissionRequest(APIModel):
    target_ids: list[str] = Field(min_length=1, max_length=50)
    reviewer: str
    reason: str


class AuthoringTargetRevisionRequest(APIModel):
    reviewer: str
    reason: str


class AuthoringQualityJobRequest(APIModel):
    candidate_ids: list[str]
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = False
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringQualityJobRetryRequest(APIModel):
    candidate_ids: list[str] | None = None
    remote_consent: bool = False


class AuthoringDiscoveryRetryRequest(APIModel):
    remote_consent: bool = False


class AuthoringFormalReleaseRequest(APIModel):
    display_name: str | None = None
    release_version: str
    actor: str
    quality_profile: Literal["standard", "successor_pilot"] = "standard"
    known_p0_regressions: list[str] = Field(default_factory=list)


class AuthoringRepresentabilityProfileRequest(APIModel):
    profile_id: str
    system_id: str
    adapter_id: str
    execution_profile_digest: str
    runtime_map: dict[str, Any]


class CaseReviewRequest(APIModel):
    verdict: CaseReviewVerdict
    reviewer: str = "local-reviewer"
    note: str = ""


class AnswerSupportReviewRequest(APIModel):
    verdict: AnswerSupportVerdict
    reviewer: str = "local-reviewer"
    note: str = ""


class SemanticCaseReviewRequest(APIModel):
    remote_consent: bool = False


class RunPresentationRequest(APIModel):
    display_name: str
    actor: str = "local-user"
    note: str = ""


def _authoring_target_api_view(target: Any) -> dict[str, Any]:
    latest = target.admission_assessments[-1] if target.admission_assessments else None
    return {
        **target.model_dump(mode="json"),
        "assessment_result": latest.assessment_result.value if latest is not None else None,
        "admission_state": target.admission_state.value,
        "generation_eligible": target.generation_eligible,
        "migration_required": target.target_revision_digest is None,
    }


def _authoring_analysis_job_api_view(job: Any) -> dict[str, Any]:
    end = job.completed_at or datetime.now(UTC)
    elapsed = (
        max(0.0, (end - job.started_at).total_seconds())
        if job.started_at is not None
        else 0.0
    )
    return {
        **job.model_dump(mode="json"),
        "elapsed_seconds": round(elapsed, 3),
    }


def _product_system_api_view(
    connection: SystemConnection, *, profile_available: bool = True
) -> dict[str, Any]:
    """Project one current, non-secret connection summary for every UI path."""

    observation_current = connection.readiness_observation_is_current
    status = connection.connection_test_status if observation_current else "not_tested"
    not_tested = ConnectionComponentStatus.NOT_TESTED.value
    return {
        "system_id": connection.system_id,
        "display_name": connection.display_name,
        "profile_id": connection.profile_id,
        "profile_version": connection.profile_version,
        "execution_provider": connection.execution_provider,
        "connection_mode": connection.connection_mode,
        "service_url": connection.service_url,
        "provenance_capability": connection.provenance_capability,
        "logical_endpoint_ref": connection.logical_endpoint_ref,
        "configuration_digest": connection.configuration_digest(),
        "secret_keys": sorted(connection.secret_bindings),
        "configured": True,
        "profile_available": profile_available,
        "connection_test_status": status,
        "last_connection_tested_at": (
            connection.last_connection_tested_at if observation_current else None
        ),
        "connection_test_config_digest": (
            connection.connection_test_config_digest if observation_current else None
        ),
        "worker_test_status": (
            connection.worker_test_status.value if observation_current else not_tested
        ),
        "generation_model_test_status": (
            connection.generation_model_test_status.value
            if observation_current
            else not_tested
        ),
        "embedding_model_test_status": (
            connection.embedding_model_test_status.value
            if observation_current
            else not_tested
        ),
        "connection_test_messages": (
            connection.connection_test_messages if observation_current else {}
        ),
        "readiness_current": profile_available and connection.readiness_is_current,
        "updated_at": connection.updated_at,
    }


def _product_system_profile_available(
    service: PlatformService, connection: SystemConnection
) -> bool:
    assert service.products is not None
    try:
        service.products.profiles.get(
            connection.profile_id, connection.profile_version
        )
    except FileNotFoundError:
        return False
    return True


def _run_product_system_readiness(
    service: PlatformService,
    connection: SystemConnection,
    *,
    transient_secrets: dict[str, str] | None = None,
) -> tuple[SystemConnectionReadiness, str, str]:
    """Run all three readiness checks without mutating product configuration."""

    requirements = service.system_resolver.readiness_requirements(
        connection,
        transient_secrets=transient_secrets,
    )
    test_run_id = f"connection-test-{safe_id(connection.system_id)}-{uuid4_hex()}"
    sandbox = service.paths.product_uploads / test_run_id
    source, work = sandbox / "source", sandbox / "work"
    source.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    worker_status = ConnectionComponentStatus.FAILED
    worker_message: str | None = None
    handle = None
    try:
        handle = service.providers.get(requirements.system.provider).start(
            ExecutionRequest(
                command=requirements.system.command,
                run_id=test_run_id,
                log_path=sandbox / "worker.log",
                source_dir=source,
                work_dir=work,
            )
        )
        identity = handle.client.health().identity
        if identity.system_id != connection.system_id:
            raise ValueError(
                "Worker health identity does not match the selected system"
            )
        if identity.adapter_id != requirements.system.command.adapter_id:
            raise ValueError(
                "Worker health identity does not match the selected adapter"
            )
        worker_status = ConnectionComponentStatus.PASSED
    except Exception as exc:
        worker_message = str(exc)[:500]
    finally:
        if handle is not None:
            with suppress(Exception):
                handle.stop()

    if connection.connection_mode == "direct_service":
        service_status, service_message = probe_external_lightrag_service(
            requirements.generation
        )
        generation_status = embedding_status = service_status
        generation_message = (
            service_message
            if service_status == ConnectionComponentStatus.FAILED
            else "external LightRAG health passed; answer execution is available, but model identity is service-owned and unverified"
        )
        embedding_message = (
            service_message
            if service_status == ConnectionComponentStatus.FAILED
            else "external index is service-owned; Platform ingestion, retrieval trace, and canonical provenance are unavailable"
        )
    else:
        generation_status, generation_message = probe_model_requirement(
            requirements.generation
        )
        embedding_status, embedding_message = probe_model_requirement(
            requirements.embedding
        )
    shutil.rmtree(sandbox, ignore_errors=True)
    return (
        SystemConnectionReadiness(
            configuration_digest=requirements.configuration_digest,
            effective_endpoint_identity_digest=(
                requirements.effective_endpoint_identity_digest
            ),
            worker_status=worker_status,
            generation_model_status=generation_status,
            embedding_model_status=embedding_status,
            worker_message=worker_message,
            generation_model_message=generation_message,
            embedding_model_message=embedding_message,
        ),
        requirements.system.command.adapter_id,
        requirements.system.provider,
    )


def _system_readiness_response(
    readiness: SystemConnectionReadiness,
    *,
    system_id: str,
    adapter_id: str,
    execution_provider: str,
) -> dict[str, Any]:
    result = {
        **readiness_api_view(readiness),
        "system_id": system_id,
        "adapter_id": adapter_id,
        "execution_provider": execution_provider,
    }
    checks = [
        {
            "check_id": "worker",
            "status": readiness.worker_status.value,
            "detail": readiness.worker_message or "",
        },
        {
            "check_id": "generation_model",
            "status": readiness.generation_model_status.value,
            "detail": readiness.generation_model_message or "",
        },
        {
            "check_id": "embedding_model",
            "status": readiness.embedding_model_status.value,
            "detail": readiness.embedding_model_message or "",
        },
    ]
    result["checks"] = checks
    result["detail"] = "; ".join(
        item["detail"] for item in checks if item["status"] == "failed" and item["detail"]
    ) or None
    return result


def _upload_filename(request: Request) -> str:
    """Read an ASCII-safe UTF-8 filename header while accepting legacy ASCII."""

    value = request.headers.get("x-rag-eval-filename", "")
    if not value.startswith("utf-8''"):
        return value
    try:
        return unquote_to_bytes(value.removeprefix("utf-8''")).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="uploaded filename is not valid UTF-8") from exc


def _managed_product_connection_candidate(
    service: PlatformService,
    connection: SystemConnection,
    *,
    existing_secret_bindings: dict[str, str],
) -> SystemConnection:
    """Strip process-launch inputs that are never browser-owned."""

    if service.products is None:
        raise ValueError("product layer is disabled")
    profile = service.products.profiles.get(
        connection.profile_id,
        connection.profile_version,
    )
    if connection.system_id != profile.system_id:
        raise ValueError("system_id must match the selected standard profile")
    if connection.logical_endpoint_ref != profile.default_logical_endpoint:
        raise ValueError(
            "logical endpoint must match the selected standard profile"
        )
    unknown_existing = sorted(
        set(existing_secret_bindings).difference(_PRODUCT_SYSTEM_SECRET_KEYS)
    )
    if unknown_existing:
        raise ValueError(
            "saved system contains unsupported credential environment key(s): "
            + ", ".join(unknown_existing)
        )
    return connection.model_copy(
        update={
            # The Basic product route always chooses a trusted interpreter.
            # A request body cannot turn connection testing into process
            # execution of an arbitrary local file.
            "python_executable": service.standard_worker_python(
                connection.profile_id,
                sys.executable,
            ),
            # Standard profiles and server-resolved runtime model bindings own
            # their complete launch environment.  Browser-provided environment
            # variables could otherwise override PYTHONPATH/loader settings or
            # silently redirect model traffic.
            "non_secret_environment": {},
            "secret_bindings": dict(existing_secret_bindings),
        }
    )


def create_app(
    service: PlatformService, *, start_supervisor: bool = True
) -> FastAPI:
    authoring_analysis_tasks: set[Task[None]] = set()
    authoring_shutdown_requested = ThreadEvent()
    product_system_test_locks: dict[str, AsyncLock] = {}

    async def run_authoring_analysis_job(
        authoring_dataset_id: str, job_id: str
    ) -> None:
        """Execute durable analysis outside both the loop and request scope."""

        assert service.authoring is not None
        await run_in_threadpool(
            service.authoring.run_analysis_job,
            authoring_dataset_id,
            job_id=job_id,
            should_interrupt=authoring_shutdown_requested.is_set,
        )

    def schedule_authoring_analysis_job(
        authoring_dataset_id: str, job_id: str
    ) -> None:
        # Starlette BackgroundTasks keeps the ASGI request scope (and its
        # HTTP/1.1 connection) alive until a sync task finishes.  A multi-minute
        # DOCX parse must instead be owned by the application.  The durable job
        # record remains the source of truth and startup recovery still resumes
        # queued/running work after an ungraceful process exit.
        task = create_task(
            run_authoring_analysis_job(authoring_dataset_id, job_id),
            name=f"authoring-analysis:{authoring_dataset_id}:{job_id}",
        )
        authoring_analysis_tasks.add(task)

        def finished(completed: Task[None]) -> None:
            authoring_analysis_tasks.discard(completed)
            if completed.cancelled():
                return
            error = completed.exception()
            if error is not None:
                _LOGGER.error(
                    "authoring analysis task failed outside its durable runner",
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(finished)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        resume_task: Task[None] | None = None
        authoring_shutdown_requested.clear()
        if start_supervisor:
            service.supervisor.start()
            review_coordinators = tuple(
                coordinator
                for coordinator in (
                    service.semantic_review_coordinator,
                    service.semantic_support_review_coordinator,
                )
                if coordinator is not None
            )
            if service.automatic_semantic_reviews_enabled:
                for coordinator in review_coordinators:
                    # Opt-in installations resume only interrupted batches;
                    # completed Runs are never scanned or rewritten.
                    coordinator.resume_pending()
            else:
                for coordinator in review_coordinators:
                    # The safe default never turns a restart into fresh model
                    # work. Persist a terminal, observable state instead of
                    # leaving an orphaned batch looking permanently active.
                    coordinator.cancel_pending()
        if service.product_enabled and service.authoring is not None:
            async def resume_dataset_background_jobs(dataset: Any) -> None:
                if authoring_shutdown_requested.is_set():
                    return
                analysis_jobs = await run_in_threadpool(
                    service.authoring.list_analysis_jobs,
                    dataset.authoring_dataset_id,
                )
                for job in analysis_jobs:
                    if job.state not in {
                        AnalysisJobStatus.QUEUED,
                        AnalysisJobStatus.RUNNING,
                    }:
                        continue
                    result = await run_in_threadpool(
                        service.authoring.run_analysis_job,
                        dataset.authoring_dataset_id,
                        job_id=job.job_id,
                        should_interrupt=authoring_shutdown_requested.is_set,
                    )
                    if (
                        authoring_shutdown_requested.is_set()
                        or result.state != AnalysisJobStatus.COMPLETED
                    ):
                        return

                generation_jobs = await run_in_threadpool(
                    service.authoring.workflow.list_generation_jobs, dataset
                )
                for job in generation_jobs:
                    if authoring_shutdown_requested.is_set():
                        return
                    if job.state not in {
                        GenerationJobStatus.QUEUED,
                        GenerationJobStatus.RUNNING,
                    }:
                        continue
                    await run_in_threadpool(
                        service.authoring.workflow.run_generation_job,
                        dataset,
                        job_id=job.job_id,
                    )

                discovery_jobs = await run_in_threadpool(
                    service.authoring.workflow.list_discovery_jobs, dataset
                )
                for job in discovery_jobs:
                    if authoring_shutdown_requested.is_set():
                        return
                    if job.state not in {
                        DiscoveryJobStatus.QUEUED,
                        DiscoveryJobStatus.RUNNING,
                    }:
                        continue
                    await run_in_threadpool(
                        service.authoring.workflow.run_discovery_job,
                        dataset,
                        job_id=job.job_id,
                    )

                quality_jobs = await run_in_threadpool(
                    service.authoring.workflow.list_quality_assessment_jobs,
                    dataset,
                )
                for job in quality_jobs:
                    if authoring_shutdown_requested.is_set():
                        return
                    if job.state not in {
                        GenerationJobStatus.QUEUED,
                        GenerationJobStatus.RUNNING,
                    }:
                        continue
                    await run_in_threadpool(
                        service.authoring.workflow.run_quality_assessment_job,
                        dataset,
                        job_id=job.job_id,
                    )

            async def resume_authoring_background_jobs() -> None:
                datasets = await run_in_threadpool(service.authoring.list)
                if authoring_shutdown_requested.is_set():
                    return
                outcomes = await gather(
                    *(resume_dataset_background_jobs(dataset) for dataset in datasets),
                    return_exceptions=True,
                )
                for error in outcomes:
                    if isinstance(error, BaseException):
                        _LOGGER.error(
                            "authoring startup recovery failed for one dataset",
                            exc_info=(type(error), error, error.__traceback__),
                        )

            resume_task = create_task(resume_authoring_background_jobs())
        try:
            yield
        finally:
            authoring_shutdown_requested.set()
            if resume_task is not None and not resume_task.done():
                with suppress(CancelledError):
                    await resume_task
            # Graceful shutdown must not abandon a worker that may still be
            # committing a Canonical snapshot.  Hard process exits remain
            # covered by the persisted QUEUED/RUNNING recovery path above.
            for task in tuple(authoring_analysis_tasks):
                with suppress(CancelledError):
                    await task
            if start_supervisor:
                service.supervisor.stop()

    app = FastAPI(
        title="RAG Evaluation Platform",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^http://(?:127\.0\.0\.1|localhost):\d+$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-RAG-EVAL-Filename"],
    )

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "schema_version": 2,
            "producer": "rag_eval_platform",
            "product_layer_enabled": service.product_enabled,
        }

    def formal_release_display_name(item: Any) -> str:
        if item.display_name:
            return item.display_name
        # Older releases did not store a product-facing name.  Their retained
        # Word file is the best local label; when that workspace has gone, the
        # semantic release version is still more useful than an opaque ID.
        try:
            assert service.formal_datasets is not None
            source_name = service.formal_datasets.source_filename(item.release_id)
            return Path(source_name).stem or source_name
        except (AssertionError, FileNotFoundError, OSError, ValueError):
            return item.release_version

    def require_authoring():
        if not service.product_enabled or service.authoring is None:
            raise HTTPException(status_code=404, detail="authoring product layer is disabled")
        return service.authoring

    @app.get("/api/v1/authoring/datasets")
    async def list_authoring_datasets() -> list[dict[str, Any]]:
        authoring = require_authoring()
        datasets = authoring.list()
        # Compatibility migration for workspaces published before the direct
        # formal-release flow closed their state.  The source workspace stays
        # private provenance, never a draft the product UI should resume.
        if service.formal_datasets is not None:
            release_ids_by_dataset: dict[str, list[str]] = {}
            for release in service.formal_datasets.releases.list(include_removed=True):
                release_ids_by_dataset.setdefault(release.dataset_id, []).append(release.release_id)
            normalized = []
            for item in datasets:
                release_ids = release_ids_by_dataset.get(item.authoring_dataset_id, [])
                if release_ids and item.state is not AuthoringState.FORMAL_RELEASED:
                    item = authoring.workflow.mark_formal_released(
                        item, release_id=release_ids[-1]
                    )
                    # Retain all linked releases where a prior API user has
                    # intentionally created immutable successors.
                    if set(item.formal_release_ids) != set(release_ids):
                        item = authoring.store.save(
                            item.model_copy(
                                update={
                                    "formal_release_ids": list(
                                        dict.fromkeys([*item.formal_release_ids, *release_ids])
                                    )
                                }
                            )
                        )
                normalized.append(item)
            datasets = normalized
        return [item.model_dump(mode="json") for item in datasets]

    @app.post("/api/v1/authoring/datasets", status_code=201)
    async def upload_authoring_docx(request: Request) -> dict[str, Any]:
        """Upload raw DOCX bytes into private local authoring storage.

        Multipart is intentionally avoided so the product has the same bounded,
        streaming-compatible raw-body contract as Bundle ZIP upload.
        """

        authoring = require_authoring()
        filename = _upload_filename(request)
        try:
            declared_length = request.headers.get("content-length")
            if declared_length is not None:
                try:
                    if int(declared_length) > MAX_DOCX_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="uploaded DOCX exceeds the 128 MiB limit",
                        )
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="Content-Length must be an integer",
                    ) from exc
            payload = bytearray()
            async for chunk in request.stream():
                if len(payload) + len(chunk) > MAX_DOCX_BYTES:
                    # Stop consuming the request as soon as the bounded raw
                    # upload contract is violated.  `request.body()` would
                    # first buffer an attacker-controlled body without limit.
                    raise HTTPException(
                        status_code=413,
                        detail="uploaded DOCX exceeds the 128 MiB limit",
                    )
                payload.extend(chunk)
            dataset = authoring.upload_docx(
                filename=filename,
                payload=bytes(payload),
            )
            return dataset.model_dump(mode="json")
        except HTTPException:
            raise
        except (AuthoringStorageError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}")
    async def get_authoring_dataset(authoring_dataset_id: str) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: authoring.get(authoring_dataset_id).model_dump(mode="json")
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/analyze")
    async def analyze_authoring_dataset(authoring_dataset_id: str) -> dict[str, Any]:
        """Compatibility endpoint; new clients should use durable analysis jobs."""

        authoring = require_authoring()
        try:
            analyzed = await run_in_threadpool(
                authoring.analyze, authoring_dataset_id
            )
            return analyzed.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/analysis-jobs")
    async def list_authoring_analysis_jobs(
        authoring_dataset_id: str,
    ) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: [
                    _authoring_analysis_job_api_view(item)
                    for item in authoring.list_analysis_jobs(authoring_dataset_id)
                ]
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/analysis-jobs",
        status_code=202,
    )
    async def create_authoring_analysis_job(
        authoring_dataset_id: str,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            job = await run_in_threadpool(
                authoring.create_analysis_job, authoring_dataset_id
            )
            schedule_authoring_analysis_job(authoring_dataset_id, job.job_id)
            return _authoring_analysis_job_api_view(job)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/analysis-jobs/{job_id}/cancel"
    )
    async def cancel_authoring_analysis_job(
        authoring_dataset_id: str, job_id: str
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            job = await run_in_threadpool(
                authoring.cancel_analysis_job,
                authoring_dataset_id,
                job_id=job_id,
            )
            return _authoring_analysis_job_api_view(job)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="authoring dataset or analysis job not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/analysis-jobs/{job_id}/retry",
        status_code=202,
    )
    async def retry_authoring_analysis_job(
        authoring_dataset_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            job = await run_in_threadpool(
                authoring.retry_analysis_job,
                authoring_dataset_id,
                job_id=job_id,
            )
            schedule_authoring_analysis_job(authoring_dataset_id, job.job_id)
            return _authoring_analysis_job_api_view(job)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="authoring dataset or analysis job not found"
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/canonical")
    async def get_authoring_canonical_view(authoring_dataset_id: str) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            view = authoring.canonical_view(authoring_dataset_id)
            return {
                "view": view.model_dump(mode="json"),
                "execution_markdown": authoring.canonical_markdown(authoring_dataset_id),
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/document")
    async def get_authoring_document_view(authoring_dataset_id: str) -> dict[str, Any]:
        """Read the source-faithful authoring document with Canonical IDs for highlighting."""

        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: authoring.document_view(authoring_dataset_id).model_dump(mode="json")
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/source")
    async def download_authoring_source(authoring_dataset_id: str) -> FileResponse:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            return FileResponse(
                authoring.store.source_path(authoring_dataset_id),
                media_type=dataset.source.mime_type,
                filename=dataset.source.original_filename,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/document/native", response_class=HTMLResponse)
    async def render_authoring_document_native(authoring_dataset_id: str) -> HTMLResponse:
        """Render the uploaded DOCX with its native OOXML structure preserved."""

        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            content = await run_in_threadpool(
                lambda: render_docx_html(
                    authoring.store.source_path(authoring_dataset_id),
                    dataset.source.original_filename,
                )
            )
            return HTMLResponse(content=content)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=422, detail=f"DOCX native rendering failed: {exc}") from exc

    @app.delete("/api/v1/authoring/datasets/{authoring_dataset_id}", status_code=204)
    async def delete_authoring_dataset(authoring_dataset_id: str) -> None:
        """Permanently remove one archived local authoring workspace only."""

        authoring = require_authoring()
        try:
            authoring.delete(authoring_dataset_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/archive")
    async def archive_authoring_dataset(authoring_dataset_id: str) -> dict[str, Any]:
        """Soft-archive an editable authoring workspace without losing history."""

        authoring = require_authoring()
        try:
            return authoring.archive(authoring_dataset_id).model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/targets")
    async def list_authoring_targets(
        authoring_dataset_id: str,
        generation_eligible: bool | None = None,
        admission_state: AdmissionState | None = None,
    ) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            def load_targets() -> list[dict[str, Any]]:
                targets = authoring.workflow.list_targets(
                    authoring.get(authoring_dataset_id)
                )
                if generation_eligible is not None:
                    targets = [
                        item
                        for item in targets
                        if item.generation_eligible is generation_eligible
                    ]
                if admission_state is not None:
                    targets = [
                        item
                        for item in targets
                        if item.admission_state == admission_state
                    ]
                return [_authoring_target_api_view(item) for item in targets]

            return await run_in_threadpool(load_targets)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/targets/successor-pilot-selection"
    )
    async def select_authoring_successor_pilot_targets(
        authoring_dataset_id: str,
    ) -> dict[str, object]:
        authoring = require_authoring()
        try:
            selection = authoring.workflow.select_successor_pilot_targets(
                authoring.get(authoring_dataset_id)
            )
            return selection.api_view()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/targets/{target_id}/preview")
    async def get_authoring_target_preview(authoring_dataset_id: str, target_id: str) -> dict[str, Any]:
        """Read-only source projection used by the authoring review screen."""

        authoring = require_authoring()
        try:
            return authoring.workflow.target_preview(authoring.get(authoring_dataset_id), target_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/targets/discover")
    async def discover_authoring_targets(authoring_dataset_id: str, request: AuthoringDiscoveryRequest) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            targets = await run_in_threadpool(
                authoring.workflow.discover_targets,
                dataset,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
                timeout_seconds=request.timeout_seconds,
            )
            return [_authoring_target_api_view(item) for item in targets]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/discovery-jobs")
    async def list_authoring_discovery_jobs(authoring_dataset_id: str) -> list[dict[str, Any]]:
        """Read durable target-discovery progress after a page refresh/reopen."""

        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: [
                    item.model_dump(mode="json")
                    for item in authoring.workflow.list_discovery_jobs(
                        authoring.get(authoring_dataset_id)
                    )
                ]
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/discovery-jobs", status_code=202)
    async def create_authoring_discovery_job(
        authoring_dataset_id: str,
        request: AuthoringDiscoveryRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        """Queue long-running target discovery without holding the HTTP request."""

        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.create_discovery_job(
                dataset,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
                timeout_seconds=request.timeout_seconds,
            )
            background_tasks.add_task(
                authoring.workflow.run_discovery_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/discovery-jobs/{job_id}/cancel"
    )
    async def cancel_authoring_discovery_job(
        authoring_dataset_id: str, job_id: str
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            return authoring.workflow.cancel_discovery_job(
                dataset, job_id=job_id
            ).model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="authoring dataset or target discovery job not found"
            ) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/discovery-jobs/{job_id}/retry",
        status_code=202,
    )
    async def retry_authoring_discovery_job(
        authoring_dataset_id: str,
        job_id: str,
        background_tasks: BackgroundTasks,
        request: AuthoringDiscoveryRetryRequest = AuthoringDiscoveryRetryRequest(),
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.retry_discovery_job(
                dataset,
                job_id=job_id,
                remote_consent=request.remote_consent,
            )
            background_tasks.add_task(
                authoring.workflow.run_discovery_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="authoring dataset or target discovery job not found"
            ) from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/targets", status_code=201)
    async def create_authoring_target(
        authoring_dataset_id: str, request: AuthoringTargetRequest
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            target = authoring.workflow.create_target(
                dataset,
                capability=request.capability,
                source_object_ids=request.source_object_ids,
                retrieval_route=request.retrieval_route,
                primary_object_ids=request.primary_object_ids,
                context_object_ids=request.context_object_ids,
                distractor_object_ids=request.distractor_object_ids,
                rationale=request.rationale,
            )
            return _authoring_target_api_view(target)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/targets/{target_id}/admission-reviews"
    )
    async def review_authoring_target_admission(
        authoring_dataset_id: str,
        target_id: str,
        request: AuthoringTargetAdmissionReviewRequest,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            target = authoring.workflow.review_target_admission(
                authoring.get(authoring_dataset_id),
                target_id=target_id,
                decision=request.decision,
                reviewer=request.reviewer,
                reason=request.reason,
            )
            return _authoring_target_api_view(target)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/targets/admission-reviews/batch"
    )
    async def batch_admit_authoring_targets(
        authoring_dataset_id: str,
        request: AuthoringTargetBatchAdmissionRequest,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            targets = authoring.workflow.batch_admit_targets(
                authoring.get(authoring_dataset_id),
                target_ids=request.target_ids,
                reviewer=request.reviewer,
                reason=request.reason,
            )
            return {
                "targets": [_authoring_target_api_view(item) for item in targets]
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/targets/{target_id}/revisions",
        status_code=201,
    )
    async def create_authoring_target_revision(
        authoring_dataset_id: str,
        target_id: str,
        request: AuthoringTargetRevisionRequest,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            original, successor = authoring.workflow.create_target_revision(
                authoring.get(authoring_dataset_id),
                target_id=target_id,
                reviewer=request.reviewer,
                reason=request.reason,
            )
            return {
                "superseded": _authoring_target_api_view(original),
                "successor": _authoring_target_api_view(successor),
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/targets/reassess"
    )
    async def reassess_legacy_authoring_targets(
        authoring_dataset_id: str,
    ) -> dict[str, Any]:
        """Atomically migrate and structurally reassess legacy target metadata."""

        authoring = require_authoring()
        try:
            targets, summary = authoring.workflow.migrate_and_reassess_targets(
                authoring.get(authoring_dataset_id)
            )
            return {
                "summary": summary,
                "targets": [_authoring_target_api_view(item) for item in targets],
            }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates")
    async def list_authoring_candidates(authoring_dataset_id: str) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: [
                    item.model_dump(mode="json")
                    for item in authoring.workflow.list_candidates(
                        authoring.get(authoring_dataset_id)
                    )
                ]
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}/quality-assessments"
    )
    async def list_authoring_candidate_quality_assessments(
        authoring_dataset_id: str, candidate_id: str
    ) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            authoring.workflow.get_candidate(dataset, candidate_id)
            return [
                {
                    **item.model_dump(mode="json"),
                    "stale": authoring.workflow.quality_assessment_is_stale(
                        dataset, item
                    ),
                }
                for item in authoring.workflow.list_quality_assessments(
                    dataset, candidate_id=candidate_id
                )
            ]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or candidate not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}/quality-assessments/structural"
    )
    async def refresh_authoring_candidate_structural_quality_assessment(
        authoring_dataset_id: str, candidate_id: str
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            def refresh() -> dict[str, Any]:
                assessment = authoring.workflow.refresh_structural_quality_assessment(
                    authoring.get(authoring_dataset_id), candidate_id=candidate_id
                )
                return {**assessment.model_dump(mode="json"), "stale": False}

            return await run_in_threadpool(
                refresh
            )
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="authoring dataset or candidate not found"
            ) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/quality-jobs")
    async def list_authoring_quality_jobs(
        authoring_dataset_id: str,
    ) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: [
                    item.model_dump(mode="json")
                    for item in authoring.workflow.list_quality_assessment_jobs(
                        authoring.get(authoring_dataset_id)
                    )
                ]
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/quality-jobs",
        status_code=202,
    )
    async def create_authoring_quality_job(
        authoring_dataset_id: str,
        request: AuthoringQualityJobRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.create_quality_assessment_job(
                dataset,
                candidate_ids=request.candidate_ids,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
                timeout_seconds=request.timeout_seconds,
            )
            background_tasks.add_task(
                authoring.workflow.run_quality_assessment_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/quality-jobs/{job_id}/cancel"
    )
    async def cancel_authoring_quality_job(
        authoring_dataset_id: str, job_id: str
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            return authoring.workflow.cancel_quality_assessment_job(
                authoring.get(authoring_dataset_id), job_id=job_id
            ).model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="quality assessment job not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/v1/authoring/datasets/{authoring_dataset_id}/quality-jobs/{job_id}/retry",
        status_code=202,
    )
    async def retry_authoring_quality_job(
        authoring_dataset_id: str,
        job_id: str,
        request: AuthoringQualityJobRetryRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.retry_quality_assessment_job(
                dataset,
                job_id=job_id,
                candidate_ids=request.candidate_ids,
                remote_consent=request.remote_consent,
            )
            background_tasks.add_task(
                authoring.workflow.run_quality_assessment_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="quality assessment job not found") from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/representability-profiles")
    async def list_authoring_representability_profiles(authoring_dataset_id: str) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            return [
                item.model_dump(mode="json")
                for item in authoring.workflow.list_representability_profiles(dataset)
            ]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/representability-profiles", status_code=201)
    async def register_authoring_representability_profile(
        authoring_dataset_id: str,
        request: AuthoringRepresentabilityProfileRequest,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            profile = authoring.workflow.register_representability_profile(
                dataset,
                profile_id=request.profile_id,
                system_id=request.system_id,
                adapter_id=request.adapter_id,
                execution_profile_digest=request.execution_profile_digest,
                runtime_map=request.runtime_map,
            )
            return profile.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates", status_code=201)
    async def create_authoring_question(authoring_dataset_id: str, request: AuthoringQuestionRequest) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            candidate = authoring.workflow.create_question(authoring.get(authoring_dataset_id), target_id=request.target_id, question=request.question, language=request.language)
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/generate", status_code=201)
    async def generate_authoring_question(authoring_dataset_id: str, request: AuthoringQuestionGenerationRequest) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            candidate = authoring.workflow.generate_question(authoring.get(authoring_dataset_id), target_id=request.target_id, provider=request.provider, seed=request.seed, remote_consent=request.remote_consent)
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/generate-proposal", status_code=201)
    async def generate_authoring_question_and_answer(
        authoring_dataset_id: str,
        request: AuthoringQuestionGenerationRequest,
    ) -> dict[str, Any]:
        """Generate one reviewable question + answer + source evidence proposal."""

        authoring = require_authoring()
        try:
            candidate = authoring.workflow.generate_question_and_answer(
                authoring.get(authoring_dataset_id),
                target_id=request.target_id,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
            )
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/generation-jobs")
    async def list_authoring_generation_jobs(authoring_dataset_id: str) -> list[dict[str, Any]]:
        """List persisted batch-generation jobs for reopening the authoring flow."""

        authoring = require_authoring()
        try:
            return await run_in_threadpool(
                lambda: [
                    item.model_dump(mode="json")
                    for item in authoring.workflow.list_generation_jobs(
                        authoring.get(authoring_dataset_id)
                    )
                ]
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/generation-jobs", status_code=202)
    async def create_authoring_generation_job(
        authoring_dataset_id: str,
        request: AuthoringBatchGenerationRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        """Queue a durable batch proposal job and return before model work runs."""

        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.create_generation_job(
                dataset,
                target_ids=request.target_ids,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
                timeout_seconds=request.timeout_seconds,
            )
            background_tasks.add_task(
                authoring.workflow.run_generation_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/generation-jobs/{job_id}/cancel")
    async def cancel_authoring_generation_job(
        authoring_dataset_id: str, job_id: str
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            job = authoring.workflow.cancel_generation_job(
                authoring.get(authoring_dataset_id), job_id=job_id
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or generation job not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/generation-jobs/{job_id}/retry", status_code=202)
    async def retry_authoring_generation_job(
        authoring_dataset_id: str,
        job_id: str,
        request: AuthoringGenerationRetryRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            dataset = authoring.get(authoring_dataset_id)
            job = authoring.workflow.retry_generation_job(
                dataset,
                job_id=job_id,
                target_ids=request.target_ids,
                remote_consent=request.remote_consent,
            )
            background_tasks.add_task(
                authoring.workflow.run_generation_job,
                dataset,
                job_id=job.job_id,
            )
            return job.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or generation job not found") from exc
        except AuthoringJobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}")
    async def get_authoring_candidate(authoring_dataset_id: str, candidate_id: str) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            return authoring.workflow.get_candidate(authoring.get(authoring_dataset_id), candidate_id).model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or candidate not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}/resolve")
    async def resolve_authoring_answer_evidence(authoring_dataset_id: str, candidate_id: str, request: AuthoringResolutionRequest) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            candidate = authoring.workflow.resolve_answer_evidence(
                authoring.get(authoring_dataset_id),
                candidate_id=candidate_id,
                resolution=request.resolution,
                expected_candidate_version=request.expected_candidate_version,
            )
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or candidate not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}/resolve/generate")
    async def generate_authoring_answer_evidence(authoring_dataset_id: str, candidate_id: str, request: AuthoringResolutionGenerationRequest) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            candidate = authoring.workflow.generate_answer_evidence(
                authoring.get(authoring_dataset_id),
                candidate_id=candidate_id,
                provider=request.provider,
                seed=request.seed,
                remote_consent=request.remote_consent,
                expected_candidate_version=request.expected_candidate_version,
            )
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or candidate not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/candidates/{candidate_id}/review")
    async def review_authoring_candidate(authoring_dataset_id: str, candidate_id: str, request: AuthoringReviewRequest) -> dict[str, Any]:
        authoring = require_authoring()
        try:
            candidate = authoring.workflow.review(
                authoring.get(authoring_dataset_id),
                candidate_id=candidate_id,
                decision=request.decision,
                reviewer=request.reviewer,
                note=request.note,
                edited_question=request.edited_question,
                edited_resolution=request.edited_resolution,
                quality_decision=request.quality_decision,
                expected_candidate_version=request.expected_candidate_version,
            )
            return candidate.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset or candidate not found") from exc
        except CandidateConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/reviews")
    async def list_authoring_reviews(authoring_dataset_id: str) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            return [item.model_dump(mode="json") for item in authoring.workflow.list_reviews(authoring.get(authoring_dataset_id))]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc

    @app.get("/api/v1/authoring/datasets/{authoring_dataset_id}/approved")
    async def list_authoring_approved(authoring_dataset_id: str) -> list[dict[str, Any]]:
        authoring = require_authoring()
        try:
            return [item.model_dump(mode="json") for item in authoring.workflow.list_approved(authoring.get(authoring_dataset_id))]
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc

    @app.post("/api/v1/authoring/datasets/{authoring_dataset_id}/formal-releases", status_code=201)
    async def publish_authoring_formal_release(
        authoring_dataset_id: str,
        request: AuthoringFormalReleaseRequest,
    ) -> dict[str, Any]:
        """Freeze all currently approved Cases as one immutable Dataset Release."""

        authoring = require_authoring()
        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            # Publication and background-job creation share this lock.  The
            # active-job check therefore protects both sides of the freeze:
            # no queued/running writer can already exist and none can be
            # enqueued between the check and FORMAL_RELEASED transition.
            with authoring.store.mutation_lock:
                dataset = authoring.get(authoring_dataset_id)
                active = authoring.active_background_jobs(authoring_dataset_id)
                if active:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "authoring workspace has active background job(s): "
                            + ", ".join(active)
                        ),
                    )
                approved = authoring.workflow.list_approved(dataset)
                if not approved:
                    raise AuthoringWorkflowError("at least one approved question is required before publication")
                predecessors = [
                    item
                    for item in service.formal_datasets.releases.list(include_removed=True)
                    if item.dataset_id == authoring_dataset_id
                ]
                parent_release_id = (
                    max(predecessors, key=lambda item: item.created_at).release_id
                    if predecessors
                    else None
                )
                release = service.formal_datasets.freeze(
                    authoring_dataset_id,
                    display_name=request.display_name,
                    release_version=request.release_version,
                    case_ids=tuple(item.case_id for item in approved),
                    actor=request.actor,
                    parent_release_id=parent_release_id,
                    quality_profile=request.quality_profile,
                    known_p0_regressions=tuple(request.known_p0_regressions),
                )
                authoring.workflow.mark_formal_released(dataset, release_id=release.release_id)
                return {
                    "release_id": release.release_id,
                    "dataset_id": release.dataset_id,
                    "name": release.display_name,
                    "version": release.release_version,
                    "case_count": len(release.cases),
                    "gold_count": len(release.gold),
                }
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="authoring dataset not found") from exc
        except (ValueError, AuthoringWorkflowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/product/formal-datasets")
    async def formal_datasets() -> dict[str, Any]:
        """Expose immutable Benchmark Releases and direct-native readiness."""
        if service.formal_datasets is None:
            return {"releases": []}

        def build_catalog() -> dict[str, Any]:
            assert service.formal_datasets is not None
            releases: list[dict[str, Any]] = []
            for item in service.formal_datasets.releases.list():
                runnable = True
                runtime_reason: str | None = None
                try:
                    service.formal_datasets.native_benchmark_catalog_readiness(
                        item.release_id
                    )
                except (OSError, ValueError) as exc:
                    runnable = False
                    runtime_reason = str(exc)
                releases.append(
                    {
                        "release_id": item.release_id,
                        "dataset_id": item.dataset_id,
                        "name": formal_release_display_name(item),
                        "version": item.release_version,
                        "release_digest": item.release_digest,
                        "parent_release_id": item.parent_release_id,
                        "case_count": len(item.cases),
                        "gold_count": len(item.gold),
                        "canonical_digest": item.document.canonical_digest,
                        "validation_report_digest": item.validation_report_digest,
                        "runnable": runnable,
                        "runtime_reason": runtime_reason,
                    }
                )
            return {
                "releases": sorted(releases, key=lambda value: value["release_id"])
            }

        return await run_in_threadpool(build_catalog)

    @app.get("/api/v1/product/formal-datasets/{release_id}/content")
    async def formal_dataset_content(release_id: str) -> dict[str, Any]:
        """Return the compatibility all-Case inspection view for local UI.

        New product views use the index and single-Case endpoints below.  This
        endpoint remains for callers that need the all-Case payload, now served
        from the persisted read model instead of parsing Canonical snapshots.
        """

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            return await run_in_threadpool(
                lambda: service.formal_datasets.content(release_id).model_dump(mode="json")
            )
        except FormalDatasetError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"formal Dataset Release content unavailable: {exc}",
            ) from exc
        except (FileNotFoundError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.get("/api/v1/product/formal-datasets/{release_id}/cases")
    async def formal_dataset_case_index(release_id: str) -> dict[str, Any]:
        """Return the fast published Case directory for one formal Dataset."""

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            return await run_in_threadpool(
                lambda: service.formal_datasets.case_index(release_id)
            )
        except FormalDatasetError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"formal Dataset Release Case index unavailable: {exc}",
            ) from exc
        except (FileNotFoundError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.get("/api/v1/product/formal-datasets/{release_id}/cases/{case_id}")
    async def formal_dataset_case(release_id: str, case_id: str) -> dict[str, Any]:
        """Return one Case detail without loading sibling Cases or Canonical data."""

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            return await run_in_threadpool(
                lambda: service.formal_datasets.case_content(release_id, case_id)
            )
        except FormalDatasetError as exc:
            message = str(exc)
            status_code = 404 if "Case not found" in message else 422
            raise HTTPException(status_code=status_code, detail=message) from exc
        except (FileNotFoundError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.delete("/api/v1/product/formal-datasets/{release_id}")
    async def remove_formal_dataset_from_catalog(release_id: str) -> dict[str, Any]:
        """Remove one frozen version from the current product dataset list.

        Immutable release artifacts remain addressable by existing Native v2
        Run plans; this operation does not mutate a release, Gold, Canonical
        snapshot, or Bundle.
        """

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            release = service.formal_datasets.remove_from_catalog(
                release_id,
                actor="local-product-user",
            )
            return {"release_id": release.release_id, "deleted": True}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/product/formal-datasets/{release_id}/document")
    async def formal_dataset_document(release_id: str) -> dict[str, Any]:
        """Return a compact source-faithful reading view for evidence highlighting."""

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            return await run_in_threadpool(
                lambda: service.formal_datasets.document_view(release_id).model_dump(mode="json")
            )
        except (FileNotFoundError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.get("/api/v1/product/formal-datasets/{release_id}/source")
    async def download_formal_source(release_id: str) -> FileResponse:
        """Download the immutable source snapshot pinned by a formal release."""

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            source = service.formal_datasets.releases.source_snapshot(release_id)
            filename = service.formal_datasets.source_filename(release_id)
            return FileResponse(
                source,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                filename=filename,
            )
        except (FileNotFoundError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.get("/api/v1/product/formal-datasets/{release_id}/document/native", response_class=HTMLResponse)
    async def render_formal_document_native(release_id: str) -> HTMLResponse:
        """Render the immutable release source with its native DOCX structure."""

        if service.formal_datasets is None:
            raise HTTPException(status_code=404, detail="formal Data Layer is disabled")
        try:
            source = service.formal_datasets.releases.source_snapshot(release_id)
            filename = service.formal_datasets.source_filename(release_id)
            content = await run_in_threadpool(lambda: render_docx_html(source, filename))
            return HTMLResponse(content=content)
        except (FileNotFoundError, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=404, detail=f"formal Dataset Release not found: {release_id}") from exc

    @app.get("/api/v1/systems")
    async def systems() -> list[dict[str, Any]]:
        return [
            {
                "system_id": item.system_id,
                "adapter_id": item.adapter_id,
                "adapter_factory": item.adapter_factory,
                "python_executable": item.python_executable,
                "environment_keys": sorted(item.environment),
                "request_timeout_seconds": item.request_timeout_seconds,
                "description": item.description,
            }
            for item in service.systems.list()
        ]

    @app.get("/api/v1/experiments")
    async def experiments() -> list[dict[str, Any]]:
        return [
            item.model_dump(mode="json") for item in service.experiments.list()
        ]

    @app.post("/api/v1/experiments")
    async def create_experiment(experiment: ExperimentSpec) -> dict[str, Any]:
        try:
            service.admit_new_public_experiment(experiment)
            if not service.system_resolver.exists(experiment.system_id):
                raise FileNotFoundError(experiment.system_id)
            service.experiments.create(experiment)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return experiment.model_dump(mode="json")

    @app.post("/api/v1/experiments/{experiment_id}/runs")
    async def queue_run(experiment_id: str) -> dict[str, Any]:
        try:
            experiment = service.experiments.get(experiment_id)
            job = service.queue_new_public_experiment(experiment)
        except NewRunAdmissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        service.supervisor.notify()
        return job.model_dump(mode="json")

    @app.get("/api/v1/jobs")
    async def jobs() -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in service.jobs.list()]

    @app.get("/api/v1/jobs/{job_id}")
    async def job(job_id: str) -> dict[str, Any]:
        try:
            return service.jobs.get(job_id).model_dump(mode="json")
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        try:
            record = service.jobs.request_cancel(job_id)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return record.model_dump(mode="json")

    @app.get("/api/v1/runs")
    async def runs() -> list[RunRecordViewV2]:
        return await run_in_threadpool(service.run_history.list_views)

    @app.get("/api/v1/runs/{run_id}")
    async def run(run_id: str) -> RunRecordViewV2:
        try:
            return await run_in_threadpool(lambda: service.run_history.run_view(run_id))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/v1/runs/{run_id}/presentation")
    async def update_run_presentation(
        run_id: str, payload: RunPresentationRequest
    ) -> dict[str, Any]:
        """Append a UI name revision without changing an immutable Run."""

        if service.run_presentations is None:
            raise HTTPException(status_code=404, detail="run presentation is unavailable in this Platform mode")
        try:
            await run_in_threadpool(lambda: service.run_history.get(run_id))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="run does not exist") from exc
        try:
            record = await run_in_threadpool(
                lambda: service.run_presentations.append(
                    run_id=run_id,
                    display_name=payload.display_name,
                    actor=payload.actor,
                    note=payload.note,
                )
            )
            return {
                "run": await run_in_threadpool(lambda: service.run_history.run_view(run_id)),
                "presentation": record.api_view(),
            }
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/liveness")
    async def run_liveness(run_id: str) -> dict[str, Any]:
        """Expose privacy-safe adapter stage/progress records for active runs."""

        try:
            run_dir = service.paths.runs / safe_id(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            await run_in_threadpool(lambda: service.run_history.get(run_id))
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="run does not exist") from exc
        if not run_dir.is_dir():
            raise HTTPException(status_code=404, detail="run does not exist")
        repetitions: list[dict[str, Any]] = []
        for path in sorted((run_dir / "work").glob("rep-*/ingestion-liveness.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                repetitions.append(
                    {
                        "repetition": path.parent.name,
                        **payload,
                    }
                )
        return {
            "run_id": run_id,
            "status": repetitions[0].get("stage") if repetitions else "pending",
            "repetitions": repetitions,
        }

    @app.get("/api/v1/runs/{run_id}/cases")
    async def run_cases(run_id: str) -> RunArtifactCaseCollectionView:
        try:
            return await run_in_threadpool(
                service.run_history.artifact_cases, run_id
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/cases/index")
    async def run_case_index(run_id: str) -> RunArtifactCaseIndexView:
        try:
            return await run_in_threadpool(
                service.run_history.artifact_case_index, run_id
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/summary")
    async def run_summary(run_id: str) -> RunArtifactOverviewView:
        try:
            return await run_in_threadpool(
                service.run_history.artifact_overview, run_id
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/reviews/summary")
    async def run_reviews_summary(run_id: str) -> dict[str, object]:
        """Project effective review outcomes beside immutable raw metrics."""

        if service.case_reviews is None or service.answer_support_reviews is None:
            raise HTTPException(
                status_code=404,
                detail="case review is unavailable in this Platform mode",
            )
        try:
            await run_in_threadpool(lambda: service.run_history.get(run_id))
            cases = await run_in_threadpool(
                lambda: service.run_history.artifact_case_models(run_id)
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="run does not exist") from exc
        try:
            return await run_in_threadpool(
                lambda: run_review_summary_api_view(
                    run_id=run_id,
                    cases=cases,
                    case_reviews=service.case_reviews,
                    answer_support_reviews=service.answer_support_reviews,
                )
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail="review overlay does not match the immutable Artifact Case",
            ) from exc

    @app.post("/api/v1/runs/{run_id}/semantic-reviews/{axis}", status_code=202)
    async def start_run_semantic_reviews(
        run_id: str,
        axis: Literal["answer-correctness", "answer-support"],
    ) -> dict[str, object]:
        """Explicitly opt in to one local, bounded post-run review batch."""

        coordinator = (
            service.semantic_review_coordinator
            if axis == "answer-correctness"
            else service.semantic_support_review_coordinator
        )
        if coordinator is None:
            raise HTTPException(
                status_code=404, detail="semantic review is unavailable in this Platform mode"
            )
        try:
            await run_in_threadpool(lambda: service.run_history.get(run_id))
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="run does not exist") from exc
        try:
            return (await run_in_threadpool(lambda: coordinator.schedule(run_id))).api_view()
        except SemanticReviewError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/runs/{run_id}/semantic-reviews/{axis}/cancel")
    async def cancel_run_semantic_reviews(
        run_id: str,
        axis: Literal["answer-correctness", "answer-support"],
    ) -> dict[str, object]:
        """Request cooperative cancellation of one bounded review batch."""

        coordinator = (
            service.semantic_review_coordinator
            if axis == "answer-correctness"
            else service.semantic_support_review_coordinator
        )
        if coordinator is None:
            raise HTTPException(
                status_code=404, detail="semantic review is unavailable in this Platform mode"
            )
        try:
            await run_in_threadpool(lambda: service.run_history.get(run_id))
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="run does not exist") from exc
        try:
            return (await run_in_threadpool(lambda: coordinator.cancel(run_id))).api_view()
        except SemanticReviewError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/artifacts/verify")
    async def verify_run_artifacts(run_id: str) -> dict[str, Any]:
        try:
            presentation = await run_in_threadpool(
                service.run_history.artifact_presentation, run_id
            )
            verification = await run_in_threadpool(
                lambda: presentation.overview().verification
            )
            return verification.model_dump(mode="json")
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/runs/{run_id}/cases/{case_id}/review")
    async def review_run_case(
        run_id: str,
        case_id: str,
        payload: CaseReviewRequest,
        repetition: int = 1,
    ) -> dict[str, Any]:
        """Append a human decision without touching immutable Case artifacts."""

        if service.case_reviews is None:
            raise HTTPException(status_code=404, detail="case review is unavailable in this Platform mode")
        try:
            artifact_case = await run_in_threadpool(
                lambda: service.run_history.artifact_case_model(
                    run_id, case_id, repetition=repetition
                )
            )
            record = await run_in_threadpool(
                lambda: service.case_reviews.append(
                    run_id=run_id,
                    case_id=case_id,
                    repetition=repetition,
                    artifact_case_digest=artifact_case.case_digest,
                    verdict=payload.verdict,
                    source=CaseReviewSource.HUMAN,
                    reviewer=payload.reviewer,
                    note=payload.note,
                )
            )
            return record.api_view()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc

    @app.post("/api/v1/runs/{run_id}/cases/{case_id}/semantic-review")
    async def semantic_review_run_case(
        run_id: str,
        case_id: str,
        payload: SemanticCaseReviewRequest,
        repetition: int = 1,
    ) -> dict[str, Any]:
        """Run the configured second-pass LLM and append its auditable proposal."""

        if service.semantic_reviewer is None:
            raise HTTPException(status_code=404, detail="semantic review is unavailable in this Platform mode")
        try:
            case = await run_in_threadpool(
                lambda: service.run_history.artifact_case_model(
                    run_id, case_id, repetition=repetition
                )
            )
            record = await run_in_threadpool(
                lambda: service.semantic_reviewer.review(
                    run_id,
                    case,
                    remote_consent=payload.remote_consent,
                )
            )
            return record.api_view()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc
        except SemanticReviewError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/runs/{run_id}/cases/{case_id}/answer-support-review")
    async def review_run_case_answer_support(
        run_id: str,
        case_id: str,
        payload: AnswerSupportReviewRequest,
        repetition: int = 1,
    ) -> dict[str, Any]:
        """Append a human grounding/hallucination decision separately."""

        if service.answer_support_reviews is None:
            raise HTTPException(
                status_code=404,
                detail="answer support review is unavailable in this Platform mode",
            )
        try:
            artifact_case = await run_in_threadpool(
                lambda: service.run_history.artifact_case_model(
                    run_id, case_id, repetition=repetition
                )
            )
            record = await run_in_threadpool(
                lambda: service.answer_support_reviews.append(
                    run_id=run_id,
                    case_id=case_id,
                    repetition=repetition,
                    artifact_case_digest=artifact_case.case_digest,
                    verdict=payload.verdict,
                    source=CaseReviewSource.HUMAN,
                    reviewer=payload.reviewer,
                    note=payload.note,
                )
            )
            return record.api_view()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc

    @app.post("/api/v1/runs/{run_id}/cases/{case_id}/semantic-answer-support-review")
    async def semantic_review_run_case_answer_support(
        run_id: str,
        case_id: str,
        payload: SemanticCaseReviewRequest,
        repetition: int = 1,
    ) -> dict[str, Any]:
        """Run a no-Gold support proposal against final retrieved context."""

        if service.semantic_support_reviewer is None:
            raise HTTPException(
                status_code=404,
                detail="answer support review is unavailable in this Platform mode",
            )
        try:
            case = await run_in_threadpool(
                lambda: service.run_history.artifact_case_model(
                    run_id, case_id, repetition=repetition
                )
            )
            record = await run_in_threadpool(
                lambda: service.semantic_support_reviewer.review(
                    run_id,
                    case,
                    remote_consent=payload.remote_consent,
                )
            )
            return record.api_view()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc
        except SemanticReviewError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}/cases/{case_id}")
    async def run_case(
        run_id: str, case_id: str, repetition: int = 1
    ) -> RunArtifactCaseView:
        try:
            return await run_in_threadpool(
                lambda: service.run_history.artifact_case(
                    run_id, case_id, repetition=repetition
                )
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc

    @app.get("/api/v1/runs/{run_id}/cases/{case_id}/presentation")
    async def run_case_presentation(
        run_id: str, case_id: str, repetition: int = 1
    ) -> dict[str, Any]:
        try:
            return await run_in_threadpool(
                lambda: service.run_history.artifact_case_presentation(
                    run_id, case_id, repetition=repetition
                )
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc

    @app.get("/api/v1/runs/{run_id}/cases/{case_id}/reviews")
    async def run_case_reviews(
        run_id: str, case_id: str, repetition: int = 1
    ) -> dict[str, Any]:
        """Read digest-bound review overlays without changing the Artifact."""

        if service.case_reviews is None or service.answer_support_reviews is None:
            raise HTTPException(
                status_code=404,
                detail="case review is unavailable in this Platform mode",
            )
        try:
            artifact_case = await run_in_threadpool(
                lambda: service.run_history.artifact_case_model(
                    run_id, case_id, repetition=repetition
                )
            )
            return await run_in_threadpool(
                lambda: case_review_overlay_api_view(
                    run_id=run_id,
                    case=artifact_case,
                    case_reviews=service.case_reviews,
                    answer_support_reviews=service.answer_support_reviews,
                )
            )
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="case not found") from exc

    @app.get("/api/v1/runs/{run_id}/report", response_class=PlainTextResponse)
    async def report(run_id: str) -> str:
        try:
            return service.run_history.report(run_id)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/comparisons/validate")
    async def compare(request: ComparisonRequest) -> dict[str, Any]:
        try:
            runs = [
                ArtifactComparisonRunV2(
                    record=service.run_history.get(run_id),
                    plan=service.run_history.plan(run_id),
                )
                for run_id in request.run_ids
            ]
            summaries = {
                run.run_id: service.run_history.artifact_comparison_summary(
                    run.run_id
                )
                for run in runs
            }
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        decision = validate_artifact_comparison_v2(
            runs,
            request.tier,
            summaries=summaries,
            spec=request.comparison_spec,
        )
        return {
            "tier": decision.tier,
            "compatible": decision.compatible,
            "reasons": decision.reasons,
            "may_declare_winner": decision.may_declare_winner,
            "metric_decisions": [
                {
                    "metric_id": item.metric_id,
                    "comparable": item.comparable,
                    "reasons": item.reasons,
                    "coverage_by_run": item.coverage_by_run,
                    "winner_eligible": item.winner_eligible,
                }
                for item in decision.metric_decisions
            ],
            "runs": [
                {
                    # Presentation metadata is an append-only product overlay;
                    # comparison itself consumes only the frozen plan and
                    # Artifact summary, while the UI receives a readable label.
                    "run": service.run_history.run_view(run.run_id),
                    "summary": service.run_history.artifact_overview(
                        run.run_id
                    ).model_dump(mode="json"),
                }
                for run in runs
            ],
        }

    def require_product() -> None:
        if not service.product_enabled or service.products is None:
            raise HTTPException(status_code=404, detail="product layer is disabled")

    def require_llm():
        require_product()
        if service.llm is None or service.secrets is None:
            raise HTTPException(status_code=404, detail="LLM configuration is disabled")
        return service.llm

    @app.get("/api/v1/product/status")
    async def product_status() -> dict[str, Any]:
        return {"enabled": service.product_enabled}

    @app.get("/api/v1/product/llm/config")
    async def llm_configuration() -> dict[str, Any]:
        """Return the current sanitized provider/stage configuration."""

        configuration = require_llm().current()
        return revision_api_view(configuration)

    @app.get("/api/v1/product/llm/config/revisions")
    async def llm_configuration_revisions() -> list[dict[str, Any]]:
        """Return immutable configuration revision metadata for audit views."""

        configuration = require_llm()
        return [revision_api_view(item) for item in configuration.revisions()]

    @app.put("/api/v1/product/llm/config")
    async def save_llm_configuration(request: LLMConfigurationRequest) -> dict[str, Any]:
        configuration = require_llm()
        assert service.secrets is not None
        try:
            with service.configuration_mutation_lock:

                def update(existing):
                    existing_by_id = {
                        item.provider_id: item for item in existing.providers
                    }
                    provider_ids = {
                        item.provider_id for item in request.providers
                    }
                    unknown_secrets = sorted(
                        set(request.secrets).difference(provider_ids)
                    )
                    if unknown_secrets:
                        raise ValueError(
                            "secret supplied for unknown provider(s): "
                            + ", ".join(unknown_secrets)
                        )
                    providers: list[LLMProviderConfig] = []
                    for item in request.providers:
                        previous = existing_by_id.get(item.provider_id)
                        providers.append(
                            LLMProviderConfig(
                                provider_id=item.provider_id,
                                display_name=item.display_name,
                                kind=item.kind,
                                endpoint=item.endpoint,
                                model=item.model,
                                embedding_model=item.embedding_model,
                                enabled=item.enabled,
                                api_key_ref=(
                                    previous.api_key_ref
                                    if previous is not None
                                    else None
                                ),
                            )
                        )
                    bindings = [
                        LLMStageBinding(**item.model_dump())
                        for item in request.bindings
                    ]
                    candidate_by_id = {
                        item.provider_id: item for item in providers
                    }
                    active_bindings = [
                        (job, binding)
                        for job in service.jobs.list()
                        if job.status not in TERMINAL_JOB_STATUSES
                        and job.experiment.runtime_model_selection is not None
                        for binding in (
                            job.experiment.runtime_model_selection.generation,
                            job.experiment.runtime_model_selection.embedding,
                        )
                    ]
                    conflicts: list[str] = []
                    for job, binding in active_bindings:
                        candidate = candidate_by_id.get(binding.provider_id)
                        if candidate is None:
                            conflicts.append(
                                f"{job.job_id}: provider {binding.provider_id!r} removed"
                            )
                            continue
                        if binding.provider_id in request.secrets:
                            conflicts.append(
                                f"{job.job_id}: provider {binding.provider_id!r} credential rotated"
                            )
                        if (
                            runtime_provider_config_digest(candidate)
                            != binding.provider_config_digest
                        ):
                            conflicts.append(
                                f"{job.job_id}: provider {binding.provider_id!r} route changed"
                            )
                    if conflicts:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                "LLM provider configuration is frozen while referenced "
                                "evaluation jobs are active: " + "; ".join(conflicts)
                            ),
                        )

                    # Validate the complete non-secret graph before allocating
                    # any replacement credential reference.  Active-reference
                    # deletion is classified above as a conflict rather than
                    # being hidden behind an ordinary graph-validation error.
                    configuration.prepare_candidate(providers, bindings)

                    existing_secret_bindings = {
                        provider_id: provider.api_key_ref
                        for provider_id, provider in existing_by_id.items()
                        if provider.api_key_ref is not None
                    }

                    def persist_provider_configuration(
                        secret_bindings: dict[str, str],
                    ):
                        configured: list[LLMProviderConfig] = []
                        for provider in providers:
                            api_key_ref = secret_bindings.get(
                                provider.provider_id
                            )
                            if (
                                provider.kind
                                == LLMProviderKind.OPENAI_COMPATIBLE
                                and not api_key_ref
                            ):
                                raise ValueError(
                                    f"external provider {provider.display_name!r} requires an API key"
                                )
                            configured.append(
                                provider.model_copy(
                                    update={"api_key_ref": api_key_ref}
                                )
                            )
                        return configuration.save(
                            configured,
                            bindings,
                            actor=request.actor,
                            reason=request.reason,
                        )

                    saved = persist_with_secret_rotation(
                        service.secrets,
                        existing_secret_bindings,
                        request.secrets,
                        persist_provider_configuration,
                    )
                    for provider_id, previous in existing_by_id.items():
                        if provider_id not in provider_ids and previous.api_key_ref:
                            # The new configuration is already durable. Failure
                            # to remove an unreferenced old credential must not
                            # be reported as if the save itself failed.
                            try:
                                service.secrets.delete(previous.api_key_ref)
                            except Exception:
                                pass
                    return saved

                saved = configuration.compare_and_update(
                    request.base_revision_id,
                    update,
                )
            return revision_api_view(saved)
        except LLMConfigurationConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/product/llm/providers/{provider_id}/health")
    async def check_llm_provider(provider_id: str) -> dict[str, Any]:
        configuration = require_llm()
        assert service.secrets is not None
        try:
            provider = await run_in_threadpool(
                lambda: configuration.check_provider(provider_id, secret_store=service.secrets)
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"unknown LLM provider {provider_id!r}") from exc
        return provider_api_view(provider)

    @app.post("/api/v1/product/llm/providers/{provider_id}/speed")
    async def measure_llm_provider_latency(provider_id: str) -> dict[str, Any]:
        """Measure provider response latency without refreshing its model list."""

        configuration = require_llm()
        assert service.secrets is not None
        try:
            provider = await run_in_threadpool(
                lambda: configuration.check_latency(provider_id, secret_store=service.secrets)
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"unknown LLM provider {provider_id!r}") from exc
        return provider_api_view(provider)

    @app.get("/api/v1/product/profiles")
    async def product_profiles() -> list[dict[str, Any]]:
        require_product()
        assert service.products is not None
        # The Basic surface intentionally has no factory/runtime/default payload.
        # Canonicalization happens server-side and expands the immutable profile.
        return [
            {
                "profile_id": item.profile_id,
                "profile_version": item.profile_version,
                "display_name": item.display_name,
                "system_id": item.system_id,
                "adapter_id": item.adapter_id,
                "default_logical_endpoint": item.default_logical_endpoint,
                "docker_available": item.docker_image is not None,
                "query_modes": item.query_modes,
                "query_timeout_min_seconds": item.query_timeout_min_seconds,
                "direct_service_supported": item.adapter_id == "lightrag",
                "direct_service_credential_key": (
                    "LIGHTRAG_API_KEY" if item.adapter_id == "lightrag" else None
                ),
                "is_latest": service.products.profiles.is_latest(
                    item.profile_id, item.profile_version
                ),
            }
            for item in service.products.profiles.list()
        ]

    @app.get("/api/v1/product/systems")
    async def product_systems() -> list[dict[str, Any]]:
        require_product()
        assert service.products is not None
        values = []
        for item in service.products.connections.list():
            connection = item
            assert isinstance(connection, SystemConnection)
            values.append(
                _product_system_api_view(
                    connection,
                    profile_available=_product_system_profile_available(
                        service, connection
                    ),
                )
            )
        return values

    @app.post("/api/v1/product/systems")
    async def save_product_system(request: SystemConnectionRequest) -> dict[str, Any]:
        require_product()
        assert service.products is not None and service.secrets is not None
        try:
            with service.configuration_mutation_lock:
                connection = request.connection
                # Basic submissions deliberately omit secret references.
                # Preserve existing references, then rotate only keys that
                # carry a new value.
                try:
                    existing = service.products.get_connection(
                        connection.system_id
                    )
                except FileNotFoundError:
                    existing = None
                existing_bindings = (
                    dict(existing.secret_bindings)
                    if existing is not None
                    else {}
                )
                # Secret references and readiness observations are
                # server-owned. A browser may rotate plaintext values, but
                # cannot inject references or claim a successful test.
                replacements = _validated_product_system_secrets(
                    request.secrets
                )
                candidate = _managed_product_connection_candidate(
                    service,
                    connection,
                    existing_secret_bindings=existing_bindings,
                )
                service.products.validate_connection_candidate(candidate)
                active_jobs = [
                    job
                    for job in service.jobs.list()
                    if job.experiment.system_id == connection.system_id
                    and job.status not in TERMINAL_JOB_STATUSES
                ]
                changes_runtime = (
                    existing is None
                    or candidate.configuration_digest()
                    != existing.configuration_digest()
                    or bool(replacements)
                )
                if active_jobs and changes_runtime:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"system {connection.system_id!r} configuration is "
                            "frozen while used by active job(s): "
                            + ", ".join(job.job_id for job in active_jobs)
                        ),
                    )
                if existing is None:
                    if request.expected_updated_at is not None:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"system {connection.system_id!r} no longer exists; "
                                "refresh before saving"
                            ),
                        )
                elif (
                    request.expected_updated_at is None
                    or request.expected_updated_at != existing.updated_at
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"system {connection.system_id!r} changed since it was loaded; "
                            "refresh before saving"
                        ),
                    )
                saved = persist_with_secret_rotation(
                    service.secrets,
                    existing_bindings,
                    replacements,
                    lambda bindings: service.products.save_connection(
                        candidate.model_copy(
                            update={"secret_bindings": bindings}
                        )
                    ),
                )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _product_system_api_view(saved, profile_available=True)

    @app.delete("/api/v1/product/systems/{system_id}/secrets/{environment_key}")
    async def remove_product_system_secret(
        system_id: str,
        environment_key: str,
        expected_updated_at: datetime,
    ) -> dict[str, Any]:
        require_product()
        assert service.products is not None and service.secrets is not None
        with service.configuration_mutation_lock:
            active_jobs = [
                job
                for job in service.jobs.list()
                if job.experiment.system_id == system_id
                and job.status not in TERMINAL_JOB_STATUSES
            ]
            if active_jobs:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"system {system_id!r} credentials are frozen while used "
                        "by active job(s): "
                        + ", ".join(job.job_id for job in active_jobs)
                    ),
                )
            try:
                connection = service.products.get_connection(system_id)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=f"unknown product system {system_id!r}") from exc
            if connection.updated_at != expected_updated_at:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"system {system_id!r} changed since it was loaded; "
                        "refresh before revoking credentials"
                    ),
                )
            bindings = dict(connection.secret_bindings)
            try:
                reference = bindings.pop(environment_key)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"secret {environment_key!r} is not configured") from exc
            saved = service.products.save_connection(connection.model_copy(update={"secret_bindings": bindings}))
            try:
                service.secrets.delete(reference)
            except Exception:
                pass
        return _product_system_api_view(
            saved,
            profile_available=_product_system_profile_available(service, saved),
        )

    @app.delete("/api/v1/product/systems/{system_id}")
    async def delete_product_system(
        system_id: str,
        expected_updated_at: datetime,
    ) -> dict[str, Any]:
        """Delete one editable product system configuration.

        Local and Docker are execution providers for the same product system
        identity; they are never separate records.  Deleting the connection
        therefore removes the one active provider selection, while immutable
        run artifacts and immutable Benchmark Releases remain untouched.  Refuse the
        operation while a queued/running job still depends on this system so
        a live evaluation cannot lose its resolver input.
        """

        require_product()
        assert service.products is not None and service.secrets is not None
        with service.configuration_mutation_lock:
            active_jobs = [
                job
                for job in service.jobs.list()
                if job.experiment.system_id == system_id
                and job.status not in TERMINAL_JOB_STATUSES
            ]
            if active_jobs:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"system {system_id!r} is used by active job(s): "
                        + ", ".join(job.job_id for job in active_jobs)
                    ),
                )
            try:
                connection = service.products.get_connection(system_id)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=f"unknown product system {system_id!r}") from exc
            if connection.updated_at != expected_updated_at:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"system {system_id!r} changed since it was loaded; "
                        "refresh before deleting"
                    ),
                )
            removed = service.products.delete_connection(system_id)
            # Remove only the exact, label-verified legacy connection-test
            # worker. A run-scoped worker is independently named.
            if removed.execution_provider == "docker":
                cleanup_managed_run(f"connection-test-{system_id}")
            for reference in sorted(set(removed.secret_bindings.values())):
                try:
                    service.secrets.delete(reference)
                except Exception:
                    pass
        return {
            "system_id": removed.system_id,
            "deleted": True,
            "previous_execution_provider": removed.execution_provider,
            "secret_keys": sorted(removed.secret_bindings),
        }

    @app.post("/api/v1/product/systems/test-draft")
    async def test_product_system_draft(
        request: SystemConnectionRequest,
    ) -> dict[str, Any]:
        """Test unsaved fields and credentials without changing stored state."""

        require_product()
        assert service.products is not None
        connection = request.connection
        try:
            existing = service.products.get_connection(connection.system_id)
        except FileNotFoundError:
            existing = None
        # The client never receives or supplies secret references.  Reuse the
        # server-owned bindings for an edited connection, then overlay only
        # this request's unsaved plaintext values in the ephemeral Worker env.
        try:
            transient_secrets = _validated_product_system_secrets(request.secrets)
            connection = _managed_product_connection_candidate(
                service,
                connection,
                existing_secret_bindings=(
                    dict(existing.secret_bindings) if existing is not None else {}
                ),
            )
            readiness, adapter_id, execution_provider = await run_in_threadpool(
                lambda: _run_product_system_readiness(
                    service,
                    connection,
                    transient_secrets=transient_secrets,
                )
            )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _system_readiness_response(
            readiness,
            system_id=connection.system_id,
            adapter_id=adapter_id,
            execution_provider=execution_provider,
        )

    @app.post("/api/v1/product/systems/{system_id}/test")
    async def test_product_system(system_id: str) -> dict[str, Any]:
        require_product()
        assert service.products is not None
        test_lock = product_system_test_locks.setdefault(system_id, AsyncLock())
        if test_lock.locked():
            raise HTTPException(
                status_code=409,
                detail=f"system {system_id!r} connection test is already running",
            )
        async with test_lock:
            try:
                connection = service.products.get_connection(system_id)
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=404, detail=f"unknown product system {system_id!r}"
                ) from exc
            try:
                readiness, adapter_id, execution_provider = await run_in_threadpool(
                    lambda: _run_product_system_readiness(service, connection)
                )
                service.products.record_connection_readiness(connection, readiness)
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _system_readiness_response(
            readiness,
            system_id=connection.system_id,
            adapter_id=adapter_id,
            execution_provider=execution_provider,
        )

    @app.get("/api/v1/product/evaluation-drafts")
    async def evaluation_drafts() -> list[dict[str, Any]]:
        require_product()
        assert service.products is not None
        return [item.model_dump(mode="json") for item in service.products.drafts.list()]

    @app.post("/api/v1/product/evaluation-drafts")
    async def save_evaluation_draft(
        draft: NativeEvaluationDraftRequest,
    ) -> dict[str, Any]:
        require_product()
        assert service.products is not None
        try:
            draft_connection = service.products.get_connection(draft.system_id)
        except FileNotFoundError:
            draft_connection = None
        if draft_connection is not None and draft_connection.connection_mode == "direct_service":
            if draft.generation_provider_id is not None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "direct LightRAG service mode owns its model configuration; "
                        "Platform runtime model selections must be omitted"
                    ),
                )
        runtime_model_selection: RuntimeModelSelection | None = None
        if draft.generation_provider_id is not None:
            if service.llm is None:
                raise HTTPException(
                    status_code=400,
                    detail="runtime LLM configuration is unavailable",
                )
            try:
                runtime_model_selection = service.llm.runtime_model_selection(
                    generation_provider_id=draft.generation_provider_id,
                    generation_model=draft.generation_model or "",
                    embedding_provider_id=draft.embedding_provider_id or "",
                    embedding_model=draft.embedding_model or "",
                )
            except (OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return service.products.save_draft(
                draft.to_stored_draft(
                    runtime_model_selection=runtime_model_selection,
                )
            ).model_dump(mode="json")
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/product/evaluation-drafts/{draft_id}/preview")
    async def preview_evaluation_draft(draft_id: str) -> dict[str, Any]:
        require_product()
        try:
            return _canonical_draft(service, draft_id).model_dump(mode="json")
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/product/evaluation-drafts/{draft_id}/finalize")
    async def finalize_evaluation_draft(
        draft_id: str,
        request: EvaluationFinalizeRequest = EvaluationFinalizeRequest(),
    ) -> dict[str, Any]:
        require_product()
        assert service.products is not None
        try:
            # Keep editable runtime configuration stable from canonicalization
            # through Job admission, and serialize concurrent retries of the
            # same draft.  Both locks are re-entrant for the service calls
            # below.
            with service.configuration_mutation_lock:
                with service.products.submission_transaction():
                    try:
                        submission = service.products.get_submission(draft_id)
                    except FileNotFoundError:
                        draft = service.products.get_draft(draft_id)
                        spec = _canonical_draft(service, draft_id)
                        submission = EvaluationSubmission(
                            submission_id=draft.draft_id,
                            draft_id=draft.draft_id,
                            draft_digest=artifact_digest(draft),
                            experiment=spec,
                            queue_requested=request.queue,
                            job_id=(
                                service.jobs.idempotent_job_id(draft.draft_id)
                                if request.queue
                                else None
                            ),
                        )
                        submission = service.products.create_submission(
                            submission
                        )
                    spec = submission.experiment
                    service.admit_new_public_experiment(spec)
                    service.experiments.create(spec)
                    response: dict[str, Any] = {
                        "submission": submission.model_dump(mode="json"),
                        "experiment": spec.model_dump(mode="json"),
                    }
                    if submission.queue_requested:
                        job = service.queue_new_public_experiment(
                            spec,
                            submission_id=submission.submission_id,
                        )
                        if job.job_id != submission.job_id:
                            raise ValueError(
                                "evaluation submission resolved to an unexpected Job"
                            )
                        response["job"] = job.model_dump(mode="json")
            if submission.queue_requested:
                service.supervisor.notify()
            return response
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


def _canonical_draft(service: PlatformService, draft_id: str) -> ExperimentSpec:
    if service.products is None:
        raise ValueError("product layer is disabled")
    draft = service.products.get_draft(draft_id)
    if (
        not draft.dataset_release_id
        or not draft.system_id
        or not draft.profile_id
        or not draft.profile_version
    ):
        raise ValueError(
            "Benchmark Release, System, and profile version are required "
            "before creating an evaluation"
        )
    if service.formal_datasets is None:
        raise ValueError(
            "formal Dataset Releases are unavailable in this Platform mode"
        )
    benchmark = service.formal_datasets.resolve_native_benchmark(
        draft.dataset_release_id,
        case_ids=None if draft.case_ids is None else tuple(draft.case_ids),
        seed=draft.seed,
    )
    connection = service.products.get_connection(draft.system_id)
    if not connection.readiness_is_current:
        raise ValueError(
            "selected System must pass a current Worker, generation-model, "
            "and embedding-model connection test before evaluation"
        )
    profile = service.products.profiles.get(draft.profile_id, draft.profile_version)
    if draft.runtime_model_selection is not None:
        if service.llm is None:
            raise ValueError("runtime LLM configuration is unavailable")
        frozen = draft.runtime_model_selection
        current = service.llm.runtime_model_selection(
            generation_provider_id=frozen.generation.provider_id,
            generation_model=frozen.generation.model,
            embedding_provider_id=frozen.embedding.provider_id,
            embedding_model=frozen.embedding.model,
            require_checked_catalogue=True,
        )
        if current != frozen:
            raise ValueError(
                "selected generation/embedding provider route changed after the "
                "draft was saved; create or resave a draft from the current catalogue"
            )
    system_identity = service.system_resolver.plan_identity(
        draft.system_id,
        expected_adapter_id=profile.adapter_id,
        provider=connection.execution_provider,
        runtime_model_selection=draft.runtime_model_selection,
    )
    experiment = canonical_experiment(
        draft,
        connection,
        profile,
        case_ids=list(benchmark.case_ids),
        system_config_digest=system_identity.system_config_digest,
    )
    service.resolve_new_public_experiment(experiment)
    return experiment


def uuid4_hex() -> str:
    from uuid import uuid4
    return uuid4().hex
