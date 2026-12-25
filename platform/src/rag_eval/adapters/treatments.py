"""Resolve which verified adapter and query settings reach the requested operation."""

from __future__ import annotations

import json
from typing import Any

from rag_eval.adapters.generation import (
    BASELINE_INSTRUCTIONS,
    GenerationModel,
    GenerationOptions,
)
from rag_eval.runs.plans import NativeQueryConfigV2

_QUERY_LIMITS = {"retrieval_candidate_k", "final_context_k", "max_context_tokens"}
_RAG_ANYTHING_LIMITS = {
    "top_k": "retrieval_candidate_k",
    "chunk_top_k": "final_context_k",
}


# These built-in controls are copied verbatim to the Worker receipt. A
# third-party adapter can instead declare its own controls in the spec.
BUILTIN_CONTROLS = {
    "lightrag": {
        "enable_rerank",
        "max_entity_tokens",
        "max_relation_tokens",
        "protected_text_tokens",
        "ranking_strategy",
        "exact_id_types",
        "table_preceding_context",
        "table_structured_envelope",
        "table_view",
        "table_row_view",
        "entity_extraction_instruction_profile",
    },
    "hybrid-rag": {
        "enable_rerank",
        "chunk_size",
        "chunk_overlap",
        "rrf_k",
        "rerank_binding",
    },
}

# Reflecting an arbitrary input in effective_config does not establish that
# it affects the query. New treatment families need an execution rule here.
_COMMON_FIELDS = {"query_mode", "model", "generation"}
_NATIVE_FIELDS = {
    "lightrag": BUILTIN_CONTROLS["lightrag"]
    | _QUERY_LIMITS
    | {"context_policy", "chunking", "rerank_model"},
    "hybrid-rag": BUILTIN_CONTROLS["hybrid-rag"] | {"rerank_model"},
    "closed-book": set(),
    "rag-anything": {
        "parser",
        "parse_method",
        "chunking",
        "top_k",
        "chunk_top_k",
        "max_context_tokens",
        "enable_image_processing",
        "enable_table_processing",
        "enable_equation_processing",
        "enable_vlm_query",
    },
}
_COMMON_CONTROLS = _QUERY_LIMITS | {
    "context_policy",
    "protected_text_tokens",
    "max_entity_tokens",
    "max_relation_tokens",
    "enable_rerank",
    "temperature",
    "sampling",
    "chunk_size",
    "chunk_overlap",
    "rrf_k",
}


def is_pinned_version(version: object) -> bool:
    """Reject moving labels and unavailable version placeholders."""
    return bool(
        isinstance(version, str)
        and version
        and not any(char.isspace() for char in version)
        and version.casefold()
        not in {
            "unversioned",
            "unknown",
            "latest",
            "main",
            "head",
            "dev",
            "none",
            "n/a",
            "master",
        }
    )


def distinct_values(values: list[Any]) -> bool:
    """Check for a value change in JSON, independent of numeric spelling."""
    # Convert tuples to wire arrays and reject NaN and infinities. Python
    # equality is deliberately conservative about 0 vs False and 1 vs True.
    try:
        first, *rest = json.loads(json.dumps(values, allow_nan=False))
    except (TypeError, ValueError):
        return False
    return all(item is not None for item in values) and any(
        item != first for item in rest
    )


def _generation_target(config: dict[str, Any]) -> tuple[str, str]:
    model = config.get("model", {})
    if not isinstance(model, dict):
        raise TypeError("invalid generation model")
    return GenerationModel.model_validate(
        {key: model[key] for key in GenerationModel.model_fields if key in model}
    ).query_target


def _active_models(
    adapter: str, config: dict[str, Any], query: NativeQueryConfigV2
) -> dict[str, Any]:
    """Ignore unused fallbacks and names that never select a model."""
    active = {}
    binding, name = _generation_target(config)
    if query.generate_answer:
        active["chat"] = (binding, name if binding != "deterministic" else None)
    if adapter == "hybrid-rag":
        model = config["model"]
        binding = model.get("embedding_binding")
        active["embedding"] = (
            binding,
            model.get("embedding_model") if binding != "deterministic_hash" else None,
        )
    return active


