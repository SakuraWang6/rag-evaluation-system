"""Editable product-layer resources that compile into frozen research contracts.

Nothing in this module changes Benchmark Release, ExperimentSpec, Worker Wire, scoring, or
replay semantics.  It deliberately stores drafts outside immutable artifact
directories so the product layer can be switched off without affecting CLI use.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import uuid
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.adapters.model_binding import bind_adapter_models
from rag_eval.adapters.profiles import SystemProfile, SystemProfileRegistry
from rag_eval.adapters.target import validate_query_policy
from rag_eval.artifact_contract import artifact_digest
from rag_eval.contracts.benchmark import benchmark_case_selection_id
from rag_eval.contracts.run import ExperimentSpec, RuntimeModelSelection
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.runs.plans import (
    ResolvedRunPlanReferenceV2,
    ResolvedRunPlanV2,
    digest_json,
)
from rag_eval.runtime_admission import require_no_public_corpus_selector
from rag_eval.secrets import SAFE_ENVIRONMENT_KEYS
from rag_eval.storage.atomic import atomic_write_json, exclusive_writer
from rag_eval.storage.ids import safe_id


class ProductModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductMode(StrEnum):
    BASIC = "basic"
    ADVANCED = "advanced"


_FORBIDDEN_ADAPTER_ROUTE_KEYS = frozenset(
    {
        "api_key",
        "base_url",
        "embedding_api_key",
        "embedding_host",
        "endpoint",
        "host",
        "llm_api_key",
        "llm_host",
        "query_llm_api_key",
        "query_llm_host",
        "service_url",
    }
)


class ConnectionComponentStatus(StrEnum):
    NOT_TESTED = "not_tested"
    PASSED = "passed"
    FAILED = "failed"


class SystemConnectionReadiness(ProductModel):
    """One side-effect-free or persisted readiness observation."""

    configuration_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    effective_endpoint_identity_digest: str = Field(
        pattern=r"^sha256:[0-9a-f]{64}$"
    )
    worker_status: ConnectionComponentStatus
    generation_model_status: ConnectionComponentStatus
    embedding_model_status: ConnectionComponentStatus
    tested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    worker_message: str | None = Field(default=None, max_length=500)
    generation_model_message: str | None = Field(default=None, max_length=500)
    embedding_model_message: str | None = Field(default=None, max_length=500)

    @property
    def aggregate_status(self) -> Literal["not_tested", "passed", "failed"]:
        statuses = (
            self.worker_status,
            self.generation_model_status,
            self.embedding_model_status,
        )
        if all(item == ConnectionComponentStatus.PASSED for item in statuses):
            return "passed"
        if any(item == ConnectionComponentStatus.FAILED for item in statuses):
            return "failed"
        return "not_tested"


def readiness_api_view(
    readiness: SystemConnectionReadiness,
) -> dict[str, Any]:
    return {
        "status": readiness.aggregate_status,
        "config_digest": readiness.configuration_digest,
        "effective_endpoint_identity_digest": (
            readiness.effective_endpoint_identity_digest
        ),
        "tested_at": readiness.tested_at,
        "worker": {
            "status": readiness.worker_status.value,
            "message": readiness.worker_message,
        },
        "model": {
            "status": readiness.generation_model_status.value,
            "message": readiness.generation_model_message,
        },
        "embedding": {
            "status": readiness.embedding_model_status.value,
            "message": readiness.embedding_model_message,
        },
    }


class SystemConnection(ProductModel):
    connection_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$", exclude_if=lambda value: value is None
    )
    system_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    profile_id: str
    profile_version: str
    execution_provider: Literal["local", "docker"] = "local"
    connection_mode: Literal["managed_worker", "direct_service"] = "managed_worker"
    service_url: str | None = None
    logical_endpoint_ref: str = Field(
        default="ollama.local",
        pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$",
    )
    python_executable: str = Field(default_factory=lambda: sys.executable)
    non_secret_environment: dict[str, str] = Field(default_factory=dict)
    secret_bindings: dict[str, str] = Field(default_factory=dict)
    adapter_overrides: dict[str, Any] = Field(default_factory=dict)
    query_overrides: dict[str, Any] = Field(default_factory=dict)
    metric_overrides: dict[str, Any] = Field(default_factory=dict)
    # Fresh Docker indexes for real models can legitimately take longer than
    # the per-case request timeout.  Existing saved connections retain their
    # value; this is the conservative default for newly created product ones.
    request_timeout_seconds: float = Field(default=600.0, gt=0, le=3600)
    connection_test_status: Literal["not_tested", "passed", "failed"] = "not_tested"
    last_connection_tested_at: datetime | None = None
    connection_test_config_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    connection_test_effective_endpoint_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    worker_test_status: ConnectionComponentStatus = ConnectionComponentStatus.NOT_TESTED
    generation_model_test_status: ConnectionComponentStatus = ConnectionComponentStatus.NOT_TESTED
    embedding_model_test_status: ConnectionComponentStatus = ConnectionComponentStatus.NOT_TESTED
    connection_test_messages: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_connection_mode(self) -> SystemConnection:
        if self.connection_mode == "direct_service":
            if self.execution_provider != "local":
                raise ValueError(
                    "direct service mode requires the local Worker provider"
                )
            if self.service_url is None:
                raise ValueError("direct service URL is required")
            self.service_url = normalize_direct_service_url(self.service_url)
        elif self.service_url is not None:
            raise ValueError("managed Worker mode must not set a direct service URL")
        return self

    @property
    def key(self) -> str:
        return self.connection_id or self.system_id

    @property
    def provenance_capability(self) -> Literal["canonical", "answer_only"]:
        return "answer_only" if self.connection_mode == "direct_service" else "canonical"

    def provenance_for(self, profile: SystemProfile) -> Literal["canonical", "answer_only"]:
        return self.provenance_capability if profile.retrieval_supported else "answer_only"

    def configuration_digest(self) -> str:
        """Identity of all launch-affecting editable connection fields."""

        payload = {
            "system_id": self.system_id,
            **({"connection_id": self.connection_id} if self.connection_id else {}),
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "execution_provider": self.execution_provider,
            "connection_mode": self.connection_mode,
            "service_url": self.service_url,
            "logical_endpoint_ref": self.logical_endpoint_ref,
            "python_executable": self.python_executable,
            "non_secret_environment": self.non_secret_environment,
            "secret_binding_reference_digests": {
                key: hashlib.sha256(reference.encode("utf-8")).hexdigest()
                for key, reference in sorted(self.secret_bindings.items())
            },
            "adapter_overrides": self.adapter_overrides,
            "query_overrides": self.query_overrides,
            "metric_overrides": self.metric_overrides,
            "request_timeout_seconds": self.request_timeout_seconds,
        }
        # Older observations did not check effective mode and policy together.
        if self.profile_id == "lightrag":
            payload["target_check_version"] = 2
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(encoded).hexdigest()

    def with_readiness(
        self,
        readiness: SystemConnectionReadiness,
    ) -> SystemConnection:
        expected = self.configuration_digest()
        if readiness.configuration_digest != expected:
            raise ValueError("connection readiness does not match candidate configuration")
        messages = {
            key: value
            for key, value in {
                "worker": readiness.worker_message,
                "generation_model": readiness.generation_model_message,
                "embedding_model": readiness.embedding_model_message,
            }.items()
            if value
        }
        return self.model_copy(
            update={
                "connection_test_status": readiness.aggregate_status,
                "last_connection_tested_at": readiness.tested_at,
                "connection_test_config_digest": expected,
                "connection_test_effective_endpoint_digest": (
                    readiness.effective_endpoint_identity_digest
                ),
                "worker_test_status": readiness.worker_status,
                "generation_model_test_status": readiness.generation_model_status,
                "embedding_model_test_status": readiness.embedding_model_status,
                "connection_test_messages": messages,
            }
        )

    @property
    def readiness_observation_is_current(self) -> bool:
        if self.connection_test_config_digest != self.configuration_digest():
            return False
        if self.connection_test_effective_endpoint_digest is None:
            # Historical observations were not bound to the physical endpoint
            # selected by a logical reference and are therefore stale.
            return False
        try:
            if self.connection_mode == "direct_service":
                metadata = direct_service_endpoint_metadata(self.service_url or "")
            else:
                from rag_eval.execution_provider import runtime_endpoint

                _, metadata = runtime_endpoint(
                    self.logical_endpoint_ref, self.execution_provider
                )
        except (OSError, ValueError):
            return False
        return (
            metadata.get("effective_endpoint_identity_digest")
            == self.connection_test_effective_endpoint_digest
        )

    @property
    def readiness_is_current(self) -> bool:
        return (
            self.readiness_observation_is_current
            and self.connection_test_status == "passed"
            and self.worker_test_status == ConnectionComponentStatus.PASSED
            and self.generation_model_test_status == ConnectionComponentStatus.PASSED
            and self.embedding_model_test_status == ConnectionComponentStatus.PASSED
        )


def normalize_direct_service_url(value: str) -> str:
    """Return a credential-free, stable HTTP origin/path for an external service."""

    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("direct service URL must be absolute HTTP(S)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("direct service URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("direct service URL must not contain query or fragment")
    try:
        _ = parsed.port  # urlsplit defers range validation until this property is read.
    except ValueError as exc:
        raise ValueError("direct service URL has an invalid port") from exc
    if parsed.path not in {"", "/"}:
        raise ValueError("direct service URL must not contain a path")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))


def direct_service_endpoint_metadata(value: str) -> dict[str, str]:
    normalized = normalize_direct_service_url(value)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return {
        "effective_endpoint_identity_digest": f"sha256:{digest}",
        "connection_mode": "direct_service",
        "provenance_capability": "answer_only",
    }


class EvaluationDraft(ProductModel):
    connection_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$", exclude_if=lambda value: value is None
    )
    draft_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    mode: ProductMode = ProductMode.BASIC
    dataset_release_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    system_id: str | None = None
    profile_id: str | None = None
    profile_version: str | None = None
    display_name: str = ""
    adapter_overrides: dict[str, Any] = Field(default_factory=dict)
    query_overrides: dict[str, Any] = Field(default_factory=dict)
    metric_overrides: dict[str, Any] = Field(default_factory=dict)
    runtime_model_selection: RuntimeModelSelection | None = None
    case_ids: list[str] | None = None
    seed: int = 0
    repetitions: int = Field(default=1, ge=1)
    formal: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_adapter_route(self) -> EvaluationDraft:
        _require_server_owned_route(self.adapter_overrides)
        return self


class EvaluationPreview(ProductModel):
    draft_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    preview_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    experiment: ExperimentSpec
    remote_confirmation_required: bool

    def require_confirmation(self, digest: str, *, queue: bool, confirm_remote: bool) -> None:
        if self.preview_digest != digest:
            raise ValueError("evaluation inputs changed; preview the draft again")
        if queue and self.remote_confirmation_required and not confirm_remote:
            raise ValueError("confirm remote model use for this preview before queueing")

    @classmethod
    def for_draft(
        cls,
        draft: EvaluationDraft,
        connection: SystemConnection,
        experiment: ExperimentSpec,
        plan: ResolvedRunPlanV2,
        *,
        remote_confirmation_required: bool,
    ) -> EvaluationPreview:
        draft_digest = artifact_digest(draft)
        return cls(
            draft_digest=draft_digest,
            preview_digest=digest_json(
                {
                    "draft_digest": draft_digest,
                    "connection_revision": artifact_digest(connection),
                    "resolved_plan_digest": artifact_digest(plan),
                    "remote_confirmation_required": remote_confirmation_required,
                }
            ),
            experiment=experiment,
            remote_confirmation_required=remote_confirmation_required,
        )


class EvaluationSubmission(EvaluationPreview):
    """Durable, idempotent result of finalizing one editable draft.

    The frozen Experiment is stored with the mapping so a retry never
    re-canonicalizes a draft against newer System/LLM configuration.  A new
    run request must therefore start from a new draft/submission identity.
    """

    schema_version: Literal["2.0"] = "2.0"
    submission_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    draft_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    resolved_plan: ResolvedRunPlanReferenceV2
    queue_requested: bool
    job_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def require_retry(self, digest: str, *, queue: bool) -> None:
        if self.preview_digest != digest or self.queue_requested != queue:
            raise ValueError("retry requires the original preview and queue choice")


def _nested_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        keys = {str(key).casefold() for key in value}
        for nested in value.values():
            keys.update(_nested_keys(nested))
        return keys
    if isinstance(value, list):
        keys: set[str] = set()
        for nested in value:
            keys.update(_nested_keys(nested))
        return keys
    return set()


def _require_server_owned_route(overrides: dict[str, Any]) -> None:
    forbidden = sorted(_nested_keys(overrides) & _FORBIDDEN_ADAPTER_ROUTE_KEYS)
    if forbidden:
        raise ValueError(
            "physical endpoints and credentials are server-owned; "
            "unsupported adapter override key(s): " + ", ".join(forbidden)
        )


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = json.loads(json.dumps(base))
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def effective_query_settings(
    connection: SystemConnection,
    profile: SystemProfile,
    draft: EvaluationDraft | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply the same profile limits to a connection and its final draft."""
    adapter = deep_merge(
        profile.defaults["adapter_config"], connection.adapter_overrides
    )
    query = deep_merge(profile.defaults["query_config"], connection.query_overrides)
    if draft is not None:
        adapter = deep_merge(adapter, draft.adapter_overrides)
        query = deep_merge(query, draft.query_overrides)
    validate_query_policy(
        profile.adapter_id,
        adapter,
        query,
        profile=profile,
        connection_mode=connection.connection_mode,
    )
    return adapter, query


