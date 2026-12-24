"""Versioned, local LLM provider and stage-binding configuration.

This module belongs to the editable product layer.  It deliberately does not
change the Evaluation Core, Worker adapters, scorer, or metric contracts.
Provider configuration is server-owned; API keys are represented only by
secret references and are never serialized in a response or configuration
digest.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.contracts.run import (
    RuntimeModelBinding,
    RuntimeModelSelection,
)
from rag_eval.execution_provider import runtime_service_endpoint
from rag_eval.storage.atomic import atomic_write_json
from rag_eval.storage.ids import safe_id

if TYPE_CHECKING:
    from rag_eval.authoring.providers import StructuredProposalProvider


LLM_CONFIG_SCHEMA_VERSION = "1.0"


class LLMConfigurationConflict(RuntimeError):
    """A full-table edit was based on a superseded configuration revision."""

    def __init__(self, *, expected: str, current: str) -> None:
        super().__init__(
            f"LLM configuration changed since it was loaded "
            f"(base {expected!r}, current {current!r}); reload before saving"
        )
        self.expected_revision_id = expected
        self.current_revision_id = current


_ConfigurationUpdate = TypeVar("_ConfigurationUpdate")


class LLMModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LLMProviderKind(StrEnum):
    OLLAMA = "ollama"
    OPENAI_COMPATIBLE = "openai_compatible"


class LLMHealthStatus(StrEnum):
    NOT_CHECKED = "not_checked"
    HEALTHY = "healthy"
    UNREACHABLE = "unreachable"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID = "invalid"


class LLMLatencyStatus(StrEnum):
    """Operational result of the independent provider latency probe."""

    NOT_CHECKED = "not_checked"
    MEASURED = "measured"
    UNREACHABLE = "unreachable"
    INVALID = "invalid"


class LLMStage(StrEnum):
    TARGET_DISCOVERY = "target_discovery"
    QUESTION_GENERATION = "question_generation"
    ANSWER_EVIDENCE = "answer_evidence"
    REVIEW_ASSIST = "review_assist"
    CALIBRATION = "calibration"
    RUNTIME_GENERATION = "runtime_generation"
    RUNTIME_EMBEDDING = "runtime_embedding"


STAGE_ORDER: tuple[LLMStage, ...] = (
    LLMStage.TARGET_DISCOVERY,
    LLMStage.QUESTION_GENERATION,
    LLMStage.ANSWER_EVIDENCE,
    LLMStage.REVIEW_ASSIST,
    LLMStage.CALIBRATION,
    LLMStage.RUNTIME_GENERATION,
    LLMStage.RUNTIME_EMBEDDING,
)


class LLMProviderConfig(LLMModel):
    provider_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,63}$")
    display_name: str = Field(min_length=1, max_length=120)
    kind: LLMProviderKind
    endpoint: str = Field(min_length=1, max_length=500)
    # A provider may be saved before its model catalogue is detected.  Stage
    # bindings remain fail-closed and cannot use such a provider until a model
    # is selected from that catalogue.
    model: str = Field(default="", max_length=200)
    embedding_model: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    # Internal-only reference. API projections omit this field entirely.
    api_key_ref: str | None = None
    health_status: LLMHealthStatus = LLMHealthStatus.NOT_CHECKED
    available_models: list[str] = Field(default_factory=list)
    available_chat_models: list[str] = Field(default_factory=list)
    available_embedding_models: list[str] = Field(default_factory=list)
    health_message: str | None = None
    last_checked_at: datetime | None = None
    # Health observations are meaningful only for the exact provider
    # transport and secret binding that was checked.
    health_config_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    # Latency is deliberately separate from model-catalogue health.  A
    # provider can respond quickly while its selected model is unavailable,
    # and a catalogue detection must not be mistaken for a timing result.
    latency_status: LLMLatencyStatus = LLMLatencyStatus.NOT_CHECKED
    latency_ms: int | None = Field(default=None, ge=0)
    last_latency_checked_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_endpoint(self) -> LLMProviderConfig:
        parsed = urlsplit(self.endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("endpoint must be an absolute http(s) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                "endpoint credentials are forbidden; configure an API key secret instead"
            )
        if any(char.isspace() for char in self.endpoint):
            raise ValueError("endpoint cannot contain whitespace")
        return self


class LLMStageBinding(LLMModel):
    stage: LLMStage
    provider_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,63}$")
    model: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    fallback_provider_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{1,63}$")


class LLMConfigRevision(LLMModel):
    schema_version: str = LLM_CONFIG_SCHEMA_VERSION
    revision_id: str = Field(pattern=r"^llm-config-[a-z0-9-]+$")
    config_version: int = Field(ge=1)
    created_at: datetime
    actor: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=500)
    parent_revision_id: str | None = None
    config_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    providers: list[LLMProviderConfig] = Field(default_factory=list)
    bindings: list[LLMStageBinding] = Field(default_factory=list)


class SecretStoreLike(Protocol):
    def get(self, reference: str) -> str: ...


@dataclass(frozen=True, slots=True)
class ResolvedRuntimeModelEnvironment:
    """Launch-only environment plus secret-free routing identity."""

    environment: dict[str, str]
    identity: dict[str, object]


def logical_provider_endpoint_ref(provider_id: str) -> str:
    return f"llm-provider.{provider_id}"


def runtime_provider_config_digest(provider: LLMProviderConfig) -> str:
    """Bind a runtime route to its physical transport without exposing it."""

    secret_reference_digest = (
        hashlib.sha256(provider.api_key_ref.encode("utf-8")).hexdigest()
        if provider.api_key_ref
        else None
    )
    payload = {
        "provider_id": provider.provider_id,
        "kind": provider.kind.value,
        "endpoint": provider.endpoint,
        "enabled": provider.enabled,
        "secret_reference_digest": secret_reference_digest,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def provider_health_config_digest(
    provider: LLMProviderConfig,
    bindings: list[LLMStageBinding],
) -> str:
    """Identity of the endpoint and every selected model checked together."""

    payload = {
        "runtime_provider_config_digest": runtime_provider_config_digest(provider),
        "selected_models": [
            {
                "stage": binding.stage.value,
                "model": binding.model
                or (
                    provider.embedding_model
                    if binding.stage == LLMStage.RUNTIME_EMBEDDING
                    else provider.model
                ),
                "enabled": binding.enabled,
            }
            for binding in sorted(bindings, key=lambda item: item.stage.value)
            if binding.provider_id == provider.provider_id
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _base_endpoint(endpoint: str) -> str:
    value = endpoint.rstrip("/")
    for suffix in ("/api/generate", "/api/chat", "/api/tags", "/api/version"):
        if value.endswith(suffix):
            return value[: -len(suffix)]
    return value


def _ollama_generate_endpoint(endpoint: str) -> str:
    value = endpoint.rstrip("/")
    if value.endswith("/api/generate"):
        return value
    return f"{value}/api/generate"


def _models_endpoint(provider: LLMProviderConfig) -> str:
    endpoint = provider.endpoint.rstrip("/")
    if provider.kind == LLMProviderKind.OLLAMA:
        return f"{_base_endpoint(endpoint)}/api/tags"
    if endpoint.endswith("/chat/completions"):
        return endpoint[: -len("/chat/completions")] + "/models"
    if endpoint.endswith("/completions"):
        return endpoint[: -len("/completions")] + "/models"
    if endpoint.endswith("/models"):
        return endpoint
    return endpoint + "/models"


def _probe_capability(
    endpoint: str,
    *,
    headers: dict[str, str],
    body: dict[str, str],
    remaining: float,
) -> dict[str, Any]:
    """Optional provider metadata is unknown when a probe fails."""
    try:
        response = httpx.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=max(0.05, min(2.0, remaining)),
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _ollama_model_catalogues(
    provider: LLMProviderConfig,
    raw_models: list[object],
    *,
    headers: dict[str, str],
    capability_timeout_seconds: float = 8.0,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Classify Ollama models, querying /api/show under one shared deadline.

    Older ``/api/tags`` responses omit capabilities.  Unknown models remain
    usable as generation candidates for backwards compatibility, but are never
    offered as embeddings unless Ollama explicitly advertises that capability.
    """

    names = [
        str(item.get("name"))
        for item in raw_models
        if isinstance(item, dict) and item.get("name")
    ]
    capabilities_by_model: dict[str, set[str]] = {}
    unknown: list[str] = []
    deadline = time.monotonic() + capability_timeout_seconds
    show_endpoint = f"{_base_endpoint(provider.endpoint)}/api/show"
    for item in raw_models:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        raw_capabilities = item.get("capabilities")
        if not isinstance(raw_capabilities, list):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                unknown.append(name)
                continue
            payload = _probe_capability(
                show_endpoint, headers=headers, body={"model": name}, remaining=remaining
            )
            raw_capabilities = payload.get("capabilities")
        if not isinstance(raw_capabilities, list):
            unknown.append(name)
            continue
        capabilities_by_model[name] = {
            value.casefold()
            for value in raw_capabilities
            if isinstance(value, str)
        }

    chat_capabilities = {"completion", "chat", "tools"}
    embedding_capabilities = {"embedding", "embed"}
    # Compatibility fallback is safe only when the entire catalogue lacks
    # capability metadata.  Once any model supplies typed capabilities, an
    # untyped neighbour must not silently cross into the generation catalogue.
    allow_unknown_generation = not capabilities_by_model
    chat_models = [
        name
        for name in names
        if (
            allow_unknown_generation
            and name in unknown
        )
        or not capabilities_by_model.get(name, set()).isdisjoint(chat_capabilities)
    ]
    embedding_models = [
        name
        for name in names
        if not capabilities_by_model.get(name, set()).isdisjoint(
            embedding_capabilities
        )
    ]
    return names, chat_models, embedding_models, unknown


