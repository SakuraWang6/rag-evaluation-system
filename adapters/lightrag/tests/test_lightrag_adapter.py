from __future__ import annotations

import json
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import rag_eval_lightrag_adapter.adapter as adapter_module
from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.contracts.native import OriginalDocumentV2, ResolvedAdapterConfigV2
from rag_eval.runs.plans import digest_json
from rag_eval_lightrag_adapter.adapter import (
    LightRAGAdapter,
    QUERY_RESPONSE_GRACE_SECONDS,
    build_server_environment,
    exact_ollama_model_digest,
    exception_diagnostic,
    generation_payload,
    ingestion_identity,
    normalize_ollama_digest,
    redact_runtime_endpoints_in_logs,
    resolve_config,
    safe_runtime_identity,
    safe_source_name,
)


class FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, str]:
        return {"track_id": "track-1"}


class CapturingClient:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    async def post(self, path: str, **kwargs):
        self.requests.append({"path": path, **kwargs})
        return FakeResponse()


@pytest.mark.asyncio
async def test_health_fails_closed_when_lightrag_server_dependency_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        adapter_module.subprocess,
        "run",
        lambda *_args, **_kwargs: Mock(returncode=1),
    )

    report = await LightRAGAdapter().health()

    assert report.status == "missing_dependency"
    assert report.ready is False
    assert report.details == {
        "prepared": False,
        "required_module": "lightrag.api.lightrag_server",
    }


def test_ollama_bare_digest_is_normalized_for_formal_model_lock() -> None:
    bare = "0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0"

    assert normalize_ollama_digest(bare) == f"sha256:{bare}"
    assert normalize_ollama_digest(f"sha256:{bare}") == f"sha256:{bare}"
    assert normalize_ollama_digest("not-a-digest") is None


def test_message_less_transport_error_is_never_reported_as_empty() -> None:
    class ReadTimeout(Exception):
        pass

    assert exception_diagnostic(ReadTimeout()) == "ReadTimeout: <no message>"


def test_ollama_resolver_requires_an_exact_requested_tag() -> None:
    rows = [
        {"name": "qwen3:8b", "digest": "eight"},
        {"name": "qwen3:4b-instruct", "digest": "four"},
    ]

    assert exact_ollama_model_digest(rows, "qwen3:4b-instruct") == "four"
    assert exact_ollama_model_digest(rows, "qwen3") is None


@pytest.mark.parametrize("version", ["1.0.0", "1.0.1", "1.0.2", "1.1.0"])
def test_published_profiles_load_with_native_naive_defaults(version: str) -> None:
    profile = SystemProfileRegistry().get("lightrag", version)
    config = resolve_config(profile.defaults["adapter_config"])
    assert config.query_mode == "naive" and config.context_policy == "native"
    assert config.protected_text_tokens is None and config.process_options == "!"
    assert config.max_context_tokens == profile.defaults["query_config"]["max_context_tokens"]
    assert config.generation.user_prompt == (
        profile.defaults["adapter_config"]["generation"].get("user_prompt")
    )


def test_legacy_profile_preserves_original_defaults(tmp_path) -> None:
    config = resolve_config({})
    environment = build_server_environment(config, tmp_path)

    assert config.profile == "legacy"
    assert config.ranking_strategy == "none"
    assert config.exact_id_types == []
    assert environment["LIGHTRAG_EXACT_ID_TYPES"] == ""
    assert environment["LIGHTRAG_RANKING_STRATEGY"] == "none"
    assert environment["LIGHTRAG_TABLE_PRECEDING_CONTEXT"] == "0"
    assert environment["ENTITY_EXTRACTION_INSTRUCTION_PROFILE"] == "legacy"
    assert environment["LIGHTRAG_KV_STORAGE"] == "JsonKVStorage"
    assert environment["LIGHTRAG_VECTOR_STORAGE"] == "NanoVectorDBStorage"
    assert environment["RERANK_BINDING"] == "null"
    assert environment["OLLAMA_LLM_NUM_CTX"] == "32768"
    assert environment["QUERY_OLLAMA_LLM_NUM_CTX"] == "32768"


def test_query_deadline_is_shared_with_lightrag_query_llm(tmp_path) -> None:
    assert resolve_config({}).query_timeout_seconds == 300
    config = resolve_config({"query_timeout_seconds": 360})
    environment = build_server_environment(config, tmp_path)

    assert config.query_timeout_seconds == 360
    assert environment["QUERY_LLM_TIMEOUT"] == "360"


