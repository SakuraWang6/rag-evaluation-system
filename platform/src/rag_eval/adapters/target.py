"""Check installed target capabilities before staging documents or asking questions."""

from __future__ import annotations

import re
from typing import Any

from rag_eval.adapters.profiles import SystemProfile


def validate_query_policy(
    adapter_id: str,
    config: dict[str, Any],
    query: dict[str, Any],
    *,
    profile: SystemProfile | None,
    connection_mode: str,
) -> None:
    """Apply manifest limits and the adapter's policy to the final settings."""
    if profile is not None:
        mode = config.get(
            "query_mode", profile.defaults["adapter_config"].get("query_mode")
        )
        if (
            "query_mode" in config or mode is not None
        ) and mode not in profile.query_modes:
            raise ValueError("query mode is not supported by the selected adapter")
    if adapter_id != "lightrag":
        return
    _validate_lightrag_policy(config, query, direct=connection_mode == "direct_service")


def _validate_lightrag_policy(
    config: dict[str, Any], query: dict[str, Any], *, direct: bool
) -> None:
    mode = config.get("query_mode", "naive")
    if mode not in ("naive", "mix", "local", "global", "hybrid"):
        raise ValueError("unsupported LightRAG query mode")
    policy = config.get("context_policy", "native")
    if policy not in ("native", "protected_text_kg"):
        raise ValueError("unsupported LightRAG context policy")
    if policy == "protected_text_kg" and mode == "naive":
        raise ValueError("LightRAG protected_text_kg is unavailable in naive mode")
    reserved = config.get("protected_text_tokens")
    if reserved is not None:
        if policy != "protected_text_kg":
            raise ValueError(
                "LightRAG protected_text_tokens requires protected_text_kg"
            )
        for source in (config, query):
            budget = source.get("max_context_tokens")
            if (
                type(reserved) is not int
                or type(budget) is not int
                or not 1 <= reserved <= budget <= 1_000_000
            ):
                raise ValueError(
                    "LightRAG protected_text_tokens must fit both the adapter and query "
                    "max_context_tokens"
                )
    pin = config.get("expected_target_source_digest")
    if pin is not None:
        if direct:
            raise ValueError("a direct LightRAG service cannot verify a source digest")
        if not isinstance(pin, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", pin):
            raise ValueError("invalid LightRAG target source digest")


def check_lightrag_target(
    config: dict[str, Any], details: dict[str, Any], *, direct: bool = False
) -> None:
    expected = config.get("expected_target_source_digest")
    observed = details.get("target_source_digest")
    if expected is not None and expected != observed:
        raise ValueError(
            "LightRAG target source digest differs from the selected version"
        )
    mode = config.get("query_mode", "naive")
    policy = config.get("context_policy", "native")
    capabilities = details.get("evaluation_capabilities", {})
    if mode == "naive" and policy == "native" and capabilities == {}:
        return
    required = {"query_modes": mode, "context_policies": policy}
    if mode != "naive" and not direct:
        required["stage_trace_modes"] = mode
    if policy == "protected_text_kg":
        required["protected_text_modes"] = mode
    if not isinstance(capabilities, dict) or not capabilities:
        raise ValueError(f"unverified LightRAG {mode} capabilities")
    for key, value in required.items():
        values = capabilities.get(key)
        if (
            not isinstance(values, list)
            or not all(isinstance(item, str) for item in values)
            or value not in values
        ):
            raise ValueError(f"missing LightRAG {mode} capability {key}={value}")
    if direct or mode == "naive":
        return
    if capabilities.get("trace_schema_version") != "1.2":
        raise ValueError(f"missing LightRAG {mode} stage trace 1.2")
    if not isinstance(observed, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", observed
    ):
        raise ValueError("unverified LightRAG target source version")
