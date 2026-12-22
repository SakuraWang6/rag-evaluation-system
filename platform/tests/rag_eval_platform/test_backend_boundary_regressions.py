from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from rag_eval.artifact_contract import artifact_digest
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.llm import (
    LLMConfigurationService,
    LLMHealthStatus,
    LLMLatencyStatus,
)
from rag_eval.products import (
    ConnectionComponentStatus,
    ProductResources,
    SystemConnection,
    SystemConnectionReadiness,
)
from rag_eval.systems import (
    ModelReadinessRequirement,
    SystemRegistry,
    SystemResolver,
    probe_model_requirement,
)


def _resources(root: Path) -> ProductResources:
    return ProductResources(
        drafts=root / "drafts",
        connections=root / "connections",
    )


def _connection(**updates: object) -> SystemConnection:
    value = SystemConnection(
        system_id="lightrag",
        display_name="LightRAG",
        profile_id="lightrag",
        profile_version="1.0.2",
        logical_endpoint_ref="ollama.local",
        python_executable=sys.executable,
    )
    return value.model_copy(update=updates)


def _passed_readiness(
    connection: SystemConnection,
    endpoint_digest: str,
) -> SystemConnectionReadiness:
    return SystemConnectionReadiness(
        configuration_digest=connection.configuration_digest(),
        effective_endpoint_identity_digest=endpoint_digest,
        worker_status=ConnectionComponentStatus.PASSED,
        generation_model_status=ConnectionComponentStatus.PASSED,
        embedding_model_status=ConnectionComponentStatus.PASSED,
    )


def test_health_result_is_discarded_when_provider_changes_during_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[dict[str, object]]]:
            return {
                "models": [
                    {
                        "name": "qwen3:4b-instruct",
                        "capabilities": ["chat"],
                    },
                    {
                        "name": "bge-m3:latest",
                        "capabilities": ["embedding"],
                    },
                ]
            }

    changed_endpoint = "http://127.0.0.1:22445"

    def change_configuration_during_request(*_args: object, **_kwargs: object) -> Response:
        current = llm.current()
        providers = [
            provider.model_copy(update={"endpoint": changed_endpoint})
            if provider.provider_id == "ollama-local"
            else provider
            for provider in current.providers
        ]
        llm.save(
            providers,
            current.bindings,
            actor="test",
            reason="changed while probe was in flight",
        )
        return Response()

    monkeypatch.setattr("rag_eval.llm.httpx.get", change_configuration_during_request)

    returned = llm.check_provider("ollama-local")
    current_provider = llm.current().providers[0]

    assert returned.endpoint == changed_endpoint
    assert returned.health_status == LLMHealthStatus.NOT_CHECKED
    assert current_provider.endpoint == changed_endpoint
    assert current_provider.health_status == LLMHealthStatus.NOT_CHECKED
    assert current_provider.health_config_digest is None


def test_latency_result_is_discarded_when_provider_changes_during_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")
    changed_endpoint = "http://127.0.0.1:22446"

    class Response:
        def raise_for_status(self) -> None:
            return None

    def change_configuration_during_request(
        *_args: object,
        **_kwargs: object,
    ) -> Response:
        current = llm.current()
        providers = [
            provider.model_copy(update={"endpoint": changed_endpoint})
            if provider.provider_id == "ollama-local"
            else provider
            for provider in current.providers
        ]
        llm.save(
            providers,
            current.bindings,
            actor="test",
            reason="changed while latency probe was in flight",
        )
        return Response()

    monkeypatch.setattr(
        "rag_eval.llm.httpx.get", change_configuration_during_request
    )

    returned = llm.check_latency("ollama-local")
    current_provider = llm.current().providers[0]

    assert returned.endpoint == changed_endpoint
    assert returned.latency_status == LLMLatencyStatus.NOT_CHECKED
    assert current_provider.endpoint == changed_endpoint
    assert current_provider.latency_status == LLMLatencyStatus.NOT_CHECKED
    assert current_provider.latency_ms is None