def test_generation_payload_applies_frozen_concise_answer_instructions() -> None:
    user_prompt = (
        "Answer directly in at most one or two concise sentences and do not add "
        "unrelated details."
    )
    response_type = "A direct short answer"
    config = resolve_config(
        {
            "generation": {
                "user_prompt": user_prompt,
                "response_type": response_type,
            }
        }
    )

    assert generation_payload(config, {}) == {
        "user_prompt": user_prompt,
        "response_type": response_type,
    }


@pytest.mark.asyncio
async def test_query_transport_keeps_only_a_fixed_result_return_grace() -> None:
    adapter = LightRAGAdapter()
    adapter._config = resolve_config({"query_timeout_seconds": 360})
    adapter._server = Mock()
    adapter._server.poll.return_value = None
    client = CapturingClient()
    adapter._client = client  # type: ignore[assignment]

    await adapter._post_json("/query", {"query": "fixture"})

    assert client.requests[0]["timeout"] == 360 + QUERY_RESPONSE_GRACE_SECONDS


def test_structured_profile_is_explicit_and_effective(tmp_path) -> None:
    config = resolve_config({"profile": "structured"})
    environment = build_server_environment(config, tmp_path)

    assert config.ranking_strategy == "structured"
    assert config.exact_id_types == ["FACT", "EQ", "REF"]
    assert environment["LIGHTRAG_TABLE_PRECEDING_CONTEXT"] == "1"
    assert environment["ENTITY_EXTRACTION_INSTRUCTION_PROFILE"] == "structured_fidelity"


def test_explicit_values_override_profile_defaults() -> None:
    config = resolve_config(
        {
            "profile": "structured",
            "ranking_strategy": "none",
            "exact_id_types": [],
            "table_preceding_context": False,
        }
    )
    assert config.ranking_strategy == "none"
    assert config.exact_id_types == []
    assert config.table_preceding_context is False


def test_capabilities_claim_object_provenance_and_prompt_trace() -> None:
    document = OriginalDocumentV2(
        document_id="doc",
        source_path="source.docx",
        source_sha256="a" * 64,
        original_name="source.docx",
        canonical_catalog_path="canonical.jsonl",
        canonical_catalog_sha256="b" * 64,
    )
    source, _runtime, observation = adapter_module.build_prepared_identities(
        document=document,
        runtime_config=resolve_config({}).model_dump(mode="json"),
        system_version="fixture",
        adapter_version=adapter_module.ADAPTER_VERSION,
    )

    assert source.document_id == "doc"
    assert observation.capabilities.candidate_retrieval
    assert observation.capabilities.ranked_retrieval
    assert observation.capabilities.final_context
    assert observation.capabilities.prompt_trace
    assert observation.capabilities.provenance


def test_source_name_is_safe_and_deterministic() -> None:
    first = safe_source_name(3, "../../gold.json")
    assert first == safe_source_name(3, "../../gold.json")
    assert "/" not in first
    assert first.endswith(".txt")


def test_index_identity_changes_with_chunk_or_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = ingestion_identity(resolve_config({}))
    chunked = ingestion_identity(
        resolve_config(
            {
                "chunking": {
                    "chunk_token_size": 600,
                    "chunk_overlap_token_size": 50,
                }
            }
        )
    )
    monkeypatch.setenv("EMBEDDING_MODEL", "different-embedding")
    embedded = ingestion_identity(resolve_config({}))

    assert baseline != chunked
    assert baseline != embedded


def test_server_environment_ignores_unregistered_experimental_shell_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("LIGHTRAG_EXACT_ID_TYPES", "TBL,FIG")
    monkeypatch.setenv("LIGHTRAG_TABLE_VIEW", "1")
    monkeypatch.setenv("LIGHTRAG_RANKING_STRATEGY", "structured")

    environment = build_server_environment(resolve_config({}), tmp_path)

    assert environment["LIGHTRAG_EXACT_ID_TYPES"] == ""
    assert environment["LIGHTRAG_TABLE_VIEW"] == "0"
    assert environment["LIGHTRAG_RANKING_STRATEGY"] == "none"
    assert environment["ENABLE_LLM_CACHE"] == "0"


