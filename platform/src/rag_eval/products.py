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
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.contracts.benchmark import benchmark_case_selection_id
from rag_eval.contracts.run import ExperimentSpec, RuntimeModelSelection
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.runtime_admission import require_no_public_corpus_selector
from rag_eval.storage.atomic import atomic_write_json
from rag_eval.storage.ids import safe_id


class ProductModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProductMode(StrEnum):
    BASIC = "basic"
    ADVANCED = "advanced"


LIGHTRAG_DEFAULT_PROFILE_VERSION = "1.0.2"
LIGHTRAG_CONCISE_RESPONSE_TYPE = (
    "A direct short answer: one value or phrase, or at most two concise sentences"
)
LIGHTRAG_CONCISE_USER_PROMPT = (
    "When a short label, value, or phrase fully answers the question, output only "
    "that answer. Otherwise answer directly in at most one or two concise sentences, "
    "using only facts supported by the provided context. Do not restate the question "
    "or add introductions, background, speculation, headings, bullet lists, a "
    "references section, or unrelated details."
)

# Product System connections are launch recipes for trusted Standard Profiles,
# not an arbitrary process-environment editor.  Physical hosts are resolved
# from ``logical_endpoint_ref`` and credentials use the separate secret store.
PRODUCT_NON_SECRET_ENVIRONMENT_KEYS = frozenset(
    {
        "EMBEDDING_BINDING",
        "EMBEDDING_MODEL",
        "LLM_BINDING",
        "LLM_MODEL",
        "QUERY_LLM_BINDING",
        "QUERY_LLM_MODEL",
        "RAG_EVAL_SEED",
    }
)
PRODUCT_SECRET_ENVIRONMENT_KEYS = frozenset(
    {
        "EMBEDDING_BINDING_API_KEY",
        "LIGHTRAG_API_KEY",
        "LLM_BINDING_API_KEY",
        "QUERY_LLM_BINDING_API_KEY",
    }
)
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
    }
)