def test_ollama_capability_metadata_does_not_fallback_across_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")
    current = llm.current()
    providers = [
        provider.model_copy(
            update={"model": "embedding-only", "embedding_model": "embedding-only"}
        )
        for provider in current.providers
    ]
    bindings = [
        binding.model_copy(update={"model": "embedding-only"})
        for binding in current.bindings
    ]
    llm.save(providers, bindings, actor="test", reason="typed catalogue")

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[dict[str, object]]]:
            return {
                "models": [
                    {
                        "name": "embedding-only",
                        "capabilities": ["embedding"],
                    }
                ]
            }

    monkeypatch.setattr("rag_eval.llm.httpx.get", lambda *_args, **_kwargs: Response())

    checked = llm.check_provider("ollama-local")

    assert checked.health_status == LLMHealthStatus.MODEL_UNAVAILABLE
    assert checked.available_chat_models == []
    assert checked.available_embedding_models == ["embedding-only"]


def test_ollama_tags_without_capabilities_are_classified_via_show(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")

    class Response:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.payload

    monkeypatch.setattr(
        "rag_eval.llm.httpx.get",
        lambda *_args, **_kwargs: Response(
            {
                "models": [
                    {"name": "qwen3:4b-instruct"},
                    {"name": "bge-m3:latest"},
                ]
            }
        ),
    )
    show_calls: list[tuple[str, dict[str, object]]] = []

    def show(url: str, **kwargs: object) -> Response:
        show_calls.append((url, kwargs))
        model = kwargs["json"]["model"]  # type: ignore[index]
        capability = "embedding" if model == "bge-m3:latest" else "chat"
        return Response({"capabilities": [capability]})

    monkeypatch.setattr("rag_eval.llm.httpx.post", show)

    checked = llm.check_provider("ollama-local")

    assert checked.health_status == LLMHealthStatus.HEALTHY
    assert checked.available_chat_models == ["qwen3:4b-instruct"]
    assert checked.available_embedding_models == ["bge-m3:latest"]
    assert [call[0] for call in show_calls] == [
        "http://127.0.0.1:11434/api/show",
        "http://127.0.0.1:11434/api/show",
    ]
    assert all(call[1]["trust_env"] is False for call in show_calls)


def test_unknown_ollama_capability_never_defaults_to_embedding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")

    class TagsResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "models": [
                    {"name": "qwen3:4b-instruct"},
                    {"name": "bge-m3:latest"},
                ]
            }

    class UnsupportedShow:
        def raise_for_status(self) -> None:
            raise RuntimeError("show capabilities unavailable")

    monkeypatch.setattr(
        "rag_eval.llm.httpx.get", lambda *_args, **_kwargs: TagsResponse()
    )
    monkeypatch.setattr(
        "rag_eval.llm.httpx.post", lambda *_args, **_kwargs: UnsupportedShow()
    )

    checked = llm.check_provider("ollama-local")

    assert checked.health_status == LLMHealthStatus.MODEL_UNAVAILABLE
    assert checked.available_embedding_models == []
    assert "embedding capability could not be verified" in str(
        checked.health_message
    )


def test_partial_ollama_capability_metadata_disables_untyped_chat_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")

    class TagsResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "models": [
                    {
                        "name": "qwen3:4b-instruct",
                        "capabilities": ["chat"],
                    },
                    {"name": "untyped-neighbour"},
                    {
                        "name": "bge-m3:latest",
                        "capabilities": ["embedding"],
                    },
                ]
            }

    class UnsupportedShow:
        def raise_for_status(self) -> None:
            raise RuntimeError("show capabilities unavailable")

    monkeypatch.setattr(
        "rag_eval.llm.httpx.get", lambda *_args, **_kwargs: TagsResponse()
    )
    monkeypatch.setattr(
        "rag_eval.llm.httpx.post", lambda *_args, **_kwargs: UnsupportedShow()
    )

    checked = llm.check_provider("ollama-local")

    assert checked.health_status == LLMHealthStatus.HEALTHY
    assert checked.available_chat_models == ["qwen3:4b-instruct"]
    assert checked.available_embedding_models == ["bge-m3:latest"]