def test_server_ignores_external_sources_and_uses_only_explicit_tokenizer_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "unrelated-code"))
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    config = resolve_config({})
    environment = build_server_environment(config, tmp_path)
    assert "PYTHONPATH" not in environment
    assert "TIKTOKEN_CACHE_DIR" not in environment
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    assert build_server_environment(config, tmp_path)["TIKTOKEN_CACHE_DIR"] == str(tmp_path)


def test_managed_worker_reports_the_installed_git_commit_without_scanning_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = "ab" * 20
    package = SimpleNamespace(
        version="1.5.7",
        read_text=lambda _: json.dumps({
            "url": "https://user:private@example.invalid/target",
            "vcs_info": {"vcs": "git", "requested_revision": "release", "commit_id": commit},
        }),
    )
    monkeypatch.setenv("RAG_EVAL_CONNECTION_MODE", "managed_worker")
    monkeypatch.setattr(metadata, "distribution", lambda name: package)
    monkeypatch.setattr(
        adapter_module.subprocess, "run", lambda *a, **k: pytest.fail("unexpected process")
    )
    definition = adapter_module.create_worker_definition()
    assert definition.identity.system_version == f"1.5.7+git.{commit}"
    identity = adapter_module.code_identity()
    assert identity["lightrag"] == {"package_version": "1.5.7", "git_commit": commit}
    assert "private" not in str(identity)

    for missing in (
        None,
        "malformed-json",
        '{"dir_info": {"editable": true}, "url": "file:///private"}',
        '{"vcs_info": {"vcs": "git", "commit_id": "main"}}',
    ):
        package.read_text = lambda _, value=missing: value
        assert adapter_module.system_version() == "1.5.7"
        assert adapter_module.code_identity()["lightrag"]["git_commit"] is None


def test_rerank_requires_an_explicit_model_and_never_uses_shell_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("RERANK_MODEL", "shell-controlled-model")

    with pytest.raises(ValueError, match="rerank_model"):
        resolve_config({"enable_rerank": True})

    environment = build_server_environment(
        resolve_config({"enable_rerank": True, "rerank_model": "explicit-model"}),
        tmp_path,
    )
    assert environment["RERANK_MODEL"] == "explicit-model"


def test_runtime_identity_preserves_the_resolved_ollama_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://ollama.internal:11434")
    environment = build_server_environment(resolve_config({}), tmp_path)

    assert safe_runtime_identity(environment)["ollama_host"] == "http://ollama.internal:11434"


def test_runtime_endpoint_is_redacted_from_persisted_server_log(tmp_path) -> None:
    endpoint = "http://host.docker.internal:11434"
    log = tmp_path / "lightrag-server.log"
    log.write_text(f"Connected to {endpoint}\\n", encoding="utf-8")
    secondary_log = tmp_path / "lightrag.log"
    secondary_log.write_text(f"Runtime host: {endpoint}\\n", encoding="utf-8")

    redact_runtime_endpoints_in_logs(tmp_path, [endpoint])

    text = log.read_text(encoding="utf-8")
    assert endpoint not in text
    assert "[redacted runtime value]" in text
    assert endpoint not in secondary_log.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_prepare_rejects_nonempty_workdir(tmp_path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "stale-index.json").write_text("{}")
    adapter = LightRAGAdapter()
    adapter._start_server = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="stale index"):
        await adapter.prepare(
            OriginalDocumentV2(
                document_id="doc-1",
                source_path="source.docx",
                source_sha256="a" * 64,
                original_name="source.docx",
                canonical_catalog_path="canonical.jsonl",
                canonical_catalog_sha256="b" * 64,
            ),
            ResolvedAdapterConfigV2(
                run_id="run-1",
                work_dir=str(work_dir),
                source_dir=str(tmp_path / "source"),
                platform_version="0.1.0",
                seed=0,
                repetition=1,
                adapter_config={},
                adapter_config_digest=digest_json({}),
            ),
        )
    adapter._start_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_naive_document_upload_skips_unneeded_kg_extraction() -> None:
    adapter = LightRAGAdapter()
    adapter._config = resolve_config({})
    adapter._server = Mock()
    adapter._server.poll.return_value = None
    client = CapturingClient()
    adapter._client = client  # type: ignore[assignment]

    fixture = Path(__file__).parent / "fixtures" / "canonical_naive_minimal.md"
    result = await adapter._post_document(
        "synthetic-source.txt", fixture.read_bytes(), "text/markdown"
    )

    assert result == {"track_id": "track-1"}
    assert client.requests[0]["data"] == {"process_options": "!"}
