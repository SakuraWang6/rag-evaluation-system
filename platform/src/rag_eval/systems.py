"""Trusted local system/adapter registry."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.run import RuntimeModelSelection
from rag_eval.execution_provider import runtime_endpoint
from rag_eval.llm import LLMConfigurationService
from rag_eval.products import (
    PRODUCT_SECRET_ENVIRONMENT_KEYS,
    ConnectionComponentStatus,
    ProductResources,
    SystemConnection,
    deep_merge,
    direct_service_endpoint_metadata,
)
from rag_eval.runs.plans import ResolvedSystemIdentityV2, digest_json
from rag_eval.secrets import SecretStore
from rag_eval.storage.atomic import atomic_write_json
from rag_eval.storage.ids import safe_id
from rag_eval.worker.process import WorkerCommand

_TRANSIENT_READINESS_DIGEST_KEY = os.urandom(32)


class SystemRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system_id: str = Field(min_length=1)
    adapter_id: str = Field(min_length=1)
    adapter_factory: str = Field(pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
    python_executable: str = Field(min_length=1)
    environment: dict[str, str] = Field(default_factory=dict)
    request_timeout_seconds: float = Field(default=180.0, gt=0)
    description: str = ""

    def worker_command(self) -> WorkerCommand:
        return WorkerCommand(
            adapter_id=self.adapter_id,
            adapter_factory=self.adapter_factory,
            python_executable=self.python_executable,
            environment=self.environment,
            request_timeout_seconds=self.request_timeout_seconds,
        )


class SystemRegistry:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def register(self, registration: SystemRegistration) -> Path:
        executable = Path(registration.python_executable)
        if not executable.is_absolute() or not executable.is_file():
            raise ValueError("python_executable must be an existing absolute file")
        path = self.root / f"{safe_id(registration.system_id)}.json"
        atomic_write_json(path, registration.model_dump(mode="json"))
        return path

    def get(self, system_id: str) -> SystemRegistration:
        path = self.root / f"{safe_id(system_id)}.json"
        return SystemRegistration.model_validate_json(path.read_text(encoding="utf-8"))

    def list(self) -> list[SystemRegistration]:
        return [
            SystemRegistration.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(self.root.glob("*.json"))
        ]


class ResolvedSystem:
    """Ephemeral launch data. It is never persisted with secret values."""

    def __init__(
        self,
        command: WorkerCommand,
        *,
        provider: str,
        execution_metadata: dict[str, object],
    ) -> None:
        self.command = command
        self.provider = provider
        self.execution_metadata = execution_metadata


@dataclass(frozen=True, slots=True)
class ModelReadinessRequirement:
    role: str
    binding: str
    model: str
    endpoint: str
    api_key: str | None = None


@dataclass(frozen=True, slots=True)
class SystemReadinessRequirements:
    """Internal launch inputs for a no-persistence candidate test."""

    configuration_digest: str
    effective_endpoint_identity_digest: str
    system: ResolvedSystem
    generation: ModelReadinessRequirement
    embedding: ModelReadinessRequirement


def probe_model_requirement(
    requirement: ModelReadinessRequirement,
    *,
    timeout_seconds: float = 8.0,
) -> tuple[ConnectionComponentStatus, str | None]:
    """Verify catalogue presence and one minimal role-specific invocation.

    A generation check can consume one output token and an embedding check can
    consume one tiny embedding request on a metered remote provider.  Both use
    a bounded timeout and contain no user/document content.
    """

    binding = requirement.binding.casefold()
    if requirement.role not in {"generation", "embedding"}:
        return (
            ConnectionComponentStatus.FAILED,
            f"unsupported model role {requirement.role!r}",
        )
    endpoint = requirement.endpoint.rstrip("/")
    headers = (
        {"Authorization": f"Bearer {requirement.api_key}"}
        if requirement.api_key
        else {}
    )
    try:
        if binding == "ollama":
            for suffix in ("/api/generate", "/api/chat", "/api/tags", "/api/version"):
                if endpoint.endswith(suffix):
                    endpoint = endpoint[: -len(suffix)]
                    break
            response = httpx.get(
                f"{endpoint}/api/tags",
                headers=headers,
                timeout=timeout_seconds,
                trust_env=False,
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("models", []) if isinstance(payload, dict) else []
            models = {
                str(item.get("name") or item.get("model"))
                for item in rows
                if isinstance(item, dict) and (item.get("name") or item.get("model"))
            }
            matched = next(
                (
                    item
                    for item in rows
                    if isinstance(item, dict)
                    and str(item.get("name") or item.get("model"))
                    == requirement.model
                ),
                None,
            )
            capabilities = {
                str(value).casefold()
                for value in (
                    matched.get("capabilities", [])
                    if isinstance(matched, dict)
                    else []
                )
                if isinstance(value, str)
            }
        elif binding == "openai":
            if endpoint.endswith("/chat/completions"):
                endpoint = endpoint[: -len("/chat/completions")]
            elif endpoint.endswith("/completions"):
                endpoint = endpoint[: -len("/completions")]
            models_endpoint = endpoint if endpoint.endswith("/models") else f"{endpoint}/models"
            response = httpx.get(
                models_endpoint,
                headers=headers,
                timeout=timeout_seconds,
                trust_env=False,
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            models = {
                str(item.get("id"))
                for item in rows
                if isinstance(item, dict) and item.get("id")
            }
        else:
            return (
                ConnectionComponentStatus.FAILED,
                f"unsupported model binding {requirement.binding!r}",
            )
    except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError, TypeError, ValueError) as exc:
        return ConnectionComponentStatus.FAILED, str(exc)[:500]
    if requirement.model not in models:
        return (
            ConnectionComponentStatus.FAILED,
            f"model {requirement.model!r} is not advertised by the endpoint",
        )
    if binding == "ollama" and capabilities:
        expected_capabilities = (
            {"embedding", "embed"}
            if requirement.role == "embedding"
            else {"completion", "chat", "tools"}
        )
        if capabilities.isdisjoint(expected_capabilities):
            return (
                ConnectionComponentStatus.FAILED,
                f"model {requirement.model!r} does not advertise {requirement.role} capability",
            )
    try:
        if binding == "ollama":
            _probe_ollama_model(
                endpoint,
                requirement,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )
        else:
            _probe_openai_model(
                endpoint,
                requirement,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )
    except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError, TypeError, ValueError) as exc:
        return ConnectionComponentStatus.FAILED, str(exc)[:500]
    return ConnectionComponentStatus.PASSED, None


def probe_external_lightrag_service(
    requirement: ModelReadinessRequirement,
    *,
    timeout_seconds: float = 8.0,
) -> tuple[ConnectionComponentStatus, str]:
    """Read only the external service health endpoint; never query or ingest."""

    headers = (
        {"X-API-Key": requirement.api_key}
        if requirement.api_key
        else None
    )
    try:
        response = httpx.get(
            f"{requirement.endpoint.rstrip('/')}/health",
            headers=headers,
            timeout=timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
        status = str(payload.get("status") or "").casefold() if isinstance(payload, dict) else ""
        if status not in {"healthy", "ready", "ok", "running"}:
            raise ValueError("external LightRAG health response is not ready")
    except (httpx.HTTPError, TypeError, ValueError) as exc:
        return ConnectionComponentStatus.FAILED, str(exc)[:500]
    return (
        ConnectionComponentStatus.PASSED,
        "external LightRAG health passed; service-owned model identity is unverified",
    )


def _probe_ollama_model(
    endpoint: str,
    requirement: ModelReadinessRequirement,
    *,
    headers: dict[str, str],
    timeout_seconds: float,
) -> None:
    if requirement.role == "generation":
        response = httpx.post(
            f"{endpoint}/api/generate",
            headers=headers,
            json={
                "model": requirement.model,
                "prompt": "Reply with OK.",
                "stream": False,
                "options": {"num_predict": 1},
            },
            timeout=timeout_seconds,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(
            payload.get("response"), str
        ):
            raise ValueError("generation probe returned an invalid Ollama response")
        return

    response = httpx.post(
        f"{endpoint}/api/embed",
        headers=headers,
        json={"model": requirement.model, "input": "readiness probe"},
        timeout=timeout_seconds,
        trust_env=False,
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        # Ollama releases before /api/embed used the singular endpoint.
        response = httpx.post(
            f"{endpoint}/api/embeddings",
            headers=headers,
            json={"model": requirement.model, "prompt": "readiness probe"},
            timeout=timeout_seconds,
            trust_env=False,
        )
        response.raise_for_status()
    payload = response.json()
    embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
    embedding = payload.get("embedding") if isinstance(payload, dict) else None
    batch_vector = (
        embeddings[0]
        if isinstance(embeddings, list) and embeddings
        else None
    )
    if not (
        (isinstance(batch_vector, list) and batch_vector)
        or (isinstance(embedding, list) and embedding)
    ):
        raise ValueError("embedding probe returned an invalid Ollama response")


def _openai_endpoint(endpoint: str, suffix: str) -> str:
    value = endpoint.rstrip("/")
    for known in ("/chat/completions", "/completions", "/embeddings", "/models"):
        if value.endswith(known):
            value = value[: -len(known)]
            break
    return value + suffix


def _probe_openai_model(
    endpoint: str,
    requirement: ModelReadinessRequirement,
    *,
    headers: dict[str, str],
    timeout_seconds: float,
) -> None:
    if requirement.role == "generation":
        response = httpx.post(
            _openai_endpoint(endpoint, "/chat/completions"),
            headers=headers,
            json={
                "model": requirement.model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 1,
                "temperature": 0,
            },
            timeout=timeout_seconds,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
        choices = payload.get("choices") if isinstance(payload, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict) or not (
            isinstance(choice.get("message"), dict)
            or isinstance(choice.get("text"), str)
        ):
            raise ValueError("generation probe returned an invalid OpenAI response")
        return

    response = httpx.post(
        _openai_endpoint(endpoint, "/embeddings"),
        headers=headers,
        json={"model": requirement.model, "input": "readiness probe"},
        timeout=timeout_seconds,
        trust_env=False,
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    row = data[0] if isinstance(data, list) and data else None
    if not (
        isinstance(row, dict)
        and isinstance(row.get("embedding"), list)
        and row["embedding"]
    ):
        raise ValueError("embedding probe returned an invalid OpenAI response")


class SystemResolver:
    """Resolves product connections first, then retains every legacy registration."""

    def __init__(
        self,
        legacy: SystemRegistry,
        products: ProductResources | None = None,
        secrets: SecretStore | None = None,
        llm: LLMConfigurationService | None = None,
    ) -> None:
        self.legacy = legacy
        self.products = products
        self.secrets = secrets
        self.llm = llm

    def resolve(
        self,
        system_id: str,
        *,
        provider: str | None = None,
        runtime_model_selection: RuntimeModelSelection | None = None,
    ) -> ResolvedSystem:
        if self.products is not None:
            try:
                connection = self.products.get_connection(system_id)
            except FileNotFoundError:
                connection = None
            if connection is not None:
                return self.resolve_candidate(
                    connection,
                    provider=provider,
                    runtime_model_selection=runtime_model_selection,
                )
        if runtime_model_selection is not None:
            raise ValueError(
                "provider-aware runtime models require a product system connection"
            )
        registration = self.legacy.get(system_id)
        return ResolvedSystem(
            registration.worker_command(),
            provider="local",
            execution_metadata={"provider": "local", "system_source": "legacy_registration"},
        )

    def exists(self, system_id: str) -> bool:
        if self.products is not None:
            try:
                self.products.get_connection(system_id)
                return True
            except FileNotFoundError:
                pass
        try:
            self.legacy.get(system_id)
            return True
        except FileNotFoundError:
            return False

    def plan_identity(
        self,
        system_id: str,
        *,
        expected_adapter_id: str,
        provider: str | None = None,
        runtime_model_selection: RuntimeModelSelection | None = None,
    ) -> ResolvedSystemIdentityV2:
        """Resolve a secret-free, reproducible identity before queue admission."""

        if self.products is not None:
            try:
                connection = self.products.get_connection(system_id)
            except FileNotFoundError:
                connection = None
            if connection is not None:
                connection = self.products.validate_connection_candidate(connection)
                profile = self.products.profiles.get(
                    connection.profile_id, connection.profile_version
                )
                if connection.system_id != profile.system_id:
                    raise ValueError(
                        "system connection does not match its worker profile"
                    )
                selected_provider = provider or connection.execution_provider
                if selected_provider != connection.execution_provider:
                    raise ValueError(
                        "execution provider must match the selected system connection"
                    )
                if profile.adapter_id != expected_adapter_id:
                    raise ValueError(
                        "Experiment adapter_id does not match the selected worker profile"
                    )
                runtime_sources = (
                    _local_standard_runtime_sources(profile.profile_id)
                    if selected_provider == "local"
                    else ()
                )
                if connection.connection_mode == "direct_service":
                    if runtime_model_selection is not None:
                        raise ValueError(
                            "direct LightRAG service mode cannot claim Platform-owned runtime models"
                        )
                    endpoint_metadata = direct_service_endpoint_metadata(
                        connection.service_url or ""
                    )
                else:
                    _, endpoint_metadata = runtime_endpoint(
                        connection.logical_endpoint_ref,
                        selected_provider,
                    )
                secret_digests: dict[str, str] = {}
                if connection.secret_bindings:
                    if self.secrets is None:
                        raise ValueError("secret storage is unavailable")
                    for environment_key, reference in sorted(
                        connection.secret_bindings.items()
                    ):
                        secret = self.secrets.get(reference)
                        secret_digests[environment_key] = _private_value_digest(
                            reference, secret
                        )
                runtime_model_identity: dict[str, object] | None = None
                if runtime_model_selection is not None:
                    if self.llm is None:
                        raise ValueError("runtime LLM configuration is unavailable")
                    runtime_model_identity = self.llm.resolve_runtime_model_selection(
                        runtime_model_selection,
                        execution_provider=selected_provider,
                        secret_store=self.secrets,
                    ).identity
                config_identity = {
                    "system_id": connection.system_id,
                    "profile_id": connection.profile_id,
                    "profile_version": connection.profile_version,
                    "execution_provider": selected_provider,
                    "connection_mode": connection.connection_mode,
                    "service_url": connection.service_url,
                    "provenance_capability": connection.provenance_capability,
                    "logical_endpoint_ref": connection.logical_endpoint_ref,
                    "effective_endpoint_identity_digest": endpoint_metadata[
                        "effective_endpoint_identity_digest"
                    ],
                    "python_executable": connection.python_executable,
                    "non_secret_environment": connection.non_secret_environment,
                    "secret_binding_digests": secret_digests,
                    "adapter_overrides": connection.adapter_overrides,
                    "query_overrides": connection.query_overrides,
                    "metric_overrides": connection.metric_overrides,
                    "request_timeout_seconds": connection.request_timeout_seconds,
                    "runtime_sources": runtime_sources,
                    "runtime_model_selection": (
                        runtime_model_selection.model_dump(mode="json")
                        if runtime_model_selection is not None
                        else None
                    ),
                    "runtime_model_identity": runtime_model_identity,
                }
                return ResolvedSystemIdentityV2(
                    system_id=connection.system_id,
                    adapter_id=profile.adapter_id,
                    adapter_factory=profile.adapter_factory,
                    worker_profile_kind="product_profile",
                    worker_profile_id=profile.profile_id,
                    worker_profile_version=profile.profile_version,
                    worker_profile_digest=digest_json(
                        profile.model_dump(mode="json")
                    ),
                    system_config_digest=digest_json(config_identity),
                    execution_provider=selected_provider,
                    worker_request_timeout_seconds=connection.request_timeout_seconds,
                )

        if runtime_model_selection is not None:
            raise ValueError(
                "provider-aware runtime models require a product system connection"
            )
        registration = self.legacy.get(system_id)
        selected_provider = provider or "local"
        if selected_provider != "local":
            raise ValueError("registered systems support only the local provider")
        if registration.adapter_id != expected_adapter_id:
            raise ValueError(
                "Experiment adapter_id does not match the registered worker profile"
            )
        environment_digests = {
            key: _private_value_digest(key, value)
            for key, value in sorted(registration.environment.items())
        }
        profile_identity = {
            "system_id": registration.system_id,
            "adapter_id": registration.adapter_id,
            "adapter_factory": registration.adapter_factory,
        }
        config_identity = {
            **profile_identity,
            "python_executable": registration.python_executable,
            "environment_digests": environment_digests,
            "request_timeout_seconds": registration.request_timeout_seconds,
            "execution_provider": selected_provider,
        }
        return ResolvedSystemIdentityV2(
            system_id=registration.system_id,
            adapter_id=registration.adapter_id,
            adapter_factory=registration.adapter_factory,
            worker_profile_kind="registered_system",
            worker_profile_id=f"registered-{registration.system_id}",
            worker_profile_version="unversioned",
            worker_profile_digest=digest_json(profile_identity),
            system_config_digest=digest_json(config_identity),
            execution_provider=selected_provider,
            worker_request_timeout_seconds=registration.request_timeout_seconds,
        )

    def resolve_candidate(
        self,
        connection: SystemConnection,
        *,
        provider: str | None = None,
        runtime_model_selection: RuntimeModelSelection | None = None,
        transient_secrets: dict[str, str] | None = None,
    ) -> ResolvedSystem:
        """Resolve a validated connection candidate without persisting it."""

        if self.products is None:
            raise RuntimeError("product resources are disabled")
        connection = self.products.validate_connection_candidate(connection)
        unknown_transient_secrets = sorted(
            set(transient_secrets or {}).difference(
                PRODUCT_SECRET_ENVIRONMENT_KEYS
            )
        )
        if unknown_transient_secrets:
            raise ValueError(
                "unsupported transient secret environment key(s): "
                + ", ".join(unknown_transient_secrets)
            )
        profile = self.products.profiles.get(connection.profile_id, connection.profile_version)
        selected_provider = provider or connection.execution_provider
        if selected_provider != connection.execution_provider:
            raise ValueError(
                "execution provider must match the selected system connection"
            )
        if connection.connection_mode == "direct_service":
            if runtime_model_selection is not None:
                raise ValueError(
                    "direct LightRAG service mode cannot claim Platform-owned runtime models"
                )
            endpoint = None
            endpoint_metadata = direct_service_endpoint_metadata(
                connection.service_url or ""
            )
        else:
            endpoint, endpoint_metadata = runtime_endpoint(
                connection.logical_endpoint_ref, selected_provider
            )
        environment = dict(connection.non_secret_environment)
        if selected_provider == "local":
            runtime_sources = _local_standard_runtime_sources(profile.profile_id)
            if runtime_sources:
                existing = environment.get("PYTHONPATH", "")
                environment.setdefault(
                    "PYTHONPATH",
                    os.pathsep.join([*runtime_sources, *( [existing] if existing else [])]),
                )
        if endpoint is not None:
            environment.setdefault("OLLAMA_HOST", endpoint)
            # Standard Adapter profiles may delegate to an upstream server whose
            # binding-specific host variables are distinct from OLLAMA_HOST.
            # These are launch-only values resolved by the Provider, never Spec
            # fields or persisted raw endpoint artifacts.
            environment.setdefault("LLM_BINDING_HOST", endpoint)
            environment.setdefault("QUERY_LLM_BINDING_HOST", endpoint)
            environment.setdefault("EMBEDDING_BINDING_HOST", endpoint)
        if connection.secret_bindings:
            if self.secrets is None:
                raise RuntimeError("secret storage is unavailable")
            for environment_key, reference in connection.secret_bindings.items():
                environment[environment_key] = self.secrets.get(reference)
        environment.update(transient_secrets or {})
        runtime_model_identity: dict[str, object] | None = None
        if runtime_model_selection is not None:
            if self.llm is None:
                raise ValueError("runtime LLM configuration is unavailable")
            runtime_models = self.llm.resolve_runtime_model_selection(
                runtime_model_selection,
                execution_provider=selected_provider,
                secret_store=self.secrets,
            )
            environment.update(runtime_models.environment)
            runtime_model_identity = runtime_models.identity
            if profile.adapter_id == "rag-anything":
                environment["OLLAMA_HOST"] = runtime_models.environment[
                    "LLM_BINDING_HOST"
                ]
        return ResolvedSystem(
            WorkerCommand(
                adapter_id=profile.adapter_id,
                adapter_factory=profile.adapter_factory,
                python_executable=connection.python_executable,
                environment=environment,
                request_timeout_seconds=connection.request_timeout_seconds,
            ),
            provider=selected_provider,
            execution_metadata={
                "provider": selected_provider,
                "system_source": "product_connection",
                "profile_id": profile.profile_id,
                "profile_version": profile.profile_version,
                "connection_mode": connection.connection_mode,
                "provenance_capability": connection.provenance_capability,
                "runtime_model_identity": runtime_model_identity,
                **endpoint_metadata,
            },
        )

    def readiness_requirements(
        self,
        connection: SystemConnection,
        *,
        transient_secrets: dict[str, str] | None = None,
    ) -> SystemReadinessRequirements:
        """Resolve everything a draft connection test needs, without writes."""

        if self.products is None:
            raise RuntimeError("product resources are disabled")
        candidate = self.products.validate_connection_candidate(connection)
        profile = self.products.profiles.get(
            candidate.profile_id,
            candidate.profile_version,
        )
        resolved = self.resolve_candidate(
            candidate,
            provider=candidate.execution_provider,
            transient_secrets=transient_secrets,
        )
        if candidate.connection_mode == "direct_service":
            external = ModelReadinessRequirement(
                role="external_lightrag",
                binding="external_lightrag",
                model="service_managed_unverified",
                endpoint=candidate.service_url or "",
                api_key=resolved.command.environment.get("LIGHTRAG_API_KEY"),
            )
            return SystemReadinessRequirements(
                configuration_digest=_candidate_readiness_digest(
                    candidate,
                    transient_secrets=transient_secrets,
                ),
                effective_endpoint_identity_digest=str(
                    resolved.execution_metadata["effective_endpoint_identity_digest"]
                ),
                system=resolved,
                generation=external,
                embedding=external,
            )
        adapter = deep_merge(
            profile.defaults["adapter_config"],
            candidate.adapter_overrides,
        )
        model = adapter.get("model")
        if not isinstance(model, dict):
            # Invalid saved profile data is a configuration error for the API.
            raise ValueError("system profile does not declare runtime models")  # noqa: TRY004
        environment = resolved.command.environment

        if profile.adapter_id == "lightrag":
            generation_binding = str(
                model.get("query_llm_binding")
                or model.get("llm_binding")
                or environment.get("QUERY_LLM_BINDING")
                or environment.get("LLM_BINDING")
                or ""
            )
            generation_model = str(
                model.get("query_llm_model")
                or model.get("llm_model")
                or environment.get("QUERY_LLM_MODEL")
                or environment.get("LLM_MODEL")
                or ""
            )
            generation_endpoint = str(
                model.get("query_llm_host")
                or model.get("llm_host")
                or environment.get("QUERY_LLM_BINDING_HOST")
                or environment.get("LLM_BINDING_HOST")
                or ""
            )
            embedding_binding = str(
                model.get("embedding_binding")
                or environment.get("EMBEDDING_BINDING")
                or ""
            )
            embedding_model = str(
                model.get("embedding_model")
                or environment.get("EMBEDDING_MODEL")
                or ""
            )
            embedding_endpoint = str(
                model.get("embedding_host")
                or environment.get("EMBEDDING_BINDING_HOST")
                or ""
            )
            generation_key = environment.get("QUERY_LLM_BINDING_API_KEY") or environment.get(
                "LLM_BINDING_API_KEY"
            )
            embedding_key = environment.get("EMBEDDING_BINDING_API_KEY")
        elif profile.adapter_id == "rag-anything":
            generation_binding = embedding_binding = str(
                model.get("binding") or "ollama"
            )
            generation_model = str(model.get("llm_model") or "")
            embedding_model = str(model.get("embedding_model") or "")
            generation_endpoint = embedding_endpoint = str(
                model.get("host") or environment.get("OLLAMA_HOST") or ""
            )
            generation_key = embedding_key = None
        else:
            raise ValueError(
                f"connection readiness is unsupported for adapter {profile.adapter_id!r}"
            )

        values = {
            "generation binding": generation_binding,
            "generation model": generation_model,
            "generation endpoint": generation_endpoint,
            "embedding binding": embedding_binding,
            "embedding model": embedding_model,
            "embedding endpoint": embedding_endpoint,
        }
        missing = [label for label, value in values.items() if not value.strip()]
        if missing:
            raise ValueError(
                "connection readiness is missing " + ", ".join(missing)
            )
        return SystemReadinessRequirements(
            configuration_digest=_candidate_readiness_digest(
                candidate,
                transient_secrets=transient_secrets,
            ),
            effective_endpoint_identity_digest=str(
                resolved.execution_metadata["effective_endpoint_identity_digest"]
            ),
            system=resolved,
            generation=ModelReadinessRequirement(
                role="generation",
                binding=generation_binding,
                model=generation_model,
                endpoint=generation_endpoint,
                api_key=generation_key,
            ),
            embedding=ModelReadinessRequirement(
                role="embedding",
                binding=embedding_binding,
                model=embedding_model,
                endpoint=embedding_endpoint,
                api_key=embedding_key,
            ),
        )


def _candidate_readiness_digest(
    connection: SystemConnection,
    *,
    transient_secrets: dict[str, str] | None,
) -> str:
    base = connection.configuration_digest()
    if not transient_secrets:
        return base
    payload = {
        "connection_config_digest": base,
        "transient_secret_value_digests": {
            key: hmac.new(
                _TRANSIENT_READINESS_DIGEST_KEY,
                f"{key}\0{value}".encode(),
                hashlib.sha256,
            ).hexdigest()
            for key, value in sorted(transient_secrets.items())
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _local_standard_runtime_sources(profile_id: str) -> tuple[str, ...]:
    """Prefer checked-out standard adapter sources for isolated local Workers.

    Dedicated virtual environments may retain a historical editable checkout.
    Product connections stay provider-neutral, but a local Standard Profile must
    execute the current Platform/Adapter sources.  Docker images contain their
    own sources and intentionally never receive host paths.
    """
    monorepo = Path(__file__).resolve().parents[3]
    adapter_directory = {
        "lightrag": "lightrag",
        "rag-anything": "rag-anything",
    }.get(profile_id)
    if adapter_directory is None:
        return ()
    adapter_source = monorepo / "adapters" / adapter_directory / "src"
    platform_source = monorepo / "platform" / "src"
    if not adapter_source.is_dir() or not platform_source.is_dir():
        return ()
    sources = [str(platform_source), str(adapter_source)]
    if profile_id == "lightrag":
        configured = os.environ.get("RAG_EVAL_LIGHTRAG_SOURCE")
        checkout = (
            Path(configured).expanduser()
            if configured
            else monorepo.parent / "rags" / "LightRAG"
        )
        if (checkout / "lightrag").is_dir():
            sources.append(str(checkout.resolve()))
    return tuple(sources)


def _private_value_digest(label: str, value: str) -> str:
    """Bind mutable secret/environment values without persisting their content."""

    return "sha256:" + hashlib.sha256(f"{label}\0{value}".encode()).hexdigest()