def test_readiness_cas_rejects_edit_and_delete_races(tmp_path: Path) -> None:
    products = _resources(tmp_path / "product")
    original = products.save_connection(_connection())
    endpoint_digest = "sha256:" + "a" * 64
    readiness = _passed_readiness(original, endpoint_digest)

    edited = products.save_connection(
        original.model_copy(update={"query_overrides": {"final_context_k": 3}})
    )
    with pytest.raises(ValueError, match="changed or was deleted"):
        products.record_connection_readiness(original, readiness)
    assert products.get_connection("lightrag").query_overrides == {
        "final_context_k": 3
    }

    products.delete_connection("lightrag")
    with pytest.raises(ValueError, match="changed or was deleted"):
        products.record_connection_readiness(edited, _passed_readiness(edited, endpoint_digest))
    with pytest.raises(FileNotFoundError):
        products.get_connection("lightrag")


def test_readiness_cas_keeps_a_concurrent_display_name_edit(tmp_path: Path) -> None:
    products = _resources(tmp_path / "product")
    original = products.save_connection(_connection())
    endpoint_digest = "sha256:" + "b" * 64

    products.save_connection(
        original.model_copy(update={"display_name": "Renamed while testing"})
    )
    tested = products.record_connection_readiness(
        original,
        _passed_readiness(original, endpoint_digest),
    )

    assert tested.display_name == "Renamed while testing"
    assert tested.connection_test_status == "passed"
    assert products.get_connection("lightrag").display_name == (
        "Renamed while testing"
    )


def test_legacy_readiness_without_endpoint_digest_is_stale() -> None:
    candidate = _connection()
    legacy = candidate.model_copy(
        update={
            "connection_test_status": "passed",
            "connection_test_config_digest": candidate.configuration_digest(),
            "worker_test_status": ConnectionComponentStatus.PASSED,
            "generation_model_test_status": ConnectionComponentStatus.PASSED,
            "embedding_model_test_status": ConnectionComponentStatus.PASSED,
        }
    )

    assert legacy.connection_test_effective_endpoint_digest is None
    assert not legacy.readiness_observation_is_current
    assert not legacy.readiness_is_current


def test_endpoint_mapping_drift_stales_readiness_and_plan_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment_key = "RAG_EVAL_LOGICAL_ENDPOINT_TEST_REMOTE"
    monkeypatch.setenv(environment_key, "http://127.0.0.1:18001")
    products = _resources(tmp_path / "product")
    saved = products.save_connection(
        _connection(logical_endpoint_ref="test.remote")
    )
    resolver = SystemResolver(SystemRegistry(tmp_path / "legacy"), products)
    requirements = resolver.readiness_requirements(saved)
    products.record_connection_readiness(
        saved,
        _passed_readiness(
            saved,
            requirements.effective_endpoint_identity_digest,
        ),
    )
    before = resolver.plan_identity(
        "lightrag",
        expected_adapter_id="lightrag",
    )
    first_launch = resolver.resolve("lightrag")
    assert first_launch.command.environment["LLM_BINDING_HOST"] == (
        "http://127.0.0.1:18001"
    )
    assert requirements.effective_endpoint_identity_digest == (
        "sha256:"
        + hashlib.sha256(b"http://127.0.0.1:18001").hexdigest()
    )
    assert products.get_connection("lightrag").readiness_is_current

    monkeypatch.setenv(environment_key, "http://127.0.0.1:18002")
    after = resolver.plan_identity(
        "lightrag",
        expected_adapter_id="lightrag",
    )
    second_launch = resolver.resolve("lightrag")

    assert not products.get_connection("lightrag").readiness_is_current
    assert before.system_config_digest != after.system_config_digest
    assert second_launch.command.environment["LLM_BINDING_HOST"] == (
        "http://127.0.0.1:18002"
    )