def canonical_experiment(
    draft: EvaluationDraft,
    connection: SystemConnection,
    profile: SystemProfile,
    *,
    case_ids: list[str],
    system_config_digest: str | None = None,
    scorer_digest: str | None = None,
) -> ExperimentSpec:
    if draft.connection_id != connection.connection_id or draft.system_id not in (None, connection.system_id):
        raise ValueError("draft identifies a different system connection")
    if draft.profile_id != connection.profile_id or draft.profile_version != connection.profile_version:
        raise ValueError("evaluation draft and system connection profile versions differ")
    if connection.system_id != profile.system_id or connection.profile_id != profile.profile_id:
        raise ValueError("system connection does not match selected profile")
    profile.validate_mode(connection.connection_mode, connection.execution_provider)
    if draft.formal:
        raise ValueError("formal experiments must be created in Advanced with frozen research artifacts")
    adapter, query = effective_query_settings(connection, profile, draft)
    adapter["connection_mode"] = connection.connection_mode
    bind_adapter_models(adapter, profile, connection.connection_mode, draft.runtime_model_selection)
    if connection.connection_mode == "direct_service":
        adapter["service_url"] = connection.service_url
    require_no_public_corpus_selector(adapter)
    metrics = deep_merge(profile.defaults["metric_config"], connection.metric_overrides)
    metrics = deep_merge(metrics, draft.metric_overrides)
    selected_case_ids = None if draft.case_ids is None else sorted(draft.case_ids)
    selected = sorted(case_ids if selected_case_ids is None else selected_case_ids)
    policy = "all" if draft.case_ids is None else "explicit"
    selection_id = benchmark_case_selection_id(
        selected,
        policy=policy,
        seed=draft.seed,
    )
    # The experiment ID is also the durable idempotency key used by
    # ExperimentStore.  It must represent *all* persisted experiment content,
    # not merely the dataset and seed: changing a selected model or any
    # effective override must create a distinct experiment rather than collide
    # with a previous run that happened to use the same display name.
    effective_scorer_digest = scorer_digest or scorer_source_digest()
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "dataset_release_id": draft.dataset_release_id,
                "system_id": connection.system_id,
                **({"connection_id": connection.key, "connection_digest": connection.configuration_digest()} if connection.connection_id else {}),
                # A changed worker runtime must not be rebound to an existing
                # experiment's immutable resolved plan.  Product callers pass
                # the resolver's secret-safe digest; direct library callers
                # may omit it when no resolved System identity is available.
                "system_config_digest": system_config_digest,
                # The resolved plan freezes metric descriptors containing the
                # scorer source digest.  A scorer change must therefore mint a
                # new Experiment ID instead of colliding with the old plan.
                "scorer_digest": effective_scorer_digest,
                "adapter_id": profile.adapter_id,
                "adapter_config": adapter,
                "query_config": query,
                "metric_config": metrics,
                "runtime_model_selection": (
                    draft.runtime_model_selection.model_dump(mode="json")
                    if draft.runtime_model_selection is not None
                    else None
                ),
                "case_ids": selected_case_ids,
                "case_selection_id": selection_id,
                "seed": draft.seed,
                "repetitions": draft.repetitions,
                "formal": draft.formal,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", draft.display_name.strip()).strip("-") or "evaluation"
    return ExperimentSpec(
        experiment_id=f"{name}-{fingerprint}",
        display_name=draft.display_name.strip() or None,
        dataset_release_id=draft.dataset_release_id,
        system_id=connection.system_id,
        connection_id=connection.connection_id,
        connection_digest=connection.configuration_digest() if connection.connection_id else None,
        adapter_id=profile.adapter_id,
        adapter_config=adapter,
        query_config=query,
        metric_config=metrics,
        runtime_model_selection=draft.runtime_model_selection,
        case_ids=selected_case_ids,
        case_selection_id=selection_id,
        seed=draft.seed,
        repetitions=draft.repetitions,
    )


