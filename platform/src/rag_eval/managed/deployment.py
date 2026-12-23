"""Provision reviewed gateway routes and measure installed Workers without data."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from rag_eval.adapters.target import check_lightrag_target
from rag_eval.artifact_contract import artifact_digest, freeze_artifact
from rag_eval.contracts.research import ModelArtifactIdentity
from rag_eval.contracts.run import RuntimeModelBinding, RuntimeModelSelection
from rag_eval.llm import (
    LLMProviderConfig,
    LLMProviderKind,
    logical_provider_endpoint_ref,
    runtime_provider_config_digest,
)
from rag_eval.managed.engine import gateway_command, probe_worker
from rag_eval.managed.model_routes import EmbeddingDimension
from rag_eval.managed.protocols import VERSION_TREATMENT, protocol_by_version
from rag_eval.managed.research import WorkerPin, _versioned
from rag_eval.products import SystemConnection
from rag_eval.runs.plans import ResolvedSystemIdentityV2, digest_json
from rag_eval.service import PlatformService

DEVELOPMENT = "development/1"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Route(_Record):
    provider: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,63}$")
    model: str = Field(pattern=r"^[^\s@]+$", max_length=200)
    revision: str = Field(pattern=r"^[^\s@]+$", max_length=200)
    dimensions: EmbeddingDimension | None = None


class Installation(_Record):
    connection_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    python_executable: Path
    expected_target_source_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )


class Configuration(_Record):
    protocol_version: str
    workers: dict[str, Installation]
    models: dict[Literal["llm", "embedding"], Route]
    verified_at: AwareDatetime

    @property
    def roles(self) -> dict[str, dict[str, str]]:
        if self.protocol_version == DEVELOPMENT:
            return {"dev": {"adapter": "hybrid-rag", "mode": "hybrid"}}
        protocol = protocol_by_version(self.protocol_version)
        protocol.validate_codes(set(self.workers))
        return protocol.roles

    @model_validator(mode="after")
    def validate_matrix(self):
        roles = self.roles
        if self.protocol_version == DEVELOPMENT and self.workers.keys() != {"dev"}:
            raise ValueError("a development deployment requires one dev Worker")
        if self.models.keys() != {"llm", "embedding"} or any(
            not _versioned(route.revision) for route in self.models.values()
        ):
            raise ValueError("both immutable model revisions are required")
        if (
            "dimensions" in self.models["llm"].model_fields_set
            or self.models["embedding"].dimensions is None
        ):
            raise ValueError("only the embedding route must declare vector dimensions")
        if len({w.connection_id for w in self.workers.values()}) != len(self.workers):
            raise ValueError("each arm needs its own connection")
        for code, worker in self.workers.items():
            if not worker.python_executable.is_absolute() or (
                (roles[code]["adapter"] == "lightrag")
                != bool(worker.expected_target_source_digest)
            ):
                raise ValueError("invalid installation or missing LightRAG source pin")
        return self


class Arm(_Record):
    connection_id: str
    connection_digest: str
    system: ResolvedSystemIdentityV2
    pin: WorkerPin


class Deployment(_Record):
    protocol_version: str
    selection: RuntimeModelSelection
    models: dict[str, ModelArtifactIdentity]
    arms: dict[str, Arm]

    @classmethod
    def load(cls, service: PlatformService, digest: str) -> Deployment:
        import re

        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("bad deployment digest")
        path = service.paths.home / "managed/deployments" / f"{digest[7:]}.json"
        deployment = cls.model_validate_json(path.read_bytes())
        if path.is_symlink() or artifact_digest(deployment) != digest:
            raise ValueError("deployment drift")
        return deployment


def _selection(
    service: PlatformService, config: Configuration
) -> RuntimeModelSelection:
    # A logical-only endpoint can never fall back to the operator's provider.
    # Java owns the real transport and verifies routes at admission and dispatch.
    current = service.llm.current()
    existing = {item.provider_id: item for item in current.providers}
    pending = {}
    bindings = {}
    for role, route in config.models.items():
        provider = LLMProviderConfig(
            provider_id=route.provider,
            display_name=f"Managed gateway {route.provider}",
            kind=LLMProviderKind.OPENAI_COMPATIBLE,
            endpoint="https://gateway.invalid/v1",
        )
        digest = runtime_provider_config_digest(provider)
        if route.provider not in existing:
            pending[route.provider] = provider
        elif runtime_provider_config_digest(existing[route.provider]) != digest:
            raise ValueError("provider already belongs to another deployment")
        bindings[role] = RuntimeModelBinding(
            provider_id=route.provider,
            provider_kind=provider.kind.value,
            logical_endpoint_ref=logical_provider_endpoint_ref(route.provider),
            model=route.model,
            provider_config_digest=digest,
        )
    if pending:
        service.llm.save(
            [*current.providers, *pending.values()],
            current.bindings,
            actor="managed-deploy",
            reason="register logical gateway routes",
        )
    return RuntimeModelSelection(
        generation=bindings["llm"], embedding=bindings["embedding"]
    )


def _install(
    service: PlatformService, config: Configuration, code: str, deployment: Deployment
) -> Arm:
    role = config.roles[code]
    adapter = role["adapter"]
    profile = service.products.profiles.latest(adapter)
    worker = config.workers[code]
    overrides = {"query_mode": role["mode"]}
    if profile.retrieval_supported:
        overrides["embedding_dimension"] = config.models["embedding"].dimensions
    if adapter == "lightrag":
        overrides.update(
            context_policy=role["context"],
            expected_target_source_digest=worker.expected_target_source_digest,
        )
    candidate = service.products.validate_connection_candidate(
        SystemConnection(
            connection_id=worker.connection_id,
            system_id=adapter,
            display_name=worker.connection_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            python_executable=str(worker.python_executable),
            adapter_overrides=overrides,
        )
    )
    try:
        connection = service.products.get_connection(candidate.key)
    except FileNotFoundError:
        connection = service.products.save_connection(candidate)
    if connection.configuration_digest() != candidate.configuration_digest():
        raise ValueError("cannot replace an existing connection")
    system = service.system_resolver.plan_identity(
        connection.key,
        expected_adapter_id=adapter,
        runtime_model_selection=deployment.selection,
    )
    resolved = service.system_resolver.resolve(
        connection.key, runtime_model_selection=deployment.selection
    )
    routes = {
        name: {
            **config.models[name].model_dump(exclude_none=True),
            "artifact": deployment.models[name].model_dump(mode="json"),
        }
        for name in ("llm", "embedding")
        if name == "llm" or profile.retrieval_supported
    }
    health = probe_worker(
        service, resolved.provider, gateway_command(resolved.command, routes)
    )
    if (
        not health.ready
        or health.identity.system_id != adapter
        or health.identity.adapter_id != adapter
        or not _versioned(health.identity.adapter_version)
        or not _versioned(health.identity.system_version)
        or health.details.get("model_transport") != "gateway"
        or health.details.get("managed_models_digest") != digest_json(routes)
    ):
        raise ValueError("unverified Worker or model transport")
    if adapter == "lightrag":
        check_lightrag_target(overrides, health.details)
    pin = WorkerPin(
        system_digest=digest_json(system.model_dump(mode="json")),
        worker=health.identity,
        model_transport="gateway",
        required_models=tuple(
            f"{row['provider']}/{row['model']}@{row['revision']}"
            for row in routes.values()
        ),
    )
    return Arm(
        connection_id=connection.key,
        connection_digest=connection.configuration_digest(),
        system=system,
        pin=pin,
    )


def provision(service: PlatformService, config: Configuration) -> dict:
    service.home_access.require_managed()
    deployment = Deployment(
        protocol_version=config.protocol_version,
        selection=_selection(service, config),
        models={
            role: ModelArtifactIdentity(
                display_name=route.model,
                requested_ref=route.model,
                revision=route.revision,
                resolved_at=config.verified_at,
                resolver="gateway-operator",
                verified=True,
            )
            for role, route in config.models.items()
        },
        arms={},
    )
    for code in sorted(config.workers):
        deployment.arms[code] = _install(service, config, code, deployment)
    if config.protocol_version != DEVELOPMENT:
        protocol = protocol_by_version(config.protocol_version)
        first, second = (deployment.arms[name] for name in protocol.pair)
        if protocol.share_index and first.pin != second.pin:
            raise ValueError("paired context arms must use the same installation")
        if protocol.treatment == VERSION_TREATMENT and (
            first.pin.worker.system_version == second.pin.worker.system_version
            or first.system.installation_controls_digest
            != second.system.installation_controls_digest
        ):
            raise ValueError(
                "version study requires distinct builds with matching controls"
            )
    root = service.paths.product / "managed-pins"
    if root.is_symlink():
        raise ValueError("invalid managed pin directory")
    for arm in deployment.arms.values():
        path = root / f"{arm.pin.system_digest[7:]}.json"
        if path.is_symlink() or (
            path.exists()
            and WorkerPin.model_validate_json(path.read_bytes()) != arm.pin
        ):
            raise ValueError("existing Worker pin differs")
    for arm in deployment.arms.values():
        path = root / f"{arm.pin.system_digest[7:]}.json"
        if not path.exists():
            freeze_artifact(arm.pin, path)
    digest = artifact_digest(deployment)
    freeze_artifact(
        deployment, service.paths.home / "managed/deployments" / f"{digest[7:]}.json"
    )
    return {
        "deployment_digest": digest,
        "protocol_version": deployment.protocol_version,
        "workers": {
            code: {
                "worker_digest": arm.pin.worker_digest,
                "system_version": arm.pin.worker.system_version,
                "models": arm.pin.required_models,
            }
            for code, arm in deployment.arms.items()
        },
    }