def _generation_options(
    adapter: str, config: dict[str, Any], query: NativeQueryConfigV2
) -> dict[str, Any] | None:
    if not query.generate_answer:
        return None
    defaults = config.get("generation", {})
    if adapter in BASELINE_INSTRUCTIONS:
        if _generation_target(config)[0] == "deterministic":
            return None
        return (
            GenerationOptions.model_validate(defaults)
            .for_query(adapter, query.generation_options)
            .model_dump(exclude_none=True)
        )
    if adapter not in {"lightrag", "rag-anything"}:
        options = {**defaults, **query.generation_options}
        if options.keys() - GenerationOptions.model_fields.keys() - {"response_type"}:
            return None
        return options

    # These Workers bind sampling during prepare. LightRAG also ignores a
    # null sampling override and sends only non-null prompt/format options.
    overrides = query.generation_options.copy()
    for name in ("temperature", "seed"):
        fixed = defaults.get(name)
        option = overrides.pop(name, fixed)
        if option != fixed and not (adapter == "lightrag" and option is None):
            return None
    options = {**defaults, **overrides}
    if adapter == "lightrag" and options.keys() - {
        "user_prompt",
        "response_type",
        "temperature",
        "seed",
    }:
        return None
    return {key: value for key, value in options.items() if value is not None}


def _rerank_value(adapter: str, config: dict[str, Any], key: str, value: Any) -> Any:
    if config.get("enable_rerank") is not True:
        return None
    if adapter == "hybrid-rag":
        # Both remote bindings issue the same rerank request.
        lexical = config.get("rerank_binding", "lexical_overlap") == "lexical_overlap"
        if key == "rerank_binding":
            return "lexical" if lexical else "remote"
        if lexical:
            return None
    return value


def applied_value(
    adapter: str,
    config: dict[str, Any],
    query: NativeQueryConfigV2,
    factor: str,
    value: Any,
    varied: set[str],
    *,
    gateway: bool = False,
) -> Any:
    """Return the setting used by the query, or None for an inactive treatment."""
    scope, _, key = factor.partition(".")
    if scope == "query":
        if key in _QUERY_LIMITS and adapter == "closed-book":
            return None
        name, _, option = key.partition(".")
        if name != "generation_options":
            return value
        options = _generation_options(adapter, config, query)
        return options.get(option) if options and option else options

    if key not in _COMMON_FIELDS and key not in _NATIVE_FIELDS.get(
        adapter, _COMMON_CONTROLS
    ):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    limit = _RAG_ANYTHING_LIMITS.get(key, key) if adapter == "rag-anything" else key
    if limit in _QUERY_LIMITS and adapter in {"lightrag", "rag-anything", "hybrid-rag"}:
        return value if type(value) is int and value == getattr(query, limit) else None
    if adapter == "lightrag":
        if key == "exact_id_types":
            if not isinstance(value, list) or not all(
                isinstance(v, str) for v in value
            ):
                return None
            return sorted({prefix.upper() for prefix in value})
        if (
            key
            in {
                "max_entity_tokens",
                "max_relation_tokens",
                "entity_extraction_instruction_profile",
            }
            and config.get("query_mode", "naive") == "naive"
        ):
            return None
        if key == "generation" and varied & {"temperature", "seed"} and not gateway:
            model = config.get("model", {})
            if not isinstance(model, dict):
                return None
            binding = model.get("query_llm_binding") or model.get("llm_binding")
            if str(binding).casefold() != "ollama":
                return None
    if key == "model" and adapter in BASELINE_INSTRUCTIONS:
        return _active_models(adapter, config, query)
    if key in {"rerank_model", "rerank_binding"} and adapter in {
        "lightrag",
        "hybrid-rag",
    }:
        return _rerank_value(adapter, config, key, value)
    if key == "generation":
        options = _generation_options(adapter, config, query)
        # Only fields that actually vary must survive the query unchanged.
        if (
            not options
            or not varied
            or any(options.get(name) != value.get(name) for name in varied)
        ):
            return None
        return options
    if key in query.generation_options and query.generation_options[key] != value:
        return None
    if key == "temperature" and _generation_options(adapter, config, query) is None:
        return None
    return value