class JsonProductStore:
    def __init__(self, root: Path, model: type[ProductModel]) -> None:
        self.root = root
        self.model = model
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, item: ProductModel, identifier: str) -> ProductModel:
        atomic_write_json(self.root / f"{safe_id(identifier)}.json", item.model_dump(mode="json"))
        return item

    def get(self, identifier: str) -> ProductModel:
        return self.model.model_validate_json((self.root / f"{safe_id(identifier)}.json").read_text(encoding="utf-8"))

    def delete(self, identifier: str) -> ProductModel:
        """Delete one editable product record and return its last value.

        Product connections are intentionally editable configuration, unlike
        run/release artifacts.  The API uses the returned value to clean up
        only the secret references owned by the deleted connection.
        """

        path = self.root / f"{safe_id(identifier)}.json"
        if not path.is_file():
            raise FileNotFoundError(identifier)
        value = self.model.model_validate_json(path.read_text(encoding="utf-8"))
        path.unlink()
        return value

    def list(self) -> list[ProductModel]:
        return [self.model.model_validate_json(item.read_text(encoding="utf-8")) for item in sorted(self.root.glob("*.json"))]


class ProductResources:
    def __init__(
        self,
        *,
        drafts: Path,
        connections: Path,
        submissions: Path | None = None,
    ) -> None:
        self.drafts = JsonProductStore(drafts, EvaluationDraft)
        self.connections = JsonProductStore(connections, SystemConnection)
        self.submissions = JsonProductStore(
            submissions or drafts.parent / "evaluation-submissions",
            EvaluationSubmission,
        )
        self.profiles = SystemProfileRegistry()
        self._admission_lock = drafts.parent / ".evaluation.lock"

    def mutation(self) -> AbstractContextManager[None]:
        """Serialize product configuration and admission across a shared home."""
        return exclusive_writer(self._admission_lock)

    def save_draft(self, draft: EvaluationDraft) -> EvaluationDraft:
        with self.mutation():
            try:
                previous = self.get_draft(draft.draft_id)
            except FileNotFoundError:
                previous = None
            candidate = draft.model_copy(
                update={
                    "created_at": (
                        previous.created_at if previous is not None else draft.created_at
                    ),
                    "updated_at": datetime.now(UTC),
                }
            )
            if self.find_submission(draft.draft_id) is not None:
                if previous is None or (
                    previous.model_dump(exclude={"updated_at"})
                    != candidate.model_dump(exclude={"updated_at"})
                ):
                    raise ValueError(
                        "evaluation draft is already finalized; create a new draft to rerun"
                    )
                return previous
            return self.drafts.save(candidate, candidate.draft_id)  # type: ignore[return-value]

    def get_draft(self, draft_id: str) -> EvaluationDraft:
        draft = self.drafts.get(draft_id)
        if not isinstance(draft, EvaluationDraft) or draft.draft_id != draft_id:
            raise ValueError("stored draft ID does not match its key")
        return draft

    def draft_view(self, draft: EvaluationDraft) -> dict[str, Any]:
        return {
            **draft.model_dump(mode="json"),
            "draft_digest": artifact_digest(draft),
            "finalized": self.find_submission(draft.draft_id) is not None,
        }

    def get_submission(self, draft_id: str) -> EvaluationSubmission:
        submission = self.submissions.get(draft_id)
        if (
            not isinstance(submission, EvaluationSubmission)
            or submission.submission_id != draft_id
            or submission.draft_id != draft_id
        ):
            raise ValueError("stored evaluation submission does not match its draft")
        return submission

    def find_submission(self, draft_id: str) -> EvaluationSubmission | None:
        try:
            return self.get_submission(draft_id)
        except FileNotFoundError:
            return None

    def create_submission(
        self,
        submission: EvaluationSubmission,
    ) -> EvaluationSubmission:
        """Create the immutable draft mapping, accepting only exact retries."""

        with self.mutation():
            existing = self.find_submission(submission.draft_id)
            if existing is None:
                self.submissions.save(submission, submission.draft_id)
            elif existing != submission:
                raise ValueError("evaluation draft already has a different submission")
            return submission

    def save_connection(self, connection: SystemConnection) -> SystemConnection:
        with self.mutation():
            candidate = self.validate_connection_candidate(connection)
            try:
                previous = self.get_connection(candidate.key)
            except FileNotFoundError:
                previous = None
            if previous and previous.system_id != candidate.system_id:
                raise ValueError("connection belongs to a different system")
            if previous is not None and (
                previous.configuration_digest() == candidate.configuration_digest()
            ):
                # A normal edit form does not carry operational observations.
                # Preserve a current result unless the caller supplied a new,
                # digest-bound result through ``with_readiness``.
                candidate = candidate.model_copy(
                    update={
                        "connection_test_status": previous.connection_test_status,
                        "last_connection_tested_at": previous.last_connection_tested_at,
                        "connection_test_config_digest": previous.connection_test_config_digest,
                        "connection_test_effective_endpoint_digest": (
                            previous.connection_test_effective_endpoint_digest
                        ),
                        "worker_test_status": previous.worker_test_status,
                        "generation_model_test_status": previous.generation_model_test_status,
                        "embedding_model_test_status": previous.embedding_model_test_status,
                        "connection_test_messages": previous.connection_test_messages,
                    }
                )
            else:
                candidate = candidate.model_copy(
                    update={
                        "connection_test_status": "not_tested",
                        "last_connection_tested_at": None,
                        "connection_test_config_digest": None,
                        "connection_test_effective_endpoint_digest": None,
                        "worker_test_status": ConnectionComponentStatus.NOT_TESTED,
                        "generation_model_test_status": ConnectionComponentStatus.NOT_TESTED,
                        "embedding_model_test_status": ConnectionComponentStatus.NOT_TESTED,
                        "connection_test_messages": {},
                    }
                )
            return self.connections.save(
                candidate.model_copy(update={"updated_at": datetime.now(UTC)}),
                candidate.key,
            )  # type: ignore[return-value]

    def record_connection_readiness(
        self,
        connection: SystemConnection,
        readiness: SystemConnectionReadiness,
    ) -> SystemConnection:
        """Persist only a server-produced result for the exact configuration."""

        with self.mutation():
            candidate = self.validate_connection_candidate(connection)
            try:
                current = self.get_connection(candidate.key)
            except FileNotFoundError as exc:
                raise ValueError(
                    "system connection changed or was deleted during readiness test"
                ) from exc
            if current.configuration_digest() != candidate.configuration_digest():
                raise ValueError(
                    "system connection changed or was deleted during readiness test"
                )
            # Use the latest equivalent record so a display-name-only edit made
            # during a long probe cannot be overwritten by the old snapshot.
            tested = current.with_readiness(readiness).model_copy(
                update={"updated_at": datetime.now(UTC)}
            )
            return self.connections.save(tested, tested.key)  # type: ignore[return-value]

    def validate_connection_candidate(
        self,
        connection: SystemConnection,
    ) -> SystemConnection:
        """Validate a System candidate without modifying editable state."""

        profile = self.profiles.get(
            connection.profile_id,
            connection.profile_version,
        )
        if connection.system_id != profile.system_id:
            raise ValueError("system connection does not match selected profile")
        if connection.connection_id and any(
            connection.key.casefold() == item.system_id.casefold()
            for item in self.profiles.list()
        ):
            raise ValueError("named connection cannot shadow a standard system ID")
        profile.validate_mode(connection.connection_mode, connection.execution_provider)
        if (profile.model_binding == "worker_managed") != (connection.logical_endpoint_ref == "worker.managed"):
            raise ValueError("model endpoint does not match the selected profile")
        executable = Path(connection.python_executable)
        if (
            not executable.is_absolute()
            or "python" not in executable.name.casefold()
        ):
            raise ValueError(
                "python_executable must be an absolute Python interpreter path"
            )
        unknown_environment = sorted(
            set(connection.non_secret_environment).difference(
                SAFE_ENVIRONMENT_KEYS
            )
        )
        if unknown_environment:
            raise ValueError(
                "unsupported non-secret environment key(s): "
                + ", ".join(unknown_environment)
            )
        unknown_secrets = sorted(
            set(connection.secret_bindings).difference(
                profile.all_credential_keys
            )
        )
        if unknown_secrets:
            raise ValueError(
                "unsupported secret environment key(s): "
                + ", ".join(unknown_secrets)
            )
        overlap = sorted(
            set(connection.non_secret_environment).intersection(
                connection.secret_bindings
            )
        )
        if overlap:
            raise ValueError(
                "environment keys cannot be both secret and non-secret: "
                + ", ".join(overlap)
            )
        _require_server_owned_route(connection.adapter_overrides)
        require_no_public_corpus_selector(connection.adapter_overrides)
        effective_query_settings(connection, profile)
        return connection

    def get_connection(self, system_id: str) -> SystemConnection:
        connection = self.connections.get(system_id)
        if not isinstance(connection, SystemConnection) or connection.key != system_id:
            raise ValueError("stored connection ID does not match its key")
        return connection

    def delete_connection(self, system_id: str) -> SystemConnection:
        """Remove one editable connection without changing immutable experiments."""
        with self.mutation():
            self.get_connection(system_id)
            return self.connections.delete(system_id)  # type: ignore[return-value]
