"""Check installed target capabilities before staging documents or asking questions."""

from __future__ import annotations

import re
from typing import Any


def check_lightrag_target(config: dict[str, Any], details: dict[str, Any]) -> None:
    expected = config.get("expected_target_source_digest")
    observed = details.get("target_source_digest")
    if expected is not None and expected != observed:
        raise ValueError(
            "LightRAG target source digest differs from the selected version"
        )
    mode = config.get("query_mode", "naive")
    if mode == "naive":
        return
    policy = config.get("context_policy", "native")
    required = {
        "query_modes": mode,
        "context_policies": policy,
        "stage_trace_modes": mode,
    }
    if policy == "protected_text_kg":
        required["protected_text_modes"] = mode
    capabilities = details.get("evaluation_capabilities")
    if not isinstance(capabilities, dict) or not capabilities:
        raise ValueError(f"unverified LightRAG {mode} capabilities")
    for key, value in required.items():
        values = capabilities.get(key)
        if not isinstance(values, list) or value not in values:
            raise ValueError(f"missing LightRAG {mode} capability {key}={value}")
    if capabilities.get("trace_schema_version") != "1.2":
        raise ValueError(f"missing LightRAG {mode} stage trace 1.2")
    if not isinstance(observed, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", observed
    ):
        raise ValueError("unverified LightRAG target source version")