class SystemProfile(ProductModel):
    """An immutable, versioned set of fully declarative product defaults."""

    profile_id: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    profile_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    display_name: str = Field(min_length=1)
    system_id: str = Field(min_length=1)
    adapter_id: str = Field(min_length=1)
    adapter_factory: str = Field(pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
    defaults: dict[str, dict[str, Any]]
    default_logical_endpoint: str = "ollama.local"
    docker_image: str | None = None
    query_modes: tuple[str, ...] = Field(min_length=1)
    query_timeout_min_seconds: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_defaults(self) -> SystemProfile:
        if set(self.defaults) != {"adapter_config", "query_config", "metric_config"}:
            raise ValueError("profile defaults must contain adapter_config, query_config, metric_config")
        return self


def builtin_profiles() -> tuple[SystemProfile, ...]:
    """Stable profile versions. Changing defaults requires a new version entry."""
    common_metrics = {"k_values": [1, 3, 5]}
    return (
        SystemProfile(
            profile_id="lightrag",
            profile_version="1.0.0",
            display_name="LightRAG",
            system_id="lightrag",
            adapter_id="lightrag",
            adapter_factory="rag_eval_lightrag_adapter.adapter:create_worker_definition",
            defaults={
                "adapter_config": {
                    "profile": "legacy",
                    "query_mode": "naive",
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "model": {"llm_binding": "ollama", "embedding_binding": "ollama"},
                    "generation": {},
                },
                "query_config": {
                    "generate_answer": True,
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "generation_options": {},
                },
                "metric_config": common_metrics,
            },
            docker_image="rag-eval-adapter-lightrag:0.1.0",
            query_modes=("naive", "local", "global", "hybrid", "mix"),
            query_timeout_min_seconds=30,
        ),
        # Retain 1.0.0 for already-saved connections and drafts.  New Basic
        # configurations bind model identities through this immutable profile
        # rather than allowing an upstream LightRAG default to leak in.
        SystemProfile(
            profile_id="lightrag",
            profile_version="1.0.1",
            display_name="LightRAG",
            system_id="lightrag",
            adapter_id="lightrag",
            adapter_factory="rag_eval_lightrag_adapter.adapter:create_worker_definition",
            defaults={
                "adapter_config": {
                    "profile": "legacy",
                    "query_mode": "naive",
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "model": {
                        "llm_binding": "ollama",
                        "embedding_binding": "ollama",
                        "llm_model": "qwen3:4b-instruct",
                        "embedding_model": "bge-m3:latest",
                    },
                    "generation": {},
                },
                "query_config": {
                    "generate_answer": True,
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "generation_options": {},
                },
                "metric_config": common_metrics,
            },
            docker_image="rag-eval-adapter-lightrag:0.1.0",
            query_modes=("naive", "local", "global", "hybrid", "mix"),
            query_timeout_min_seconds=30,
        ),
        # Keep 1.0.1 immutable for existing experiments.  The new profile
        # freezes answer brevity in the ExperimentSpec instead of inheriting
        # LightRAG's upstream "Multiple Paragraphs" response default.
        SystemProfile(
            profile_id="lightrag",
            profile_version=LIGHTRAG_DEFAULT_PROFILE_VERSION,
            display_name="LightRAG",
            system_id="lightrag",
            adapter_id="lightrag",
            adapter_factory="rag_eval_lightrag_adapter.adapter:create_worker_definition",
            defaults={
                "adapter_config": {
                    "profile": "legacy",
                    "query_mode": "naive",
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "model": {
                        "llm_binding": "ollama",
                        "embedding_binding": "ollama",
                        "llm_model": "qwen3:4b-instruct",
                        "embedding_model": "bge-m3:latest",
                    },
                    "generation": {
                        "user_prompt": LIGHTRAG_CONCISE_USER_PROMPT,
                        "response_type": LIGHTRAG_CONCISE_RESPONSE_TYPE,
                    },
                },
                "query_config": {
                    "generate_answer": True,
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "generation_options": {},
                },
                "metric_config": common_metrics,
            },
            docker_image="rag-eval-adapter-lightrag:0.1.0",
            query_modes=("naive", "local", "global", "hybrid", "mix"),
            query_timeout_min_seconds=30,
        ),
        SystemProfile(
            profile_id="rag-anything",
            profile_version="1.0.0",
            display_name="RAG-Anything",
            system_id="rag-anything",
            adapter_id="rag-anything",
            adapter_factory="rag_eval_rag_anything_adapter.adapter:create_worker_definition",
            defaults={
                "adapter_config": {
                    "parser": "mineru",
                    "parse_method": "txt",
                    "query_mode": "mix",
                    "chunk_top_k": 20,
                    "max_context_tokens": 12000,
                    "model": {
                        "binding": "ollama",
                        "llm_model": "qwen3:4b-instruct",
                        "embedding_model": "bge-m3:latest",
                    },
                    "generation": {},
                },
                "query_config": {
                    "generate_answer": True,
                    "retrieval_candidate_k": 20,
                    "final_context_k": 5,
                    "max_context_tokens": 12000,
                    "generation_options": {},
                },
                "metric_config": common_metrics,
            },
            docker_image="rag-eval-adapter-rag-anything:0.1.0",
            query_modes=("naive", "mix"),
        ),
        # The product dataset authoring path is UTF-8 text/Markdown only in
        # this release.  Keep the historical multimedia-capable profile, and
        # add a separate text-safe version instead of silently changing it.
        SystemProfile(
            profile_id="rag-anything",
            profile_version="1.0.1",
            display_name="RAG-Anything",
            system_id="rag-anything",
            adapter_id="rag-anything",
            adapter_factory="rag_eval_rag_anything_adapter.adapter:create_worker_definition",
            defaults={
                "adapter_config": {
                    "parser": "mineru",
                    "parse_method": "txt",
                    "query_mode": "naive",
                    "chunking": {
                        "chunk_token_size": 120,
                        "chunk_overlap_token_size": 20,
                    },
                    "top_k": 3,
                    "chunk_top_k": 1,
                    "max_context_tokens": 2000,
                    "enable_image_processing": False,
                    "enable_table_processing": False,
                    "enable_equation_processing": False,
                    "model": {
                        "binding": "ollama",
                        "llm_model": "qwen3:4b-instruct",
                        "embedding_model": "bge-m3:latest",
                    },
                    "generation": {},
                },
                "query_config": {
                    "generate_answer": True,
                    "retrieval_candidate_k": 3,
                    "final_context_k": 1,
                    "max_context_tokens": 2000,
                    "generation_options": {},
                },
                "metric_config": common_metrics,
            },
            docker_image="rag-eval-adapter-rag-anything:0.1.0",
            query_modes=("naive", "mix"),
        ),
    )


class SystemProfileRegistry:
    def __init__(self) -> None:
        self._profiles = {(item.profile_id, item.profile_version): item for item in builtin_profiles()}

    def list(self) -> list[SystemProfile]:
        # New configuration surfaces may safely use the first version for a
        # profile, while saved connections remain pinned to their exact
        # immutable version.
        return list(
            sorted(
                self._profiles.values(),
                key=lambda item: (
                    item.display_name.casefold(),
                    tuple(-part for part in _semantic_version(item.profile_version)),
                ),
            )
        )

    def get(self, profile_id: str, profile_version: str) -> SystemProfile:
        try:
            return self._profiles[(profile_id, profile_version)]
        except KeyError as exc:
            raise FileNotFoundError(f"unknown system profile {profile_id}@{profile_version}") from exc

    def latest(self, profile_id: str) -> SystemProfile:
        candidates = [
            item for item in self._profiles.values() if item.profile_id == profile_id
        ]
        if not candidates:
            raise FileNotFoundError(f"unknown system profile {profile_id}")
        return max(
            candidates,
            key=lambda item: _semantic_version(item.profile_version),
        )

    def is_latest(self, profile_id: str, profile_version: str) -> bool:
        return self.latest(profile_id).profile_version == profile_version


def _semantic_version(value: str) -> tuple[int, int, int]:
    major, minor, patch = value.split(".")
    return int(major), int(minor), int(patch)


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
            if self.system_id != "lightrag" or self.profile_id != "lightrag":
                raise ValueError("direct service mode is supported only for LightRAG")
            if self.execution_provider != "local":
                raise ValueError(
                    "direct LightRAG service mode requires the local Worker provider"
                )
            if self.service_url is None:
                raise ValueError("direct LightRAG service URL is required")
            self.service_url = normalize_direct_service_url(self.service_url)
        elif self.service_url is not None:
            raise ValueError("managed Worker mode must not set a direct service URL")
        return self

    @property
    def provenance_capability(self) -> Literal["canonical", "answer_only"]:
        return "answer_only" if self.connection_mode == "direct_service" else "canonical"

    def configuration_digest(self) -> str:
        """Identity of all launch-affecting editable connection fields."""

        payload = {
            "system_id": self.system_id,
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
        raise ValueError("direct LightRAG service URL must be absolute HTTP(S)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("direct LightRAG service URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("direct LightRAG service URL must not contain query or fragment")
    try:
        _ = parsed.port  # urlsplit defers range validation until this property is read.
    except ValueError as exc:
        raise ValueError("direct LightRAG service URL has an invalid port") from exc
    if parsed.path not in {"", "/"}:
        raise ValueError("direct LightRAG service URL must not contain a path")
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


class EvaluationSubmission(ProductModel):
    """Durable, idempotent result of finalizing one editable draft.

    The frozen Experiment is stored with the mapping so a retry never
    re-canonicalizes a draft against newer System/LLM configuration.  A new
    run request must therefore start from a new draft/submission identity.
    """

    schema_version: Literal["1.0"] = "1.0"
    submission_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    draft_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    draft_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    experiment: ExperimentSpec
    queue_requested: bool
    job_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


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


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = json.loads(json.dumps(base))
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def canonical_experiment(
    draft: EvaluationDraft,
    connection: SystemConnection,
    profile: SystemProfile,
    *,
    case_ids: list[str],
    system_config_digest: str | None = None,
    scorer_digest: str | None = None,
) -> ExperimentSpec:
    if draft.profile_id != connection.profile_id or draft.profile_version != connection.profile_version:
        raise ValueError("evaluation draft and system connection profile versions differ")
    if connection.system_id != profile.system_id or connection.profile_id != profile.profile_id:
        raise ValueError("system connection does not match selected profile")
    if draft.formal:
        raise ValueError("formal experiments must be created in Advanced with frozen research artifacts")
    adapter = deep_merge(profile.defaults["adapter_config"], connection.adapter_overrides)
    adapter = deep_merge(adapter, draft.adapter_overrides)
    adapter["connection_mode"] = connection.connection_mode
    if connection.connection_mode == "direct_service":
        if draft.runtime_model_selection is not None:
            raise ValueError(
                "direct LightRAG service mode cannot claim Platform-owned runtime models"
            )
        # The external service owns its index and model configuration. Remove
        # profile model defaults so the frozen Experiment cannot imply that
        # Platform launched or verified those models.
        adapter.pop("model", None)
        adapter["service_url"] = connection.service_url
    require_no_public_corpus_selector(adapter)
    query = deep_merge(profile.defaults["query_config"], connection.query_overrides)
    query = deep_merge(query, draft.query_overrides)
    metrics = deep_merge(profile.defaults["metric_config"], connection.metric_overrides)
    metrics = deep_merge(metrics, draft.metric_overrides)
    if draft.runtime_model_selection is not None:
        adapter = _apply_runtime_model_selection(
            adapter,
            adapter_id=profile.adapter_id,
            selection=draft.runtime_model_selection,
        )
    if connection.connection_mode == "managed_worker":
        _require_explicit_model_identities(adapter)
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


def _apply_runtime_model_selection(
    adapter_config: dict[str, Any],
    *,
    adapter_id: str,
    selection: RuntimeModelSelection,
) -> dict[str, Any]:
    """Compile provider-aware choices without persisting physical endpoints."""

    result = json.loads(json.dumps(adapter_config))
    model = dict(result.get("model") or {})
    generation_binding = (
        "ollama"
        if selection.generation.provider_kind == "ollama"
        else "openai"
    )
    embedding_binding = (
        "ollama"
        if selection.embedding.provider_kind == "ollama"
        else "openai"
    )
    if adapter_id == "lightrag":
        model.update(
            {
                "llm_binding": generation_binding,
                "llm_model": selection.generation.model,
                "query_llm_binding": generation_binding,
                "query_llm_model": selection.generation.model,
                "embedding_binding": embedding_binding,
                "embedding_model": selection.embedding.model,
            }
        )
    elif adapter_id == "rag-anything":
        if (
            selection.generation.provider_kind != "ollama"
            or selection.embedding.provider_kind != "ollama"
            or selection.generation.provider_id != selection.embedding.provider_id
        ):
            raise ValueError(
                "RAG-Anything requires generation and embedding from one Ollama provider"
            )
        model.update(
            {
                "binding": "ollama",
                "llm_model": selection.generation.model,
                "embedding_model": selection.embedding.model,
            }
        )
    else:
        raise ValueError(
            f"runtime model selection is unsupported for adapter {adapter_id!r}"
        )
    # Hosts and credentials stay out of ExperimentSpec.  SystemResolver adds
    # them only to the launch environment after verifying provider digests.
    result["model"] = model
    return result


def _require_explicit_model_identities(adapter_config: dict[str, Any]) -> None:
    """Reject product drafts that would otherwise use an upstream model default."""
    model = adapter_config.get("model")
    if not isinstance(model, dict):
        raise ValueError("generation model and embedding model are required")
    missing = [
        label
        for key, label in (("llm_model", "generation model"), ("embedding_model", "embedding model"))
        if not isinstance(model.get(key), str) or not model[key].strip()
    ]
    if missing:
        raise ValueError(f"missing required {', '.join(missing)}")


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
        self._connection_lock = threading.RLock()
        self._submission_lock = threading.RLock()

    def save_draft(self, draft: EvaluationDraft) -> EvaluationDraft:
        with self._submission_lock:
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
            try:
                self.get_submission(draft.draft_id)
            except FileNotFoundError:
                submission_exists = False
            else:
                submission_exists = True
            if submission_exists:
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
        return self.drafts.get(draft_id)  # type: ignore[return-value]

    @contextmanager
    def submission_transaction(self):
        """Serialize finalize/retry materialization in this Platform process."""

        with self._submission_lock:
            yield

    def get_submission(self, draft_id: str) -> EvaluationSubmission:
        return self.submissions.get(draft_id)  # type: ignore[return-value]

    def create_submission(
        self,
        submission: EvaluationSubmission,
    ) -> EvaluationSubmission:
        """Create the immutable draft mapping, accepting only exact retries."""

        try:
            existing = self.get_submission(submission.draft_id)
        except FileNotFoundError:
            return self.submissions.save(  # type: ignore[return-value]
                submission,
                submission.draft_id,
            )
        if existing != submission:
            raise ValueError("evaluation draft already has a different submission")
        return existing

    def save_connection(self, connection: SystemConnection) -> SystemConnection:
        with self._connection_lock:
            candidate = self.validate_connection_candidate(connection)
            try:
                previous = self.get_connection(candidate.system_id)
            except FileNotFoundError:
                previous = None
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
                candidate.system_id,
            )  # type: ignore[return-value]

    def record_connection_readiness(
        self,
        connection: SystemConnection,
        readiness: SystemConnectionReadiness,
    ) -> SystemConnection:
        """Persist only a server-produced result for the exact configuration."""

        with self._connection_lock:
            candidate = self.validate_connection_candidate(connection)
            try:
                current = self.get_connection(candidate.system_id)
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
            return self.connections.save(tested, tested.system_id)  # type: ignore[return-value]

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
                PRODUCT_NON_SECRET_ENVIRONMENT_KEYS
            )
        )
        if unknown_environment:
            raise ValueError(
                "unsupported non-secret environment key(s): "
                + ", ".join(unknown_environment)
            )
        unknown_secrets = sorted(
            set(connection.secret_bindings).difference(
                PRODUCT_SECRET_ENVIRONMENT_KEYS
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
        forbidden_route_keys = sorted(
            _nested_keys(connection.adapter_overrides).intersection(
                _FORBIDDEN_ADAPTER_ROUTE_KEYS
            )
        )
        if forbidden_route_keys:
            raise ValueError(
                "physical endpoints and credentials are server-owned; "
                "unsupported adapter override key(s): "
                + ", ".join(forbidden_route_keys)
            )
        require_no_public_corpus_selector(connection.adapter_overrides)
        return connection

    def get_connection(self, system_id: str) -> SystemConnection:
        return self.connections.get(system_id)  # type: ignore[return-value]

    def delete_connection(self, system_id: str) -> SystemConnection:
        """Remove exactly one configured product system.

        A system ID is the product identity (not the execution provider), so
        switching between Local and Docker replaces this one record rather
        than creating a second provider-specific system.  Deletion is exposed
        explicitly by the product API; immutable runs and datasets are not
        touched.
        """

        with self._connection_lock:
            return self.connections.delete(system_id)  # type: ignore[return-value]
