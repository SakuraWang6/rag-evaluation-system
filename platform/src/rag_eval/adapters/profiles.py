"""Trusted adapter manifests for discovery without importing a Worker package."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_CredentialKey = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*_API_KEY$")]
_Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$")]


class _AdapterDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: _Identifier
    display_name: str = Field(min_length=1)
    system_id: _Identifier
    adapter_id: _Identifier
    adapter_factory: str = Field(pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
    default_logical_endpoint: str = "ollama.local"
    docker_image: str | None = Field(default=None, min_length=1)
    query_modes: tuple[str, ...] = Field(min_length=1)
    query_timeout_min_seconds: int | None = Field(default=None, ge=1)
    model_binding: Literal["independent", "shared_ollama", "worker_managed"]
    retrieval_supported: bool = True
    offline_bindings: tuple[Literal["deterministic", "deterministic_hash"], ...] = ()
    managed_credential_keys: tuple[_CredentialKey, ...] = ()
    direct_service_supported: bool = False
    direct_service_credential_key: _CredentialKey | None = None

    @model_validator(mode="after")
    def validate_capabilities(self) -> _AdapterDeclaration:
        if self.model_binding != "independent" and (
            self.offline_bindings or not self.retrieval_supported
        ):
            raise ValueError("optional model roles require independent bindings")
        if (self.model_binding == "worker_managed") != (
            self.default_logical_endpoint == "worker.managed"
        ):
            raise ValueError(
                "worker-managed models require the worker.managed logical endpoint"
            )
        if self.direct_service_credential_key and not self.direct_service_supported:
            raise ValueError("a direct credential requires direct service support")
        if self.direct_service_credential_key in self.managed_credential_keys:
            raise ValueError("managed and service credentials must be distinct")
        if len(set(self.managed_credential_keys)) != len(self.managed_credential_keys):
            raise ValueError("duplicate managed credential")
        return self

    def credential_keys(self, mode: str) -> tuple[str, ...]:
        if mode == "direct_service":
            key = self.direct_service_credential_key
            return (key,) if key else ()
        return self.managed_credential_keys

    @property
    def all_credential_keys(self) -> tuple[str, ...]:
        # Saved references survive switching mode, but only the selected
        # mode's keys may be supplied by the client or forwarded to a Worker.
        return self.managed_credential_keys + self.credential_keys("direct_service")


class _ProfileVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    defaults: dict[str, dict[str, Any]]

    @model_validator(mode="after")
    def validate_defaults(self) -> _ProfileVersion:
        if set(self.defaults) != {"adapter_config", "query_config", "metric_config"}:
            raise ValueError(
                "profile defaults must contain adapter_config, query_config, metric_config"
            )
        return self


class SystemProfile(_AdapterDeclaration, _ProfileVersion):
    """One resolved profile, including the capabilities used for admission."""

    def uses_platform_models(self, mode: str) -> bool:
        return mode == "managed_worker" and self.model_binding != "worker_managed"

    def identity_payload(self) -> dict[str, Any]:
        # Preserve the immutable digests of profiles published before these flags.
        payload = self.model_dump(mode="json")
        if self.retrieval_supported:
            payload.pop("retrieval_supported")
        if not self.offline_bindings:
            payload.pop("offline_bindings")
        return payload

    def validate_mode(self, mode: str, provider: str) -> None:
        if mode == "direct_service" and not self.direct_service_supported:
            raise ValueError(
                "the selected profile does not support direct service mode"
            )
        if provider == "docker" and self.docker_image is None:
            raise ValueError("the selected profile has no Docker image")


class _ManifestVersion(_ProfileVersion):
    # A newer target can expose more modes without changing the identities
    # of already-published profiles.
    query_modes: tuple[str, ...] | None = Field(default=None, min_length=1)


class AdapterManifest(_AdapterDeclaration):
    versions: tuple[_ManifestVersion, ...] = Field(min_length=1)

    def profiles(self) -> list[SystemProfile]:
        declaration = self.model_dump(exclude={"versions"})
        profiles = []
        for version in self.versions:
            modes = version.query_modes or self.query_modes
            if not set(modes).issubset(self.query_modes):
                raise ValueError("version declares modes outside adapter capabilities")
            profiles.append(
                SystemProfile.model_validate(
                    {**declaration, **version.model_dump(exclude_none=True)}
                )
            )
        return profiles


def _manifests() -> list[Path]:
    sources = sorted(Path(__file__).with_name("manifests").glob("*.json"))
    extra = os.environ.get("RAG_EVAL_ADAPTER_MANIFEST_DIR")
    if extra:
        directory = Path(extra).expanduser()
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError(
                "RAG_EVAL_ADAPTER_MANIFEST_DIR must be an absolute directory"
            )
        sources.extend(sorted(directory.glob("*.json")))
    return sources


class SystemProfileRegistry:
    """Take one startup snapshot shared by the API, resolver and Docker provider."""

    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str], SystemProfile] = {}
        self._images: dict[str, str] = {}
        seen: set[tuple[str, str]] = set()
        for source in _manifests():
            manifest = AdapterManifest.model_validate_json(source.read_bytes())
            # A profile selects the interpreter, a system owns a connection,
            # and an adapter selects the image. Never allow plugins to shadow
            # these identities (including normalized interpreter variable names).
            for name, value in (
                ("profile_id", manifest.profile_id.replace("-", "_")),
                ("system_id", manifest.system_id),
                ("adapter_id", manifest.adapter_id),
            ):
                if (name, value) in seen:
                    raise ValueError(f"duplicate {name} {value!r} in {source.name}")
                seen.add((name, value))
            if manifest.docker_image:
                self._images[manifest.adapter_id] = manifest.docker_image
            for profile in manifest.profiles():
                key = profile.profile_id, profile.profile_version
                if key in self._profiles:
                    raise ValueError(
                        f"duplicate profile version {key} in {source.name}"
                    )
                self._profiles[key] = profile

    @property
    def docker_images(self) -> dict[str, str]:
        return dict(self._images)

    def list(self) -> list[SystemProfile]:
        # New configuration surfaces may safely use the first version for a
        # profile, while saved connections remain pinned to their exact
        # immutable version.
        return sorted(
            self._profiles.values(),
            key=lambda item: (
                item.display_name.casefold(),
                tuple(-part for part in _semantic_version(item.profile_version)),
            ),
        )

    def get(self, profile_id: str, profile_version: str) -> SystemProfile:
        try:
            return self._profiles[(profile_id, profile_version)]
        except KeyError as exc:
            raise FileNotFoundError(
                f"unknown system profile {profile_id}@{profile_version}"
            ) from exc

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
