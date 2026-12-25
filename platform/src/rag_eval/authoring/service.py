"""Application service for private DOCX ingest and deterministic analysis."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, RLock

from rag_eval.authoring.canonical import CANONICALIZER_VERSION, DocxCanonicalizer
from rag_eval.authoring.models import (
    AnalysisJobPhase,
    AnalysisJobStatus,
    AuthoringAnalysisJob,
    AuthoringDataset,
    AuthoringState,
    CanonicalView,
    DiscoveryJobStatus,
    GenerationJobStatus,
)
from rag_eval.authoring.storage import AuthoringWorkspaceStore, authoring_configuration_digest
from rag_eval.authoring.workflow import AuthoringWorkflow
from rag_eval.datasets.formal import (
    FormalDatasetValidator,
    FormalDocumentView,
    build_source_faithful_document_view,
)
from rag_eval.llm import LLMConfigurationService


class AnalysisCancelled(RuntimeError):
    """Internal cooperative-cancellation signal for deterministic analysis."""


class AnalysisInterrupted(RuntimeError):
    """Internal signal used to hand an active job back to restart recovery."""


class AuthoringService:
    """Owns mutable authoring state and does not depend on Evaluation Core."""

    def __init__(
        self,
        root: Path,
        *,
        llm_configuration: LLMConfigurationService | None = None,
        secret_store: object | None = None,
    ) -> None:
        self.store = AuthoringWorkspaceStore(root)
        self.canonicalizer = DocxCanonicalizer()
        self.workflow = AuthoringWorkflow(
            self.store,
            llm_configuration=llm_configuration,
            secret_store=secret_store,
        )
        # A reading projection is derived solely from the current Canonical
        # revision and source DOCX. Keep it in memory for the active Platform
        # process so repeatedly opening evidence never reparses the document.
        self._document_views: dict[tuple[str, str], FormalDocumentView] = {}
        self._analysis_job_locks_guard = Lock()
        self._analysis_job_locks: dict[str, RLock] = {}

    def _analysis_job_lock(self, job_id: str) -> RLock:
        """Serialize at-least-once dispatches of the same durable job."""

        with self._analysis_job_locks_guard:
            return self._analysis_job_locks.setdefault(job_id, RLock())

    def upload_docx(self, *, filename: str, payload: bytes) -> AuthoringDataset:
        return self.store.create(filename=filename, payload=payload)

    def get(self, authoring_dataset_id: str) -> AuthoringDataset:
        return self.store.get(authoring_dataset_id)

    def list(self) -> list[AuthoringDataset]:
        return self.store.list()

    def analyze(
        self,
        authoring_dataset_id: str,
        *,
        on_progress: Callable[[AnalysisJobPhase, str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> AuthoringDataset:
        """Canonicalize one DOCX without invoking any proposal/model provider.

        The optional callbacks are used only by the durable analysis worker.
        Direct library callers retain the original synchronous behavior.
        """

        dataset = self.store.get(authoring_dataset_id)
        if dataset.state not in {
            AuthoringState.UPLOADED,
            AuthoringState.ANALYZED,
            AuthoringState.INTERRUPTED,
            AuthoringState.FAILED,
        }:
            raise ValueError(f"dataset in state {dataset.state!r} cannot be analyzed")
        # A re-analysis is a new Canonical interpretation.  Keep its parser,
        # canonicalizer, and configuration provenance aligned so a later
        # DocumentRevision can be validated against the emitted manifest.
        source = dataset.source.model_copy(
            update={
                "canonicalizer_identity": CANONICALIZER_VERSION,
                "configuration_digest": authoring_configuration_digest(),
            }
        )
        self._document_views = {
            key: view
            for key, view in self._document_views.items()
            if key[0] != authoring_dataset_id
        }

        def checkpoint() -> None:
            # Explicit user cancellation wins a race with process shutdown;
            # only shutdown by itself is converted back to a resumable job.
            self._raise_if_analysis_cancelled(should_cancel)
            if should_interrupt is not None and should_interrupt():
                raise AnalysisInterrupted("document analysis was interrupted")

        def commit(outcome: AuthoringDataset) -> AuthoringDataset:
            # Parsing and model-free analysis happen outside the writer. A
            # delayed success or failure must never undo a concurrent archive.
            with self.store.decision(authoring_dataset_id):
                current = self.store.get(authoring_dataset_id)
                if current != dataset:
                    if outcome.state == AuthoringState.ANALYZED:
                        raise ValueError("workspace changed during analysis")
                    return current
                saved = self.store.save(outcome)
                if saved.state == AuthoringState.ANALYZED:
                    self.workflow.ledger.ensure_dataset(saved)
                return saved

        try:
            checkpoint()
            if on_progress is not None:
                on_progress(
                    AnalysisJobPhase.CANONICALIZING,
                    "正在解析 DOCX 并生成规范化文档对象。",
                )
            workspace = self.store.workspace(authoring_dataset_id)
            result = self.canonicalizer.canonicalize(
                source_path=self.store.source_path(authoring_dataset_id),
                output_root=workspace,
                source_sha256=source.sha256,
                configuration_digest=source.configuration_digest,
                parser_identity=source.parser_identity,
                checkpoint=checkpoint,
            )
            checkpoint()
            if on_progress is not None:
                on_progress(
                    AnalysisJobPhase.VALIDATING,
                    "正在校验规范化文档及来源映射。",
                )
            checkpoint()
            view = result.view(root=workspace, source_sha256=dataset.source.sha256)
            if on_progress is not None:
                on_progress(
                    AnalysisJobPhase.SAVING,
                    "正在保存解析结果和诊断信息。",
                )
            checkpoint()
            return commit(
                dataset.model_copy(
                    update={
                        "source": source,
                        "state": AuthoringState.ANALYZED,
                        "document_id": result.document_id,
                        "canonical_digest": result.canonical_digest,
                        "canonical_contract_digest": result.canonical_contract_digest,
                        "analysis": {
                            "canonical_view": view.model_dump(mode="json"),
                            "record_count": result.diagnostics["record_count"],
                            "records_by_status": result.diagnostics[
                                "records_by_status"
                            ],
                            "records_by_object_type": result.diagnostics[
                                "records_by_object_type"
                            ],
                            "canonical_contract": result.diagnostics[
                                "canonical_contract"
                            ],
                            "canonical_conformance": result.diagnostics[
                                "canonical_conformance"
                            ],
                            "rich_content": result.diagnostics.get(
                                "rich_content", {}
                            ),
                            "package_rich_content": result.diagnostics.get(
                                "package", {}
                            ),
                        },
                        "failure": None,
                    }
                )
            )
        except (AnalysisCancelled, AnalysisInterrupted):
            commit(
                dataset.model_copy(
                    update={
                        "source": source,
                        "state": AuthoringState.INTERRUPTED,
                        "failure": None,
                    }
                )
            )
            raise
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            commit(
                dataset.model_copy(
                    update={
                        "source": source,
                        "state": AuthoringState.FAILED,
                        "failure": detail,
                    }
                )
            )
            raise

    @staticmethod
    def _raise_if_analysis_cancelled(
        should_cancel: Callable[[], bool] | None,
    ) -> None:
        if should_cancel is not None and should_cancel():
            raise AnalysisCancelled("document analysis was cancelled")

    def create_analysis_job(self, authoring_dataset_id: str) -> AuthoringAnalysisJob:
        with self.store.mutation(authoring_dataset_id):
            return self._create_analysis_job_locked(authoring_dataset_id)

    def _create_analysis_job_locked(
        self, authoring_dataset_id: str
    ) -> AuthoringAnalysisJob:
        dataset = self.store.get(authoring_dataset_id)
        if dataset.state not in {
            AuthoringState.UPLOADED,
            AuthoringState.ANALYZED,
            AuthoringState.INTERRUPTED,
            AuthoringState.FAILED,
        }:
            raise ValueError(f"dataset in state {dataset.state!r} cannot be analyzed")
        active = [
            item
            for item in self.list_analysis_jobs(authoring_dataset_id)
            if item.state in {AnalysisJobStatus.QUEUED, AnalysisJobStatus.RUNNING}
        ]
        if active:
            raise ValueError(
                f"analysis job {active[0].job_id} is already running; reopen it to view progress"
            )
        now = datetime.now(UTC)
        return self._save_analysis_job(
            AuthoringAnalysisJob(
                job_id=f"analysis-{uuid.uuid4().hex}",
                authoring_dataset_id=authoring_dataset_id,
                requested_at=now,
                phase_updated_at=now,
            )
        )

    def get_analysis_job(
        self, authoring_dataset_id: str, job_id: str
    ) -> AuthoringAnalysisJob:
        # Resolve the dataset first so a missing workspace retains the normal
        # dataset-not-found API semantics.
        self.store.get(authoring_dataset_id)
        job = self.store.load_model(
            self.store.analysis_job_path(authoring_dataset_id, job_id),
            AuthoringAnalysisJob,
        )
        if job.authoring_dataset_id != authoring_dataset_id:
            raise ValueError("analysis job belongs to another dataset")
        return job

    def list_analysis_jobs(
        self, authoring_dataset_id: str
    ) -> list[AuthoringAnalysisJob]:
        self.store.get(authoring_dataset_id)
        values = [
            self.store.load_model(path, AuthoringAnalysisJob)
            for path in sorted(
                self.store.analysis_jobs_root(authoring_dataset_id).glob("analysis-*.json")
            )
        ]
        return sorted(values, key=lambda item: item.requested_at, reverse=True)

    def cancel_analysis_job(
        self, authoring_dataset_id: str, *, job_id: str
    ) -> AuthoringAnalysisJob:
        with self.store.mutation(authoring_dataset_id):
            return self._cancel_analysis_job_locked(
                authoring_dataset_id, job_id=job_id
            )

    def _cancel_analysis_job_locked(
        self, authoring_dataset_id: str, *, job_id: str
    ) -> AuthoringAnalysisJob:
        job = self.get_analysis_job(authoring_dataset_id, job_id)
        if job.state in {
            AnalysisJobStatus.COMPLETED,
            AnalysisJobStatus.FAILED,
            AnalysisJobStatus.CANCELLED,
        }:
            return job
        now = datetime.now(UTC)
        if job.state == AnalysisJobStatus.QUEUED:
            return self._save_analysis_job(
                job.model_copy(
                    update={
                        "state": AnalysisJobStatus.CANCELLED,
                        "phase": AnalysisJobPhase.CANCELLED,
                        "phase_detail": "文档解析已取消。",
                        "phase_updated_at": now,
                        "completed_at": now,
                        "cancel_requested": True,
                    }
                )
            )
        return self._save_analysis_job(
            job.model_copy(
                update={
                    "cancel_requested": True,
                    "phase_detail": "已请求取消；将在当前解析步骤结束后停止。",
                    "phase_updated_at": now,
                }
            )
        )

    def retry_analysis_job(
        self, authoring_dataset_id: str, *, job_id: str
    ) -> AuthoringAnalysisJob:
        with self.store.mutation(authoring_dataset_id):
            job = self.get_analysis_job(authoring_dataset_id, job_id)
            if job.state not in {
                AnalysisJobStatus.FAILED,
                AnalysisJobStatus.CANCELLED,
            }:
                raise ValueError("only a failed or cancelled analysis job can be retried")
            now = datetime.now(UTC)
            return self._save_analysis_job(
                job.model_copy(
                    update={
                        "state": AnalysisJobStatus.QUEUED,
                        "phase": AnalysisJobPhase.QUEUED,
                        "phase_detail": "文档解析任务已重新排队。",
                        "phase_updated_at": now,
                        "started_at": None,
                        "completed_at": None,
                        "cancel_requested": False,
                        "error_code": None,
                        "error_detail": None,
                    }
                )
            )

    def run_analysis_job(
        self,
        authoring_dataset_id: str,
        *,
        job_id: str,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> AuthoringAnalysisJob:
        """Run one persisted analysis job in a worker/threadpool context."""

        with self._analysis_job_lock(job_id):
            return self._run_analysis_job_locked(
                authoring_dataset_id,
                job_id=job_id,
                should_interrupt=should_interrupt,
            )

    def _run_analysis_job_locked(
        self,
        authoring_dataset_id: str,
        *,
        job_id: str,
        should_interrupt: Callable[[], bool] | None = None,
    ) -> AuthoringAnalysisJob:
        """Run after per-job serialization; cancellation remains concurrent."""

        with self.store.mutation(authoring_dataset_id):
            job = self.get_analysis_job(authoring_dataset_id, job_id)
            if job.state in {
                AnalysisJobStatus.COMPLETED,
                AnalysisJobStatus.FAILED,
                AnalysisJobStatus.CANCELLED,
            }:
                return job
            if job.cancel_requested:
                return self._cancel_analysis_job_locked(
                    authoring_dataset_id, job_id=job_id
                )
            now = datetime.now(UTC)
            job = self._save_analysis_job(
                job.model_copy(
                    update={
                        "state": AnalysisJobStatus.RUNNING,
                        "phase": AnalysisJobPhase.CANONICALIZING,
                        "phase_detail": "正在准备 DOCX 解析。",
                        "phase_updated_at": now,
                        "started_at": job.started_at or now,
                        "completed_at": None,
                        "attempts": job.attempts + 1,
                        "error_code": None,
                        "error_detail": None,
                    }
                )
            )

        def cancelled() -> bool:
            # Job files are atomically replaced. A parser checkpoint only reads.
            return self.get_analysis_job(authoring_dataset_id, job_id).cancel_requested

        def progress(phase: AnalysisJobPhase, detail: str) -> None:
            with self.store.mutation(authoring_dataset_id):
                current = self.get_analysis_job(authoring_dataset_id, job_id)
                if current.cancel_requested:
                    raise AnalysisCancelled("document analysis was cancelled")
                self._save_analysis_job(
                    current.model_copy(
                        update={
                            "phase": phase,
                            "phase_detail": detail,
                            "phase_updated_at": datetime.now(UTC),
                        }
                    )
                )

        try:
            self.analyze(
                authoring_dataset_id,
                on_progress=progress,
                should_cancel=cancelled,
                should_interrupt=should_interrupt,
            )
        except AnalysisInterrupted:
            with self.store.mutation(authoring_dataset_id):
                current = self.get_analysis_job(authoring_dataset_id, job_id)
                interrupted_at = datetime.now(UTC)
                return self._save_analysis_job(
                    current.model_copy(
                        update={
                            "state": AnalysisJobStatus.QUEUED,
                            "phase": AnalysisJobPhase.QUEUED,
                            "phase_detail": (
                                "应用正在关闭；解析已安全中断，将在下次启动后继续。"
                            ),
                            "phase_updated_at": interrupted_at,
                            "started_at": None,
                            "completed_at": None,
                            "cancel_requested": False,
                            "error_code": None,
                            "error_detail": None,
                        }
                    )
                )
        except AnalysisCancelled:
            with self.store.mutation(authoring_dataset_id):
                current = self.get_analysis_job(authoring_dataset_id, job_id)
                completed_at = datetime.now(UTC)
                return self._save_analysis_job(
                    current.model_copy(
                        update={
                            "state": AnalysisJobStatus.CANCELLED,
                            "phase": AnalysisJobPhase.CANCELLED,
                            "phase_detail": "文档解析已取消；可以重新尝试。",
                            "phase_updated_at": completed_at,
                            "completed_at": completed_at,
                            "cancel_requested": True,
                        }
                    )
                )
        except Exception as exc:  # noqa: BLE001 - persist unexpected parser failures so the job can be retried
            with self.store.mutation(authoring_dataset_id):
                current = self.get_analysis_job(authoring_dataset_id, job_id)
                completed_at = datetime.now(UTC)
                detail = str(exc).strip() or exc.__class__.__name__
                return self._save_analysis_job(
                    current.model_copy(
                        update={
                            "state": AnalysisJobStatus.FAILED,
                            "phase": AnalysisJobPhase.FAILED,
                            "phase_detail": "文档解析失败；修复原因后可以重试。",
                            "phase_updated_at": completed_at,
                            "completed_at": completed_at,
                            "error_code": "document_analysis_failed",
                            "error_detail": detail,
                        }
                    )
                )
        with self.store.mutation(authoring_dataset_id):
            current = self.get_analysis_job(authoring_dataset_id, job_id)
            completed_at = datetime.now(UTC)
            detail = (
                "文档解析已经完成；取消请求到达时结果已安全保存。"
                if current.cancel_requested
                else "文档解析完成。"
            )
            return self._save_analysis_job(
                current.model_copy(
                    update={
                        "state": AnalysisJobStatus.COMPLETED,
                        "phase": AnalysisJobPhase.COMPLETED,
                        "phase_detail": detail,
                        "phase_updated_at": completed_at,
                        "completed_at": completed_at,
                        "cancel_requested": False,
                    }
                )
            )

    def _save_analysis_job(
        self, job: AuthoringAnalysisJob
    ) -> AuthoringAnalysisJob:
        self.store.save_model(
            self.store.analysis_job_path(job.authoring_dataset_id, job.job_id), job
        )
        return job

    def canonical_view(self, authoring_dataset_id: str) -> CanonicalView:
        dataset = self.store.get(authoring_dataset_id)
        raw = dataset.analysis.get("canonical_view")
        if not raw:
            raise ValueError("dataset has not been analyzed")
        return CanonicalView.model_validate(raw)

    def canonical_markdown(self, authoring_dataset_id: str) -> str:
        view = self.canonical_view(authoring_dataset_id)
        workspace = self.store.workspace(authoring_dataset_id)
        return (workspace / "canonical" / "execution.md").read_text(encoding="utf-8")

    def document_view(self, authoring_dataset_id: str) -> FormalDocumentView:
        """Return the same source-faithful reading projection used by releases.

        The current Canonical Contract remains the authority.  This method is
        only a local, read-only projection for an author to inspect a proposed
        question's source in the original document order.
        """

        dataset = self.store.get(authoring_dataset_id)
        cache_key = (authoring_dataset_id, dataset.canonical_digest or "")
        cached = self._document_views.get(cache_key)
        if cached is not None:
            return cached
        canonical = FormalDatasetValidator._load_canonical_document(dataset, self.store)
        view = build_source_faithful_document_view(
            canonical=canonical,
            source_path=self.store.source_path(authoring_dataset_id),
            filename=dataset.source.original_filename,
        )
        self._document_views[cache_key] = view
        return view

    def delete(self, authoring_dataset_id: str) -> None:
        """Delete only a workspace the user has explicitly archived first."""

        with self.store.mutation(authoring_dataset_id):
            self._require_no_active_background_jobs(authoring_dataset_id)
            self.store.delete_archived(authoring_dataset_id)
        self._document_views = {
            key: view
            for key, view in self._document_views.items()
            if key[0] != authoring_dataset_id
        }

    def archive(self, authoring_dataset_id: str) -> AuthoringDataset:
        with self.store.mutation(authoring_dataset_id):
            self._require_no_active_background_jobs(authoring_dataset_id)
            return self.store.archive(authoring_dataset_id)

    def active_background_jobs(self, authoring_dataset_id: str) -> list[str]:
        """Return durable authoring jobs that can still write this workspace."""

        dataset = self.store.get(authoring_dataset_id)
        active: list[str] = []
        active.extend(
            f"analysis:{job.job_id}"
            for job in self.list_analysis_jobs(authoring_dataset_id)
            if job.state in {AnalysisJobStatus.QUEUED, AnalysisJobStatus.RUNNING}
        )
        active.extend(
            f"discovery:{job.job_id}"
            for job in self.workflow.list_discovery_jobs(dataset)
            if job.state in {DiscoveryJobStatus.QUEUED, DiscoveryJobStatus.RUNNING}
        )
        active.extend(
            f"generation:{job.job_id}"
            for job in self.workflow.list_generation_jobs(dataset)
            if job.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}
        )
        active.extend(
            f"quality:{job.job_id}"
            for job in self.workflow.list_quality_assessment_jobs(dataset)
            if job.state in {GenerationJobStatus.QUEUED, GenerationJobStatus.RUNNING}
        )
        return sorted(active)

    def _require_no_active_background_jobs(self, authoring_dataset_id: str) -> None:
        active = self.active_background_jobs(authoring_dataset_id)
        if active:
            raise ValueError(
                "authoring workspace has active background job(s): " + ", ".join(active)
            )
