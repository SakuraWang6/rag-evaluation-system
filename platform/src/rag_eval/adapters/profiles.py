"""Trusted adapter manifests for discovery without importing a Worker package."""

from __future__ import annotations

import os
from functools import cache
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

    def validate_mode(self, mode: str, provider: str) -> None:
        if mode == "direct_service" and not self.direct_service_supported:
            raise ValueError(
                "the selected profile does not support direct service mode"
            )
        if provider == "docker" and self.docker_image is None:
            raise ValueError("the selected profile has no Docker image")


class _ManifestVersion(_ProfileVersion):
    # A version may implement a subset of the adapter's query modes.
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


@cache
def _bundled_manifests() -> tuple[tuple[Path, AdapterManifest], ...]:
    sources = sorted(Path(__file__).with_name("manifests").glob("*.json"))
    return tuple(
        (path, AdapterManifest.model_validate_json(path.read_bytes()))
        for path in sources
    )


def requires_product_profile(
    system_id: str, adapter_id: str, adapter_factory: str
) -> bool:
    """Bundled Workers use their versioned profile even with the product UI disabled."""
    # The Workers re-export their factory at the package root. Reserve the
    # package, without importing a Worker or executing an untrusted factory.
    package = adapter_factory.partition(":")[0].partition(".")[0]
    return any(
        system_id == manifest.system_id
        or adapter_id == manifest.adapter_id
        or package == manifest.adapter_factory.partition(":")[0].partition(".")[0]
        for _, manifest in _bundled_manifests()
    )


def _manifests() -> list[tuple[Path, AdapterManifest]]:
    sources = list(_bundled_manifests())
    extra = os.environ.get("RAG_EVAL_ADAPTER_MANIFEST_DIR")
    if extra:
        directory = Path(extra).expanduser()
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError(
                "RAG_EVAL_ADAPTER_MANIFEST_DIR must be an absolute directory"
            )
        for path in sorted(directory.glob("*.json")):
            manifest = AdapterManifest.model_validate_json(path.read_bytes())
            if requires_product_profile(
                manifest.system_id, manifest.adapter_id, manifest.adapter_factory
            ):
                raise ValueError(
                    f"cannot replace a bundled product profile in {path.name}"
                )
            sources.append((path, manifest))
    return sources


class SystemProfileRegistry:
    """Take one startup snapshot shared by the API, resolver and Docker provider."""

    def __init__(self) -> None:
        self._profiles: dict[tuple[str, str], SystemProfile] = {}
        self._images: dict[str, str] = {}
        seen: set[tuple[str, str]] = set()
        for source, manifest in _manifests():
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
