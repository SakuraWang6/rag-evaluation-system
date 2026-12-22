from __future__ import annotations

import hashlib
from pathlib import Path

from rag_eval_lightrag_adapter.adapter import (
    build_server_environment,
    redact_runtime_endpoints_in_log,
    resolve_config,
    runtime_log_redactions,
    safe_runtime_identity,
)


def test_binding_api_keys_reach_child_environment_but_not_runtime_identity(
    tmp_path: Path,
    monkeypatch,
) -> None:
    secrets = {
        "LLM_BINDING_API_KEY": "generation-private",
        "QUERY_LLM_BINDING_API_KEY": "query-private",
        "EMBEDDING_BINDING_API_KEY": "embedding-private",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LLM_BINDING_HOST", "https://models.example.invalid/v1")

    environment = build_server_environment(resolve_config({}), tmp_path)
    identity = safe_runtime_identity(environment)
    redactions = runtime_log_redactions(environment)

    for key, value in secrets.items():
        assert environment[key] == value
        assert key.lower() not in identity
        assert value not in repr(identity)
        assert hashlib.sha256(value.encode()).hexdigest() not in repr(identity)
        assert value in redactions

    log_path = tmp_path / "server.log"
    endpoint = environment["LLM_BINDING_HOST"]
    log_path.write_text(
        "argv=['--api-key', 'generation-private']\n"
        "RuntimeError: query-private at "
        f"{endpoint}\nembedding-private",
        encoding="utf-8",
    )
    redact_runtime_endpoints_in_log(log_path, redactions)
    sanitized = log_path.read_text(encoding="utf-8")
    assert all(value not in sanitized for value in secrets.values())
    assert all(
        hashlib.sha256(value.encode()).hexdigest() not in sanitized
        for value in secrets.values()
    )
    assert endpoint not in sanitized
    assert sanitized.count("[redacted runtime value]") == 4
