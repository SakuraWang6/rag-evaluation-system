"""Composition root for the local standalone platform."""

from __future__ import annotations

import os
import threading
from math import isfinite

from rag_eval.authoring import AuthoringService
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.admission import BenchmarkAdmissionService
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.datasets.portfolio import BenchmarkPortfolioService
from rag_eval.execution import RunExecutor
from rag_eval.execution_provider import ExecutionProviderRegistry
from rag_eval.jobs import JobRecord, JobStore
from rag_eval.llm import LLMConfigurationService
from rag_eval.products import (
    LIGHTRAG_DEFAULT_PROFILE_VERSION,
    ProductResources,
    SystemConnection,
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
from rag_eval.storage.layout import PlatformPaths
from rag_eval.supervisor import JobSupervisor
from rag_eval.systems import SystemRegistry, SystemResolver


class PlatformService:
    def __init__(
        self,
        paths: PlatformPaths,
        *,
        product_enabled: bool | None = None,
        automatic_semantic_reviews: bool | None = None,
        semantic_review_timeout_seconds: float | None = None,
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
        self.jobs = JobStore(paths.jobs)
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
        self.systems = SystemRegistry(paths.systems)
        self.providers = ExecutionProviderRegistry()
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
        if self.products is not None and os.environ.get("RAG_EVAL_BOOTSTRAP_LOCAL_SYSTEM") == "1":
            self._bootstrap_local_system()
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

    def admit_new_public_experiment(
        self,
        experiment: ExperimentSpec,
    ) -> ResolvedRunPlanReferenceV2:
        """Validate and freeze the one immutable plan bound to an Experiment."""

        return self.resolved_run_plans.create(
            self.resolve_new_public_experiment(experiment)
        )

    def resolve_new_public_experiment(
        self,
        experiment: ExperimentSpec,
    ) -> ResolvedRunPlanV2:
        """Resolve Native v2 authority without persisting a preview plan."""

        if self.formal_datasets is None:
            raise NewRunAdmissionError(
                "immutable Benchmark Releases are unavailable in this Platform mode"
            )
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
                experiment.system_id,
                expected_adapter_id=experiment.adapter_id,
                runtime_model_selection=experiment.runtime_model_selection,
            )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise NewRunAdmissionError(
                "selected System/Adapter worker profile is unavailable or invalid"
            ) from exc
        return admit_new_public_experiment(
            experiment,
            benchmark,
            system_identity=system_identity,
        )

    def queue_new_public_experiment(
        self,
        experiment: ExperimentSpec,
        *,
        submission_id: str | None = None,
    ) -> JobRecord:
        """Freeze and attach the exact plan before a Job becomes queued."""

        with self.configuration_mutation_lock:
            reference = self.admit_new_public_experiment(experiment)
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
            self.semantic_review_coordinator.schedule(run_id)
        if self.semantic_support_review_coordinator is not None:
            self.semantic_support_review_coordinator.schedule(run_id)

    def standard_worker_python(self, profile_id: str, fallback: str) -> str:
        """Resolve a local standard-adapter runtime without exposing it in Basic UI."""
        environment_key = "RAG_EVAL_" + profile_id.upper().replace("-", "_") + "_WORKER_PYTHON"
        return os.environ.get(environment_key, fallback)

    def _bootstrap_local_system(self) -> None:
        """Create the local LightRAG connection once for the bundled launcher.

        This is configuration only: no Worker is launched during Platform
        startup.  The regular supervisor owns each Worker for one queued run
        and publishes the resulting RunRecordV2 and Artifact 2.0.
        """
        assert self.products is not None
        try:
            connection = self.products.get_connection("lightrag")
        except FileNotFoundError:
            connection = None
        if connection is not None:
            # A saved connection is explicitly pinned to its immutable profile
            # version.  Startup never rewrites it; the UI can identify and
            # offer the registry's latest version as an intentional upgrade.
            return
        profile = self.products.profiles.get(
            "lightrag", LIGHTRAG_DEFAULT_PROFILE_VERSION
        )
        self.products.save_connection(
            SystemConnection(
                system_id=profile.system_id,
                display_name="LightRAG (local)",
                profile_id=profile.profile_id,
                profile_version=profile.profile_version,
                execution_provider="local",
                logical_endpoint_ref="ollama.local",
                python_executable=self.standard_worker_python(profile.profile_id, os.sys.executable),
                request_timeout_seconds=600.0,
            )
        )
