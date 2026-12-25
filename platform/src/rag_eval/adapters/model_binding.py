"""Translate an adapter's model policy into frozen identities and launch requirements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rag_eval.adapters.profiles import SystemProfile
from rag_eval.contracts.run import RuntimeModelSelection


@dataclass(frozen=True, slots=True)
class ModelReadinessRequirement:
    role: str
    binding: str
    model: str
    endpoint: str
    api_key: str | None = None


def validate_selection(
    profile: SystemProfile,
    mode: str,
    selection: RuntimeModelSelection | None,
) -> None:
    if selection is None:
        return
    if not profile.uses_platform_models(mode):
        raise ValueError("this connection cannot claim Platform-owned runtime models")
    if profile.model_binding == "shared_ollama" and (
        selection.generation.provider_kind != "ollama"
        or selection.embedding.provider_kind != "ollama"
        or selection.generation.provider_id != selection.embedding.provider_id
    ):
        raise ValueError(
            f"{profile.display_name} requires generation and embedding from one Ollama provider"
        )


def bind_adapter_models(
    adapter: dict[str, Any],
    profile: SystemProfile,
    mode: str,
    selection: RuntimeModelSelection | None,
) -> None:
    """Update the merged draft only. Endpoint URLs and credentials stay at launch."""
    validate_selection(profile, mode, selection)
    if not profile.uses_platform_models(mode):
        adapter.pop("model", None)
        return

    model = adapter.get("model", {})
    if not isinstance(model, dict) or (not model and selection is None):
        if profile.retrieval_supported:
            raise ValueError("generation model and embedding model are required")
        raise ValueError("generation model is required")
    if selection is not None:
        model = model.copy()
        model["llm_model"] = selection.generation.model
        if profile.retrieval_supported:
            model["embedding_model"] = selection.embedding.model
        if profile.model_binding == "shared_ollama":
            model["binding"] = "ollama"
        else:
            generation = (
                "ollama" if selection.generation.provider_kind == "ollama" else "openai"
            )
            model.update(
                llm_binding=generation,
                query_llm_binding=generation,
                query_llm_model=selection.generation.model,
            )
            if profile.retrieval_supported:
                model["embedding_binding"] = (
                    "ollama" if selection.embedding.provider_kind == "ollama" else "openai"
                )
        adapter["model"] = model
    required = {"llm_model": "generation model"}
    if profile.retrieval_supported:
        required["embedding_model"] = "embedding model"
    missing = [
        label
        for key, label in required.items()
        if not isinstance(model.get(key), str) or not model[key].strip()
    ]
    if missing:
        raise ValueError(f"missing required {', '.join(missing)}")


def model_probes(
    profile: SystemProfile,
    mode: str,
    adapter: dict[str, Any],
    environment: dict[str, str],
) -> tuple[ModelReadinessRequirement | None, ModelReadinessRequirement | None]:
    """Convert a profile's model fields into independent, role-specific checks."""
    if not profile.uses_platform_models(mode):
        return None, None
    model = adapter.get("model")
    if not model or not isinstance(model, dict):
        raise ValueError("system profile does not declare runtime models")
    if profile.model_binding == "shared_ollama":
        binding = str(model.get("binding") or "ollama")
        endpoint = str(model.get("host") or environment.get("OLLAMA_HOST") or "")
        generation = ModelReadinessRequirement(
            "generation", binding, str(model.get("llm_model") or ""), endpoint
        )
        embedding = ModelReadinessRequirement(
            "embedding", binding, str(model.get("embedding_model") or ""), endpoint
        )
    else:
        generation = ModelReadinessRequirement(
            role="generation",
            binding=str(
                model.get("query_llm_binding")
                or model.get("llm_binding")
                or environment.get("QUERY_LLM_BINDING")
                or environment.get("LLM_BINDING")
                or ""
            ),
            model=str(
                model.get("query_llm_model")
                or model.get("llm_model")
                or environment.get("QUERY_LLM_MODEL")
                or environment.get("LLM_MODEL")
                or ""
            ),
            endpoint=str(
                model.get("query_llm_host")
                or model.get("llm_host")
                or environment.get("QUERY_LLM_BINDING_HOST")
                or environment.get("LLM_BINDING_HOST")
                or ""
            ),
            api_key=environment.get("QUERY_LLM_BINDING_API_KEY")
            or environment.get("LLM_BINDING_API_KEY"),
        )
        embedding = ModelReadinessRequirement(
            role="embedding",
            binding=str(
                model.get("embedding_binding")
                or environment.get("EMBEDDING_BINDING")
                or ""
            ),
            model=str(
                model.get("embedding_model") or environment.get("EMBEDDING_MODEL") or ""
            ),
            endpoint=str(
                model.get("embedding_host")
                or environment.get("EMBEDDING_BINDING_HOST")
                or ""
            ),
            api_key=environment.get("EMBEDDING_BINDING_API_KEY"),
        )
    if not profile.retrieval_supported:
        embedding = None
    if generation.binding == "deterministic" and generation.binding in profile.offline_bindings:
        generation = None
    if (
        embedding is not None and embedding.binding == "deterministic_hash"
        and embedding.binding in profile.offline_bindings
    ):
        embedding = None
    missing = [
        f"{probe.role} {name}"
        for probe in (generation, embedding)
        if probe is not None
        for name in ("binding", "model", "endpoint")
        if not getattr(probe, name).strip()
    ]
    if missing:
        raise ValueError("connection readiness is missing " + ", ".join(missing))
    return generation, embedding
