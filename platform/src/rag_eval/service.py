"""Composition root for the local standalone platform."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import suppress
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from rag_eval.adapters.profiles import SystemProfile
from rag_eval.adapters.target import check_lightrag_target
from rag_eval.authoring import AuthoringService
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.admission import BenchmarkAdmissionService
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.datasets.portfolio import BenchmarkPortfolioService
from rag_eval.datasets.registry_checkpoint import has_history, is_projection
from rag_eval.datasets.suites import BenchmarkSuiteStore
from rag_eval.execution import RunExecutor
from rag_eval.execution_provider import ExecutionProviderRegistry, ExecutionRequest
from rag_eval.jobs import JobRecord, JobStore
from rag_eval.llm import LLMConfigurationService
from rag_eval.products import (
    EvaluationSubmission,
    ProductResources,
    SystemConnection,
    effective_query_settings,
)
from rag_eval.reviews import (
    AnswerSupportReviewStore,
    CaseReviewStore,
    SemanticAnswerReviewer,
    SemanticAnswerSupportReviewer,
    SemanticReviewCoordinator,
)
from rag_eval.run_presentations import RunPresentationStore
from rag_eval.runs.history import RunArtifactHistory
from rag_eval.runs.index_snapshots import PreparedIndexStore
from rag_eval.runs.plans import (
    ResolvedRunPlanReferenceV2,
    ResolvedRunPlanStore,
    ResolvedRunPlanV2,
)
from rag_eval.runs.records import RunRecordStoreV2
from rag_eval.runtime_admission import (
    NewRunAdmissionError,
    admit_new_public_experiment,
)
from rag_eval.secrets import DeferredSecretStore, create_secret_store
from rag_eval.storage.experiments import ExperimentStore
from rag_eval.storage.home_access import HomeAccess
from rag_eval.storage.layout import PlatformPaths
from rag_eval.supervisor import JobSupervisor
from rag_eval.systems import ResolvedSystem, SystemRegistry, SystemResolver


class PlatformService:
    def __init__(
        self,
        paths: PlatformPaths,
        *,
        product_enabled: bool | None = None,
        automatic_semantic_reviews: bool | None = None,
        semantic_review_timeout_seconds: float | None = None,
        managed_secret: str | None = None,
    ) -> None:
        self.product_enabled = (
            os.environ.get("RAG_EVAL_PRODUCT_LAYER_ENABLED", "1") != "0"
            if product_enabled is None
            else product_enabled
        )
        self.automatic_semantic_reviews_enabled = (
            os.environ.get("RAG_EVAL_AUTOMATIC_SEMANTIC_REVIEWS", "0").strip().lower()
            in {"1", "true", "yes", "on"}
            if automatic_semantic_reviews is None
            else automatic_semantic_reviews
        )
        review_timeout = (
            float(os.environ.get("RAG_EVAL_SEMANTIC_REVIEW_TIMEOUT_SECONDS", "120"))
            if semantic_review_timeout_seconds is None
            else semantic_review_timeout_seconds
        )
        if (
            not isfinite(review_timeout)
            or review_timeout <= 0
            or review_timeout > 3600
        ):
            raise ValueError(
                "semantic-review timeout must be between 0 and 3600 seconds"
            )
        self.semantic_review_timeout_seconds = review_timeout
        self.home_access = HomeAccess(paths.home, managed_secret)
        paths.initialize(product_enabled=self.product_enabled)
        self.paths = paths
        self.case_reviews = CaseReviewStore(paths.case_reviews) if self.product_enabled else None
        self.answer_support_reviews = (
            AnswerSupportReviewStore(paths.answer_support_reviews)
            if self.product_enabled
            else None
        )
        self.run_presentations = (
            RunPresentationStore(paths.run_presentations)
            if self.product_enabled
            else None
        )
        # Admission and editable runtime configuration share this lock.  It
        # closes the race where a save observes no active Job while a queue
        # operation is simultaneously freezing the prior System/LLM route.
        self.configuration_mutation_lock = threading.RLock()
        self.experiments = ExperimentStore(paths.experiments)
        self.resolved_run_plans = ResolvedRunPlanStore(paths.resolved_run_plans)
        self.run_records = RunRecordStoreV2(
            paths.runs,
            self.resolved_run_plans,
        )
        self.jobs = JobStore(paths.jobs, self.run_records)
        self.systems = SystemRegistry(paths.systems)
        self.llm = LLMConfigurationService(paths.llm_configuration) if self.product_enabled else None
        self.semantic_reviewer = (
            SemanticAnswerReviewer(
                self.case_reviews,
                self.llm,
                timeout_seconds=review_timeout,
            )
            if self.case_reviews is not None
            else None
        )
        self.semantic_support_reviewer = (
            SemanticAnswerSupportReviewer(
                self.answer_support_reviews,
                self.llm,
                timeout_seconds=review_timeout,
            )
            if self.answer_support_reviews is not None
            else None
        )
        self.secrets = (
            DeferredSecretStore(lambda: create_secret_store(paths.dev_secrets))
            if self.product_enabled
            else None
        )
        self.products = ProductResources(
            drafts=paths.evaluation_drafts,
            connections=paths.system_connections,
            submissions=paths.evaluation_submissions,
        ) if self.product_enabled else None
        self.providers = ExecutionProviderRegistry(
            profiles=self.products.profiles if self.products is not None else None,
        )
        self.authoring = (
            AuthoringService(
                paths.authoring_datasets,
                llm_configuration=self.llm,
                secret_store=self.secrets,
            )
            if self.product_enabled
            else None
        )
        self.formal_datasets = (
            FormalDatasetReleaseService(
                authoring_store=self.authoring.store,
                release_root=paths.formal_dataset_releases,
            )
            if self.authoring is not None
            else None
        )
        if self.formal_datasets is not None:
            self.formal_datasets.recover_authoring_publications()
        self.portfolios = (
            BenchmarkPortfolioService(
                paths.benchmark_portfolios,
                source_root=BenchmarkPortfolioService.default_source_root(),
                ledger=self.formal_datasets.ledger,
                releases=self.formal_datasets.releases,
            )
            if self.formal_datasets is not None
            else None
        )
        if self.portfolios is not None:
            # The checked-in Blueprint source is imported as an immutable planning
            # contract.  This never writes to the source CSV/Markdown nor creates
            # an Authoring Case/Gold or any executable Benchmark payload.
            self.portfolios.bootstrap_v0_dry_run()
            self.portfolios.bootstrap_v0_held_out()
        self.run_history = RunArtifactHistory(
            self.run_records,
            self.resolved_run_plans,
            presentations=self.run_presentations,
        )
        self.benchmark_admission = (
            BenchmarkAdmissionService(paths.benchmark_admission, portfolios=self.portfolios)
            if self.portfolios is not None
            else None
        )
        if self.benchmark_admission is not None:
            self.benchmark_admission.bootstrap()
        self.executor = RunExecutor(
            self.formal_datasets,
            self.run_records,
            index_snapshots=PreparedIndexStore(paths.index_snapshots),
            require_active_release=self.require_active_release,
        )
        self.semantic_review_coordinator = (
            SemanticReviewCoordinator(
                self.semantic_reviewer,
                self.run_history.artifact_case_models,
            )
            if self.semantic_reviewer is not None
            else None
        )
        self.semantic_support_review_coordinator = (
            SemanticReviewCoordinator(
                self.semantic_support_reviewer,
                self.run_history.artifact_case_models,
            )
            if self.semantic_support_reviewer is not None
            else None
        )
        self.system_resolver = SystemResolver(
            self.systems,
            self.products,
            self.secrets,
            self.llm,
        )
        self.supervisor = JobSupervisor(
            self.jobs,
            self.resolved_run_plans,
            self.run_records,
            self.system_resolver,
            self.executor,
            self.providers,
            on_run_completed=(
                self._schedule_post_run_reviews
                if self.automatic_semantic_reviews_enabled
                and (
                    self.semantic_review_coordinator is not None
                    or self.semantic_support_review_coordinator is not None
                )
                else None
            ),
        )

    def check_product_worker(
        self,
        connection: SystemConnection,
        system: ResolvedSystem,
        config: dict[str, object],
    ) -> None:
        """Probe identity and capabilities without sending a document or query."""
        run_id = f"connection-test-{uuid4().hex}"
        self.paths.product_uploads.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(
            prefix=run_id, dir=self.paths.product_uploads, ignore_cleanup_errors=True
        ) as name:
            root = Path(name)
            source, work = root / "source", root / "work"
            source.mkdir()
            work.mkdir()
            handle = self.providers.get(system.provider).start(
                ExecutionRequest(
                    system.command, run_id, root / "worker.log", source, work
                )
            )
            try:
                health = handle.client.health()
                if not health.ready:
                    raise ValueError("Worker health check failed")
                if health.identity.system_id != connection.system_id:
                    raise ValueError(
                        "Worker health identity does not match the selected system"
                    )
                if health.identity.adapter_id != system.command.adapter_id:
                    raise ValueError(
                        "Worker health identity does not match the selected adapter"
                    )
                if health.identity.adapter_id == "lightrag":
                    check_lightrag_target(
                        config,
                        getattr(health, "details", {}),
                        direct=connection.connection_mode == "direct_service",
                    )
            finally:
                with suppress(Exception):
                    handle.stop()

    def _verify_query_target(
        self, experiment: ExperimentSpec, profile: SystemProfile
    ) -> None:
        """Validate a standalone experiment against its actual selected profile."""
        if profile.adapter_id != "lightrag":
            return
        assert self.products is not None
        connection = self.products.get_connection(experiment.connection_key)
        selected = experiment.adapter_config
        if (
            selected.get("connection_mode", "managed_worker")
            != connection.connection_mode
        ):
            raise NewRunAdmissionError(
                "LightRAG connection mode differs from the selected system"
            )
        if selected.get("service_url") != connection.service_url:
            raise NewRunAdmissionError(
                "LightRAG service_url differs from the selected system"
            )
        tested, _ = effective_query_settings(connection, profile)
        # Reuse a live connection test only for the same capability requirements.
        defaults = {
            "query_mode": "naive",
            "context_policy": "native",
            "expected_target_source_digest": None,
        }
        if connection.readiness_is_current and all(
            tested.get(key, default) == selected.get(key, default)
            for key, default in defaults.items()
        ):
            return
        try:
            system = self.system_resolver.resolve_candidate(
                connection, runtime_model_selection=experiment.runtime_model_selection
            )
            self.check_product_worker(connection, system, selected)
        except Exception as exc:
            raise NewRunAdmissionError(
                "LightRAG Worker capability check failed"
            ) from exc

    def admit_new_public_experiment(
        self,
        experiment: ExperimentSpec,
    ) -> ResolvedRunPlanReferenceV2:
        """Validate and freeze the one immutable plan bound to an Experiment."""

        return self.resolved_run_plans.create(
            self.resolve_new_public_experiment(experiment)
        )

    def require_active_release(self, release_id: str) -> None:
        registry = self.paths.product / "curation" / "benchmark-suites.sqlite3"
        try:
            if registry.exists() or registry.is_symlink() or has_history(self.paths):
                BenchmarkSuiteStore(self).require_active_release(release_id)
            elif is_projection(self.formal_datasets, release_id):
                raise ValueError("missing suite registry for a public projection")
        except (OSError, ValueError, sqlite3.Error):
            # A local Job's error is public. Never copy private review metadata.
            raise NewRunAdmissionError(
                "development Release is not eligible for execution"
            ) from None

    def resolve_new_public_experiment(
        self,
        experiment: ExperimentSpec,
    ) -> ResolvedRunPlanV2:
        """Resolve Native v2 authority without persisting a preview plan."""

        if self.formal_datasets is None:
            raise NewRunAdmissionError(
                "immutable Benchmark Releases are unavailable in this Platform mode"
            )
        if not experiment.dataset_release_id:
            raise NewRunAdmissionError("a Benchmark Release is required for execution")
        self.require_active_release(experiment.dataset_release_id)
        try:
            benchmark = self.formal_datasets.resolve_native_benchmark(
                experiment.dataset_release_id,
                case_ids=(
                    None
                    if experiment.case_ids is None
                    else tuple(experiment.case_ids)
                ),
                seed=experiment.seed,
                expected_case_selection_id=experiment.case_selection_id,
            )
        except (OSError, ValueError) as exc:
            raise NewRunAdmissionError(
                "selected Benchmark Release cannot produce a verified native snapshot"
            ) from exc
        try:
            system_identity = self.system_resolver.plan_identity(
                self.system_resolver.experiment_key(experiment),
                expected_adapter_id=experiment.adapter_id,
                runtime_model_selection=experiment.runtime_model_selection,
            )
            profile = None
            if system_identity.worker_profile_kind == "product_profile":
                if self.products is None:
                    raise ValueError("product profiles are unavailable")
                profile = self.products.profiles.get(
                    system_identity.worker_profile_id,
                    system_identity.worker_profile_version,
                )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise NewRunAdmissionError(
                "selected System/Adapter worker profile is unavailable or invalid"
            ) from exc
        plan = admit_new_public_experiment(
            experiment,
            benchmark,
            system_identity=system_identity,
            profile=profile,
        )
        self.resolved_run_plans.check_binding(plan)
        if profile is not None:
            self._verify_query_target(experiment, profile)
        return plan

    def queue_new_public_experiment(
        self,
        experiment: ExperimentSpec,
        *,
        submission_id: str | None = None,
    ) -> JobRecord:
        """Freeze and attach the exact plan before a Job becomes queued."""

        self.home_access.standalone()
        with self.configuration_mutation_lock:
            reference = self.admit_new_public_experiment(experiment)
            return self._enqueue(experiment, reference, submission_id)

    def submit_evaluation(self, submission: EvaluationSubmission) -> JobRecord | None:
        """Resolve once before persisting the immutable draft or queueing its job."""
        self.home_access.standalone()
        if self.products is None:
            raise ValueError("product layer is disabled")
        with self.configuration_mutation_lock, self.products.submission_transaction():
            experiment = submission.experiment
            plan = self.resolve_new_public_experiment(experiment)
            self.products.create_submission(submission)
            reference = self.resolved_run_plans.create(plan)
            self.experiments.create(experiment)
            if not submission.queue_requested:
                return None
            return self._enqueue(experiment, reference, submission.submission_id)

    def _enqueue(
        self,
        experiment: ExperimentSpec,
        reference: ResolvedRunPlanReferenceV2,
        submission_id: str | None,
    ) -> JobRecord:
        plan = self.resolved_run_plans.get(reference)
        return self.jobs.create_or_get_active(
            experiment,
            resolved_plan=reference,
            execution_provider=plan.system.execution_provider,
            idempotency_key=submission_id,
        )

    def _schedule_post_run_reviews(self, run_id: str) -> None:
        """Start independent answer-equivalence and answer-support proposals."""

        if self.semantic_review_coordinator is not None:
            self.semantic_review_coordinator.schedule(run_id, automatic=True)
        if self.semantic_support_review_coordinator is not None:
            self.semantic_support_review_coordinator.schedule(run_id, automatic=True)

    def standard_worker_python(self, profile_id: str, fallback: str) -> str:
        """Resolve a local standard-adapter runtime without exposing it in Basic UI."""
        environment_key = "RAG_EVAL_" + profile_id.upper().replace("-", "_") + "_WORKER_PYTHON"
        return os.environ.get(environment_key, fallback)