def _openai_compatible_model_catalogues(
    provider: LLMProviderConfig,
    models: list[str],
    bindings: list[LLMStageBinding],
    *,
    headers: dict[str, str],
    capability_timeout_seconds: float = 8.0,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Classify an untyped OpenAI-compatible ``/models`` response safely.

    The protocol does not standardize model modality metadata.  Generation
    retains its broad compatibility behaviour, while embeddings are exposed
    only for explicitly selected/configured candidates that pass a bounded
    ``/embeddings`` capability probe.  This prevents every chat-only model in
    an untyped catalogue from being silently offered as an embedding model.
    """

    explicit_embedding_models = {
        model
        for model in (
            provider.embedding_model,
            *(
                (
                    binding.model
                    or provider.embedding_model
                    or provider.model
                )
                for binding in bindings
                if binding.enabled
                and binding.provider_id == provider.provider_id
                and binding.stage == LLMStage.RUNTIME_EMBEDDING
            ),
        )
        if isinstance(model, str) and model in models
    }
    verified: list[str] = []
    deadline = time.monotonic() + capability_timeout_seconds
    endpoint = provider.endpoint.rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/embeddings", "/models"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[: -len(suffix)]
            break
    embedding_endpoint = endpoint + "/embeddings"
    # One runtime embedding binding plus the provider-level compatibility
    # field normally yields one candidate; the hard cap keeps a malformed
    # configuration from turning a health check into an unbounded workload.
    for model in sorted(explicit_embedding_models)[:4]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        payload = _probe_capability(
            embedding_endpoint,
            headers=headers,
            body={"model": model, "input": "capability probe"},
            remaining=remaining,
        )
        data = payload.get("data")
        row = data[0] if isinstance(data, list) and data else None
        if (
            isinstance(row, dict)
            and isinstance(row.get("embedding"), list)
            and row["embedding"]
        ):
            verified.append(model)
    unknown = [model for model in models if model not in verified]
    return models, list(models), verified, unknown


def _latency_endpoint(provider: LLMProviderConfig) -> str:
    """Return the smallest portable request that proves the service responds.

    Ollama exposes a dedicated version endpoint, so measuring it never also
    downloads a model catalogue.  OpenAI-compatible providers have no common
    health endpoint; ``/models`` is the light authenticated endpoint that is
    broadly supported.  Its response is intentionally discarded here.
    """

    if provider.kind == LLMProviderKind.OLLAMA:
        return f"{_base_endpoint(provider.endpoint)}/api/version"
    return _models_endpoint(provider)


def _config_payload(providers: list[LLMProviderConfig], bindings: list[LLMStageBinding]) -> dict[str, Any]:
    # Operational health fields and secret references are intentionally absent:
    # a connection check must not change the identity of a configuration.
    return {
        "providers": [
            {
                "provider_id": item.provider_id,
                "display_name": item.display_name,
                "kind": item.kind.value,
                "endpoint": item.endpoint,
                "model": item.model,
                "embedding_model": item.embedding_model,
                "enabled": item.enabled,
                "api_key_configured": bool(item.api_key_ref),
                "api_key_binding_digest": (
                    hashlib.sha256(item.api_key_ref.encode("utf-8")).hexdigest()
                    if item.api_key_ref
                    else None
                ),
            }
            for item in sorted(providers, key=lambda value: value.provider_id)
        ],
        "bindings": [
            {
                "stage": item.stage.value,
                "provider_id": item.provider_id,
                "model": item.model,
                "enabled": item.enabled,
                "fallback_provider_id": item.fallback_provider_id,
            }
            for item in sorted(bindings, key=lambda value: value.stage.value)
        ],
    }


def configuration_digest(providers: list[LLMProviderConfig], bindings: list[LLMStageBinding]) -> str:
    encoded = json.dumps(_config_payload(providers, bindings), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_default_endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "http://127.0.0.1:11434"
    return _base_endpoint(urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")))


class LLMConfigurationService:
    """Append-only configuration revisions plus mutable health observations."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.revisions_root = root / "revisions"
        self.current_path = root / "current.json"
        # Health probes run outside this lock and carry an optimistic digest;
        # every local compare/write section is serialized under the lock.
        self._lock = threading.RLock()
        self.revisions_root.mkdir(parents=True, exist_ok=True)
        if not self.current_path.is_file():
            with self._lock:
                if not self.current_path.is_file():
                    self._bootstrap()

    def _bootstrap(self) -> None:
        endpoint = _normalize_default_endpoint(os.environ.get("RAG_EVAL_AUTHORING_OLLAMA_URL", "http://127.0.0.1:11434"))
        model = os.environ.get("RAG_EVAL_AUTHORING_OLLAMA_MODEL", "qwen3:4b-instruct")
        embedding_model = os.environ.get("RAG_EVAL_AUTHORING_OLLAMA_EMBEDDING_MODEL", "bge-m3:latest")
        providers = [
            LLMProviderConfig(
                provider_id="ollama-local",
                display_name="Ollama（本机）",
                kind=LLMProviderKind.OLLAMA,
                endpoint=endpoint,
                model=model,
                embedding_model=embedding_model,
            )
        ]
        remote_url = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_URL", "").strip()
        remote_model = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_MODEL", "").strip()
        if remote_url and remote_model:
            providers.append(
                LLMProviderConfig(
                    provider_id="remote-configured",
                    display_name="远程 OpenAI 兼容接口",
                    kind=LLMProviderKind.OPENAI_COMPATIBLE,
                    endpoint=remote_url,
                    model=remote_model,
                )
            )
        bindings = [
            LLMStageBinding(
                stage=stage,
                provider_id="ollama-local",
                model=embedding_model if stage == LLMStage.RUNTIME_EMBEDDING else model,
            )
            for stage in STAGE_ORDER
        ]
        self._write_revision(providers, bindings, actor="system", reason="initial local model configuration")

    def _load_current(self) -> LLMConfigRevision:
        current = LLMConfigRevision.model_validate_json(
            self.current_path.read_text(encoding="utf-8")
        )
        normalized: list[LLMProviderConfig] = []
        for provider in current.providers:
            expected = provider_health_config_digest(provider, current.bindings)
            if (
                provider.health_status != LLMHealthStatus.NOT_CHECKED
                and provider.health_config_digest != expected
            ):
                provider = provider.model_copy(
                    update={
                        "health_status": LLMHealthStatus.NOT_CHECKED,
                        "available_models": [],
                        "available_chat_models": [],
                        "available_embedding_models": [],
                        "health_message": None,
                        "last_checked_at": None,
                        "health_config_digest": None,
                    }
                )
            normalized.append(provider)
        return current.model_copy(update={"providers": normalized})

    def current(self) -> LLMConfigRevision:
        return self._load_current()

    def compare_and_update(
        self,
        base_revision_id: str,
        update: Callable[[LLMConfigRevision], _ConfigurationUpdate],
    ) -> _ConfigurationUpdate:
        """Run a complete config/secret transaction against one base revision.

        The callback executes while the same re-entrant lock used by config
        writes and health observations is held.  Checking the revision before
        invoking it is important: a stale full-table request must not allocate
        a replacement secret, delete a provider introduced by another editor,
        or append a misleading revision before returning its conflict.
        """

        with self._lock:
            current = self._load_current()
            if current.revision_id != base_revision_id:
                raise LLMConfigurationConflict(
                    expected=base_revision_id,
                    current=current.revision_id,
                )
            return update(current)

    def revisions(self) -> list[LLMConfigRevision]:
        return [
            LLMConfigRevision.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(self.revisions_root.glob("*.json"), reverse=True)
        ]

    def _validate_graph(self, providers: list[LLMProviderConfig], bindings: list[LLMStageBinding]) -> None:
        provider_ids = [item.provider_id for item in providers]
        if len(provider_ids) != len(set(provider_ids)):
            raise ValueError("provider_id values must be unique")
        provider_map = {item.provider_id: item for item in providers}
        stages = [item.stage for item in bindings]
        if len(stages) != len(set(stages)):
            raise ValueError("each LLM stage may have only one binding")
        unknown_stages = set(stages).difference(STAGE_ORDER)
        if unknown_stages:
            raise ValueError("unknown LLM stage")
        for binding in bindings:
            provider = provider_map.get(binding.provider_id)
            if provider is None:
                raise ValueError(f"stage {binding.stage.value} references unknown provider {binding.provider_id!r}")
            if binding.enabled and not provider.enabled:
                raise ValueError(f"stage {binding.stage.value} references a disabled provider")
            default_model = (
                provider.embedding_model
                if binding.stage == LLMStage.RUNTIME_EMBEDDING
                else provider.model
            )
            if binding.enabled and not (binding.model or default_model or "").strip():
                raise ValueError(f"stage {binding.stage.value} requires a selected model")
            if binding.fallback_provider_id is not None and binding.fallback_provider_id not in provider_map:
                raise ValueError(f"stage {binding.stage.value} references unknown fallback provider")
        missing = set(STAGE_ORDER).difference(stages)
        if missing:
            raise ValueError("all LLM stages require an explicit binding")

    def _write_revision(self, providers: list[LLMProviderConfig], bindings: list[LLMStageBinding], *, actor: str, reason: str) -> LLMConfigRevision:
        with self._lock:
            self._validate_graph(providers, bindings)
            previous = self._load_current() if self.current_path.is_file() else None
            now = datetime.now(UTC)
            version = (previous.config_version + 1) if previous else 1
            revision_id = f"llm-config-{version:04d}"
            digest = configuration_digest(providers, bindings)
            revision = LLMConfigRevision(
                revision_id=revision_id,
                config_version=version,
                created_at=now,
                actor=actor.strip() or "local-user",
                reason=reason.strip() or "updated model configuration",
                parent_revision_id=previous.revision_id if previous else None,
                config_digest=digest,
                providers=providers,
                bindings=bindings,
            )
            atomic_write_json(
                self.revisions_root / f"{safe_id(revision_id)}.json",
                revision.model_dump(mode="json"),
            )
            atomic_write_json(self.current_path, revision.model_dump(mode="json"))
            return revision

    def prepare_candidate(
        self,
        providers: list[LLMProviderConfig],
        bindings: list[LLMStageBinding],
    ) -> tuple[list[LLMProviderConfig], list[LLMStageBinding]]:
        """Validate and normalize a configuration without persisting it.

        API write paths use this before allocating replacement secrets.  It
        also prevents a stale health result from surviving any endpoint,
        credential-binding, or selected-model change.
        """

        self._validate_graph(providers, bindings)
        previous = self._load_current() if self.current_path.is_file() else None
        previous_by_id = {item.provider_id: item for item in previous.providers} if previous else {}
        now = datetime.now(UTC)
        normalized: list[LLMProviderConfig] = []
        for item in providers:
            prior = previous_by_id.get(item.provider_id)
            same_catalogue = (
                prior is not None
                and runtime_provider_config_digest(prior)
                == runtime_provider_config_digest(item)
            )
            candidate_health_digest = provider_health_config_digest(item, bindings)
            same_checked_configuration = (
                prior is not None
                and prior.health_config_digest == candidate_health_digest
            )
            normalized.append(item.model_copy(update={
                "health_status": prior.health_status if same_checked_configuration else LLMHealthStatus.NOT_CHECKED,
                "available_models": prior.available_models if same_catalogue else [],
                "available_chat_models": prior.available_chat_models if same_catalogue else [],
                "available_embedding_models": prior.available_embedding_models if same_catalogue else [],
                "health_message": prior.health_message if same_checked_configuration else None,
                "last_checked_at": prior.last_checked_at if same_checked_configuration else None,
                "health_config_digest": prior.health_config_digest if same_checked_configuration else None,
                "latency_status": prior.latency_status if same_catalogue else LLMLatencyStatus.NOT_CHECKED,
                "latency_ms": prior.latency_ms if same_catalogue else None,
                "last_latency_checked_at": prior.last_latency_checked_at if same_catalogue else None,
                "updated_at": now,
            }))
        self._validate_graph(normalized, bindings)
        return normalized, list(bindings)

    def save(self, providers: list[LLMProviderConfig], bindings: list[LLMStageBinding], *, actor: str, reason: str) -> LLMConfigRevision:
        with self._lock:
            normalized, normalized_bindings = self.prepare_candidate(
                providers, bindings
            )
            return self._write_revision(
                normalized,
                normalized_bindings,
                actor=actor,
                reason=reason,
            )

    def update_health(
        self,
        provider_id: str,
        *,
        status: LLMHealthStatus,
        models: list[str],
        chat_models: list[str] | None = None,
        embedding_models: list[str] | None = None,
        message: str | None,
        expected_health_config_digest: str | None = None,
    ) -> LLMProviderConfig:
        with self._lock:
            current = self._load_current()
            try:
                current_provider = next(
                    item
                    for item in current.providers
                    if item.provider_id == provider_id
                )
            except StopIteration as exc:
                raise FileNotFoundError(provider_id) from exc
            current_health_digest = provider_health_config_digest(
                current_provider, current.bindings
            )
            if (
                expected_health_config_digest is not None
                and current_health_digest != expected_health_config_digest
            ):
                # The network result belongs to an older endpoint, credential
                # binding, or selected-model graph.  Return the current record
                # without making the stale observation authoritative.
                return current_provider
            now = datetime.now(UTC)
            updated_provider = current_provider.model_copy(
                update={
                    "health_status": status,
                    "available_models": sorted(set(models)),
                    "available_chat_models": sorted(
                        set(chat_models if chat_models is not None else models)
                    ),
                    "available_embedding_models": sorted(
                        set(
                            embedding_models
                            if embedding_models is not None
                            else models
                        )
                    ),
                    "health_message": message,
                    "last_checked_at": now,
                    "health_config_digest": current_health_digest,
                    "updated_at": now,
                }
            )
            updated = [
                updated_provider
                if provider.provider_id == provider_id
                else provider
                for provider in current.providers
            ]
            # Do not create a config revision for an operational health observation.
            updated_revision = current.model_copy(update={"providers": updated})
            atomic_write_json(
                self.current_path, updated_revision.model_dump(mode="json")
            )
            return updated_provider

    def update_latency(
        self,
        provider_id: str,
        *,
        status: LLMLatencyStatus,
        latency_ms: int | None,
        expected_provider_config_digest: str | None = None,
    ) -> LLMProviderConfig:
        """Persist a timing observation without changing catalogue health."""

        with self._lock:
            current = self._load_current()
            try:
                current_provider = next(
                    item
                    for item in current.providers
                    if item.provider_id == provider_id
                )
            except StopIteration as exc:
                raise FileNotFoundError(provider_id) from exc
            current_provider_digest = runtime_provider_config_digest(current_provider)
            if (
                expected_provider_config_digest is not None
                and current_provider_digest != expected_provider_config_digest
            ):
                return current_provider
            now = datetime.now(UTC)
            updated_provider = current_provider.model_copy(
                update={
                    "latency_status": status,
                    "latency_ms": latency_ms,
                    "last_latency_checked_at": now,
                    "updated_at": now,
                }
            )
            updated = [
                updated_provider
                if provider.provider_id == provider_id
                else provider
                for provider in current.providers
            ]
            updated_revision = current.model_copy(update={"providers": updated})
            atomic_write_json(
                self.current_path, updated_revision.model_dump(mode="json")
            )
            return updated_provider

    def provider_for_stage(self, stage: LLMStage) -> tuple[LLMProviderConfig, LLMStageBinding]:
        current = self._load_current()
        binding = next(item for item in current.bindings if item.stage == stage)
        return next(item for item in current.providers if item.provider_id == binding.provider_id), binding

    def runtime_model_selection(
        self,
        *,
        generation_provider_id: str,
        generation_model: str,
        embedding_provider_id: str,
        embedding_model: str,
        require_checked_catalogue: bool = True,
    ) -> RuntimeModelSelection:
        """Resolve untrusted UI choices into a provider-aware frozen binding."""

        current = self._load_current()
        provider_map = {item.provider_id: item for item in current.providers}

        def selected(
            provider_id: str,
            model: str,
            *,
            embedding: bool,
        ) -> RuntimeModelBinding:
            try:
                provider = provider_map[provider_id]
            except KeyError as exc:
                raise ValueError(f"unknown LLM provider {provider_id!r}") from exc
            if not provider.enabled:
                raise ValueError(f"LLM provider {provider_id!r} is disabled")
            normalized_model = model.strip()
            if not normalized_model:
                raise ValueError("runtime model selection cannot be empty")
            catalogue = (
                provider.available_embedding_models
                if embedding
                else provider.available_chat_models
            )
            checked_digest = provider_health_config_digest(
                provider, current.bindings
            )
            if require_checked_catalogue and (
                provider.health_status != LLMHealthStatus.HEALTHY
                or provider.health_config_digest != checked_digest
            ):
                raise ValueError(
                    f"LLM provider {provider_id!r} must pass a current model-catalogue check"
                )
            if normalized_model not in catalogue:
                model_kind = "embedding" if embedding else "generation"
                raise ValueError(
                    f"{model_kind} model {normalized_model!r} is not advertised by "
                    f"provider {provider_id!r}"
                )
            return RuntimeModelBinding(
                provider_id=provider.provider_id,
                provider_kind=provider.kind.value,
                logical_endpoint_ref=logical_provider_endpoint_ref(
                    provider.provider_id
                ),
                model=normalized_model,
                provider_config_digest=runtime_provider_config_digest(provider),
                api_key_configured=bool(provider.api_key_ref),
            )

        return RuntimeModelSelection(
            generation=selected(
                generation_provider_id,
                generation_model,
                embedding=False,
            ),
            embedding=selected(
                embedding_provider_id,
                embedding_model,
                embedding=True,
            ),
        )

    def resolve_runtime_model_selection(
        self,
        selection: RuntimeModelSelection,
        *,
        execution_provider: str,
        secret_store: SecretStoreLike | None = None,
        include_embedding: bool = True,
    ) -> ResolvedRuntimeModelEnvironment:
        """Resolve a frozen logical selection into launch-only Worker values."""

        current = self._load_current()
        provider_map = {item.provider_id: item for item in current.providers}
        environment: dict[str, str] = {}
        identity: dict[str, object] = {}

        def apply(role: str, binding: RuntimeModelBinding) -> None:
            try:
                provider = provider_map[binding.provider_id]
            except KeyError as exc:
                raise ValueError(
                    f"runtime {role} provider {binding.provider_id!r} no longer exists"
                ) from exc
            if not provider.enabled:
                raise ValueError(
                    f"runtime {role} provider {binding.provider_id!r} is disabled"
                )
            expected_endpoint_ref = logical_provider_endpoint_ref(provider.provider_id)
            if binding.logical_endpoint_ref != expected_endpoint_ref:
                raise ValueError(f"runtime {role} logical endpoint does not match provider")
            if binding.provider_kind != provider.kind.value:
                raise ValueError(f"runtime {role} provider kind changed after admission")
            if binding.provider_config_digest != runtime_provider_config_digest(provider):
                raise ValueError(
                    f"runtime {role} provider configuration changed after admission"
                )
            if binding.api_key_configured != bool(provider.api_key_ref):
                raise ValueError(
                    f"runtime {role} provider credential binding changed after admission"
                )

            endpoint = runtime_service_endpoint(
                provider.endpoint,
                execution_provider,
            )
            binding_name = (
                "ollama"
                if provider.kind == LLMProviderKind.OLLAMA
                else "openai"
            )
            secret_digest: str | None = None
            secret_value: str | None = None
            if provider.api_key_ref:
                if secret_store is None:
                    raise ValueError("runtime model secret storage is unavailable")
                secret_value = secret_store.get(provider.api_key_ref)
                secret_digest = "sha256:" + hashlib.sha256(
                    f"{provider.api_key_ref}\0{secret_value}".encode()
                ).hexdigest()

            if role == "generation":
                environment.update(
                    {
                        "LLM_BINDING": binding_name,
                        "LLM_MODEL": binding.model,
                        "LLM_BINDING_HOST": endpoint,
                        "QUERY_LLM_BINDING": binding_name,
                        "QUERY_LLM_MODEL": binding.model,
                        "QUERY_LLM_BINDING_HOST": endpoint,
                    }
                )
                if secret_value is not None:
                    environment["LLM_BINDING_API_KEY"] = secret_value
                    environment["QUERY_LLM_BINDING_API_KEY"] = secret_value
            else:
                environment.update(
                    {
                        "EMBEDDING_BINDING": binding_name,
                        "EMBEDDING_MODEL": binding.model,
                        "EMBEDDING_BINDING_HOST": endpoint,
                    }
                )
                if secret_value is not None:
                    environment["EMBEDDING_BINDING_API_KEY"] = secret_value

            identity[role] = {
                "provider_id": provider.provider_id,
                "provider_kind": provider.kind.value,
                "logical_endpoint_ref": expected_endpoint_ref,
                "model": binding.model,
                "provider_config_digest": binding.provider_config_digest,
                "effective_endpoint_identity_digest": "sha256:"
                + hashlib.sha256(endpoint.encode("utf-8")).hexdigest(),
                "secret_value_digest": secret_digest,
            }

        apply("generation", selection.generation)
        if include_embedding:
            apply("embedding", selection.embedding)
        return ResolvedRuntimeModelEnvironment(
            environment=environment,
            identity=identity,
        )

    def build_provider(self, stage: LLMStage, *, requested: str, remote_consent: bool, secret_store: SecretStoreLike | None = None) -> tuple["StructuredProposalProvider | None", str]:
        """Build an authoring proposal provider from the stage binding.

        Explicit ``rule``/``manual`` requests remain untouched.  A remote
        binding is never used without the existing explicit consent gate.
        """

        try:
            provider, binding = self.provider_for_stage(stage)
        except (FileNotFoundError, StopIteration):
            return None, requested
        if not provider.enabled or not binding.enabled:
            return None, requested
        from rag_eval.authoring.providers import (
            ConfiguredRemoteProvider,
            LocalOllamaProvider,
        )

        if provider.kind == LLMProviderKind.OLLAMA and requested == "ollama":
            model = binding.model or provider.model
            return LocalOllamaProvider(endpoint=_ollama_generate_endpoint(provider.endpoint), model=model), "ollama"
        if provider.kind == LLMProviderKind.OPENAI_COMPATIBLE and requested == "remote" and remote_consent:
            authorization = None
            if provider.api_key_ref and secret_store is not None:
                authorization = secret_store.get(provider.api_key_ref)
            return ConfiguredRemoteProvider(endpoint=provider.endpoint, model=binding.model or provider.model, authorization=authorization), "remote"
        return None, requested

    def check_provider(self, provider_id: str, *, secret_store: SecretStoreLike | None = None) -> LLMProviderConfig:
        current = self._load_current()
        try:
            provider = next(item for item in current.providers if item.provider_id == provider_id)
        except StopIteration as exc:
            raise FileNotFoundError(provider_id) from exc
        expected_health_digest = provider_health_config_digest(
            provider, current.bindings
        )
        if not provider.enabled:
            return self.update_health(
                provider_id,
                status=LLMHealthStatus.INVALID,
                models=[],
                message="provider is disabled",
                expected_health_config_digest=expected_health_digest,
            )
        if provider.kind == LLMProviderKind.OPENAI_COMPATIBLE and not provider.api_key_ref:
            return self.update_health(
                provider_id,
                status=LLMHealthStatus.INVALID,
                models=[],
                message="external provider requires an API key",
                expected_health_config_digest=expected_health_digest,
            )
        headers: dict[str, str] = {}
        if provider.api_key_ref and secret_store is not None:
            try:
                headers["Authorization"] = f"Bearer {secret_store.get(provider.api_key_ref)}"
            except Exception:
                return self.update_health(
                    provider_id,
                    status=LLMHealthStatus.INVALID,
                    models=[],
                    message="configured API key is unavailable",
                    expected_health_config_digest=expected_health_digest,
                )
        try:
            # Health checks target an explicit local/remote endpoint.  Do not
            # silently route them through a shell proxy configuration.
            response = httpx.get(_models_endpoint(provider), headers=headers, timeout=8, trust_env=False)
            response.raise_for_status()
            payload = response.json()
            unknown_capability_models: list[str] = []
            if provider.kind == LLMProviderKind.OLLAMA:
                raw_models = payload.get("models", []) if isinstance(payload, dict) else []
                if not isinstance(raw_models, list):
                    raw_models = []
                (
                    models,
                    chat_models,
                    embedding_models,
                    unknown_capability_models,
                ) = _ollama_model_catalogues(
                    provider,
                    raw_models,
                    headers=headers,
                )
            else:
                raw_models = payload.get("data", []) if isinstance(payload, dict) else []
                models = [str(item.get("id")) for item in raw_models if isinstance(item, dict) and item.get("id")]
                (
                    models,
                    chat_models,
                    embedding_models,
                    unknown_capability_models,
                ) = _openai_compatible_model_catalogues(
                    provider,
                    models,
                    current.bindings,
                    headers=headers,
                )
            # The selected models belong to typed stage bindings, not to the
            # provider transport card.  Provider-level model fields are kept
            # solely as a backwards-compatible default for older revisions.
            selected_bindings = [
                binding
                for binding in current.bindings
                if binding.provider_id == provider.provider_id and binding.enabled
            ]
            missing_models: list[str] = []
            unknown_selected_embeddings: list[str] = []
            for binding in selected_bindings:
                selected_model = binding.model or (
                    provider.embedding_model
                    if binding.stage == LLMStage.RUNTIME_EMBEDDING
                    else provider.model
                )
                typed_catalogue = (
                    embedding_models
                    if binding.stage == LLMStage.RUNTIME_EMBEDDING
                    else chat_models
                )
                if selected_model and selected_model not in typed_catalogue:
                    missing_models.append(selected_model)
                    if (
                        binding.stage == LLMStage.RUNTIME_EMBEDDING
                        and selected_model in unknown_capability_models
                    ):
                        unknown_selected_embeddings.append(selected_model)
            if not models:
                status = LLMHealthStatus.MODEL_UNAVAILABLE
                message = "endpoint returned an empty model catalogue"
            elif missing_models:
                status = LLMHealthStatus.MODEL_UNAVAILABLE
                if unknown_selected_embeddings:
                    message = (
                        "embedding capability could not be verified for selected "
                        "model(s): "
                        + ", ".join(sorted(set(unknown_selected_embeddings)))
                    )
                else:
                    message = (
                        "selected model(s) do not advertise the required capability: "
                        + ", ".join(sorted(set(missing_models)))
                    )
            else:
                status = LLMHealthStatus.HEALTHY
                message = None
            return self.update_health(
                provider_id,
                status=status,
                models=models,
                chat_models=chat_models,
                embedding_models=embedding_models,
                message=message,
                expected_health_config_digest=expected_health_digest,
            )
        # The health endpoint is a diagnostic surface.  Any unexpected
        # transport or platform error must be represented as a typed status,
        # never converted into an opaque HTTP 500 for the WebUI.
        except Exception as exc:
            return self.update_health(
                provider_id,
                status=LLMHealthStatus.UNREACHABLE,
                models=[],
                message=str(exc)[:240],
                expected_health_config_digest=expected_health_digest,
            )

    def check_latency(self, provider_id: str, *, secret_store: SecretStoreLike | None = None) -> LLMProviderConfig:
        """Measure one lightweight request without detecting or changing models."""

        current = self._load_current()
        try:
            provider = next(item for item in current.providers if item.provider_id == provider_id)
        except StopIteration as exc:
            raise FileNotFoundError(provider_id) from exc
        expected_provider_digest = runtime_provider_config_digest(provider)
        if not provider.enabled:
            return self.update_latency(
                provider_id,
                status=LLMLatencyStatus.INVALID,
                latency_ms=None,
                expected_provider_config_digest=expected_provider_digest,
            )
        if provider.kind == LLMProviderKind.OPENAI_COMPATIBLE and not provider.api_key_ref:
            return self.update_latency(
                provider_id,
                status=LLMLatencyStatus.INVALID,
                latency_ms=None,
                expected_provider_config_digest=expected_provider_digest,
            )
        headers: dict[str, str] = {}
        if provider.api_key_ref and secret_store is not None:
            try:
                headers["Authorization"] = f"Bearer {secret_store.get(provider.api_key_ref)}"
            except Exception:
                return self.update_latency(
                    provider_id,
                    status=LLMLatencyStatus.INVALID,
                    latency_ms=None,
                    expected_provider_config_digest=expected_provider_digest,
                )
        try:
            started_at = time.perf_counter()
            response = httpx.get(_latency_endpoint(provider), headers=headers, timeout=8, trust_env=False)
            response.raise_for_status()
            latency_ms = max(0, round((time.perf_counter() - started_at) * 1000))
            return self.update_latency(
                provider_id,
                status=LLMLatencyStatus.MEASURED,
                latency_ms=latency_ms,
                expected_provider_config_digest=expected_provider_digest,
            )
        except Exception:
            # A timing probe is operational feedback, not a request failure
            # for the page.  Preserve the independently detected catalogue.
            return self.update_latency(
                provider_id,
                status=LLMLatencyStatus.UNREACHABLE,
                latency_ms=None,
                expected_provider_config_digest=expected_provider_digest,
            )


def review_transport(provider: LLMProviderConfig) -> str:
    """Describe the admissible Run review path independently of health checks."""
    if provider.kind == LLMProviderKind.OLLAMA:
        from rag_eval.authoring.providers import is_loopback_ollama

        if is_loopback_ollama(_ollama_generate_endpoint(provider.endpoint)):
            return "local"
    elif provider.kind == LLMProviderKind.OPENAI_COMPATIBLE and provider.api_key_ref is None:
        return "remote"
    return "unavailable"


def provider_api_view(provider: LLMProviderConfig) -> dict[str, Any]:
    return {
        "provider_id": provider.provider_id,
        "display_name": provider.display_name,
        "kind": provider.kind.value,
        "endpoint": provider.endpoint,
        "logical_endpoint_ref": logical_provider_endpoint_ref(provider.provider_id),
        "review_transport": review_transport(provider),
        "model": provider.model,
        "embedding_model": provider.embedding_model,
        "enabled": provider.enabled,
        "api_key_configured": bool(provider.api_key_ref),
        "health_status": provider.health_status.value,
        "available_models": provider.available_models,
        "available_chat_models": provider.available_chat_models,
        "available_embedding_models": provider.available_embedding_models,
        "health_message": provider.health_message,
        "last_checked_at": provider.last_checked_at,
        "health_config_digest": provider.health_config_digest,
        "latency_status": provider.latency_status.value,
        "latency_ms": provider.latency_ms,
        "last_latency_checked_at": provider.last_latency_checked_at,
    }


def binding_api_view(binding: LLMStageBinding) -> dict[str, Any]:
    return {
        "stage": binding.stage.value,
        "provider_id": binding.provider_id,
        "model": binding.model,
        "enabled": binding.enabled,
        "fallback_provider_id": binding.fallback_provider_id,
    }


def revision_api_view(revision: LLMConfigRevision) -> dict[str, Any]:
    return {
        "schema_version": revision.schema_version,
        "revision_id": revision.revision_id,
        "config_version": revision.config_version,
        "created_at": revision.created_at,
        "actor": revision.actor,
        "reason": revision.reason,
        "parent_revision_id": revision.parent_revision_id,
        "config_digest": revision.config_digest,
        "providers": [provider_api_view(item) for item in revision.providers],
        "bindings": [binding_api_view(item) for item in revision.bindings],
    }