@pytest.mark.parametrize(
    ("role", "catalogue", "invocation"),
    [
        (
            "generation",
            {"models": [{"name": "qwen", "capabilities": ["chat"]}]},
            {"response": "O"},
        ),
        (
            "embedding",
            {"models": [{"name": "qwen", "capabilities": ["embedding"]}]},
            {"embeddings": [[0.1]]},
        ),
    ],
)
def test_ollama_readiness_performs_bounded_role_invocation(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    catalogue: dict[str, object],
    invocation: dict[str, object],
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class Response:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.payload

    monkeypatch.setattr(
        "rag_eval.systems.httpx.get",
        lambda *_args, **_kwargs: Response(catalogue),
    )

    def post(url: str, **kwargs: object) -> Response:
        calls.append((url, kwargs))
        return Response(invocation)

    monkeypatch.setattr("rag_eval.systems.httpx.post", post)
    status, message = probe_model_requirement(
        ModelReadinessRequirement(
            role=role,
            binding="ollama",
            model="qwen",
            endpoint="http://127.0.0.1:11434",
            api_key="private-key",
        ),
        timeout_seconds=2.5,
    )

    assert status == ConnectionComponentStatus.PASSED
    assert message is None
    assert len(calls) == 1
    assert calls[0][1]["timeout"] == 2.5
    assert calls[0][1]["trust_env"] is False
    assert calls[0][1]["headers"] == {"Authorization": "Bearer private-key"}


def test_catalogue_presence_is_not_enough_when_invocation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CatalogueResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"data": [{"id": "chat-model"}]}

    class FailedInvocation:
        def raise_for_status(self) -> None:
            raise RuntimeError("model invocation unavailable")

    monkeypatch.setattr(
        "rag_eval.systems.httpx.get",
        lambda *_args, **_kwargs: CatalogueResponse(),
    )
    monkeypatch.setattr(
        "rag_eval.systems.httpx.post",
        lambda *_args, **_kwargs: FailedInvocation(),
    )

    status, message = probe_model_requirement(
        ModelReadinessRequirement(
            role="generation",
            binding="openai",
            model="chat-model",
            endpoint="https://example.invalid/v1",
        )
    )

    assert status == ConnectionComponentStatus.FAILED
    assert message == "model invocation unavailable"


def test_legacy_experiment_digest_does_not_gain_new_null_route_field() -> None:
    legacy_payload = {
        "experiment_id": "legacy-experiment",
        "display_name": None,
        "dataset_release_id": "release-1",
        "system_id": "lightrag",
        "adapter_id": "lightrag",
        "adapter_config": {},
        "query_config": {},
        "metric_config": {},
        "case_ids": None,
        "case_selection_id": "selection-1",
        "seed": 0,
        "repetitions": 1,
        "formal": False,
        "model_lock_digest": None,
        "model_artifacts": {},
        "comparison_spec_digest": None,
        "analysis_contract_digest": None,
        "latency_protocol_digest": None,
        "analysis_contract": None,
        "latency_protocol": None,
        "comparison_spec": None,
    }
    expected_bytes = (
        json.dumps(
            legacy_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    expected_digest = "sha256:" + hashlib.sha256(expected_bytes).hexdigest()

    parsed = ExperimentSpec.model_validate(legacy_payload)

    assert parsed.model_dump(mode="json") == legacy_payload
    assert artifact_digest(parsed) == expected_digest


def test_product_connection_rejects_process_environment_injection(
    tmp_path: Path,
) -> None:
    products = _resources(tmp_path / "product")
    resolver = SystemResolver(SystemRegistry(tmp_path / "legacy"), products)

    with pytest.raises(ValueError, match="unsupported non-secret environment"):
        resolver.resolve_candidate(
            _connection(non_secret_environment={"PYTHONPATH": "/tmp/injected"})
        )
    with pytest.raises(ValueError, match="unsupported secret environment"):
        resolver.resolve_candidate(
            _connection(secret_bindings={"LD_PRELOAD": "secret://local/ref"})
        )
    with pytest.raises(ValueError, match="physical endpoints"):
        resolver.resolve_candidate(
            _connection(
                adapter_overrides={
                    "model": {"query_llm_host": "http://untrusted.invalid"}
                }
            )
        )
