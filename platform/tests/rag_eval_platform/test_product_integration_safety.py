from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

import rag_eval.api as api_module
from rag_eval.api import create_app
from rag_eval.llm import LLMHealthStatus
from rag_eval.products import (
    ConnectionComponentStatus,
    SystemConnection,
    SystemConnectionReadiness,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_native_formal_cutover import (
    _mark_connection_ready,
)


def _service(tmp_path: Path) -> PlatformService:
    return PlatformService(
        PlatformPaths(tmp_path / "platform"),
        product_enabled=True,
    )


def _connection_payload() -> dict[str, object]:
    return {
        "system_id": "lightrag",
        "display_name": "LightRAG candidate",
        "profile_id": "lightrag",
        "profile_version": "1.0.2",
        "execution_provider": "local",
        "logical_endpoint_ref": "ollama.local",
        "python_executable": sys.executable,
    }


def test_draft_connection_test_is_side_effect_free_and_carries_unsaved_secret(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    observed: dict[str, object] = {}

    def fake_readiness(service_arg, connection, *, transient_secrets=None):
        assert service_arg is service
        observed["connection"] = connection
        observed["secrets"] = transient_secrets
        return (
            SystemConnectionReadiness(
                configuration_digest=connection.configuration_digest(),
                effective_endpoint_identity_digest=(
                    service_arg.system_resolver.readiness_requirements(
                        connection,
                        transient_secrets=transient_secrets,
                    ).effective_endpoint_identity_digest
                ),
                worker_status=ConnectionComponentStatus.PASSED,
                generation_model_status=ConnectionComponentStatus.PASSED,
                embedding_model_status=ConnectionComponentStatus.PASSED,
            ),
            "lightrag",
            "local",
        )

    monkeypatch.setattr(api_module, "_run_product_system_readiness", fake_readiness)
    client = TestClient(create_app(service, start_supervisor=False))

    response = client.post(
        "/api/v1/product/systems/test-draft",
        json={
            "connection": {
                **_connection_payload(),
                "python_executable": "/bin/sh",
                "non_secret_environment": {
                    "PYTHONPATH": "/tmp/untrusted-code"
                },
            },
            "secrets": {"QUERY_LLM_BINDING_API_KEY": "unsaved-value"},
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "passed"
    assert response.json()["worker"]["status"] == "passed"
    assert observed["secrets"] == {
        "QUERY_LLM_BINDING_API_KEY": "unsaved-value"
    }
    candidate = observed["connection"]
    assert isinstance(candidate, SystemConnection)
    assert candidate.python_executable == sys.executable
    assert candidate.non_secret_environment == {}
    assert service.products is not None
    assert service.products.connections.list() == []
    assert "unsaved-value" not in response.text


def test_system_api_rejects_unapproved_environment_secret_keys(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(),
            "secrets": {"PYTHONPATH": "/tmp/untrusted-code"},
        },
    )
    assert response.status_code == 400
    assert "unsupported system credential" in response.json()["detail"]
    assert service.products is not None
    assert service.products.connections.list() == []


def test_saved_connection_test_persists_exact_component_readiness(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    saved = client.post(
        "/api/v1/product/systems",
        json={"connection": _connection_payload(), "secrets": {}},
    )
    assert saved.status_code == 200

    def fake_readiness(service_arg, connection, *, transient_secrets=None):
        assert service_arg is service
        assert transient_secrets is None
        return (
            SystemConnectionReadiness(
                configuration_digest=connection.configuration_digest(),
                effective_endpoint_identity_digest=(
                    service_arg.system_resolver.readiness_requirements(
                        connection
                    ).effective_endpoint_identity_digest
                ),
                worker_status=ConnectionComponentStatus.PASSED,
                generation_model_status=ConnectionComponentStatus.FAILED,
                embedding_model_status=ConnectionComponentStatus.PASSED,
                generation_model_message="generation model is missing",
            ),
            "lightrag",
            "local",
        )

    monkeypatch.setattr(api_module, "_run_product_system_readiness", fake_readiness)
    tested = client.post("/api/v1/product/systems/lightrag/test")

    assert tested.status_code == 200
    assert tested.json()["status"] == "failed"
    assert tested.json()["model"] == {
        "status": "failed",
        "message": "generation model is missing",
    }
    summary = client.get("/api/v1/product/systems").json()[0]
    assert summary["connection_test_status"] == "failed"
    assert summary["worker_test_status"] == "passed"
    assert summary["generation_model_test_status"] == "failed"
    assert summary["embedding_model_test_status"] == "passed"
    assert summary["readiness_current"] is False


def test_runtime_model_choices_are_server_resolved_and_frozen_without_endpoints(
    tmp_path: Path,
) -> None:
    from tests.rag_eval_platform.test_bundle_v3 import _release_context

    _authoring, formal, release, _store, _target = _release_context(
        tmp_path / "formal-fixture"
    )
    service = _service(tmp_path)
    service.formal_datasets = formal
    assert service.llm is not None
    provider = service.llm.current().providers[0]
    service.llm.update_health(
        provider.provider_id,
        status=LLMHealthStatus.HEALTHY,
        models=["qwen3:4b-instruct", "bge-m3:latest"],
        chat_models=["qwen3:4b-instruct"],
        embedding_models=["bge-m3:latest"],
        message=None,
    )
    client = TestClient(create_app(service, start_supervisor=False))
    assert client.post(
        "/api/v1/product/systems",
        json={"connection": _connection_payload(), "secrets": {}},
    ).status_code == 200
    _mark_connection_ready(service, "lightrag")

    payload = {
        "mode": "basic",
        "dataset_release_id": release.release_id,
        "system_id": "lightrag",
        "profile_id": "lightrag",
        "profile_version": "1.0.2",
        "display_name": "provider-aware",
        "adapter_overrides": {},
        "query_overrides": {},
        "metric_overrides": {},
        "generation_provider_id": provider.provider_id,
        "generation_model": "qwen3:4b-instruct",
        "embedding_provider_id": provider.provider_id,
        "embedding_model": "bge-m3:latest",
        "case_ids": None,
        "seed": 0,
        "repetitions": 1,
    }
    created = client.post("/api/v1/product/evaluation-drafts", json=payload)
    assert created.status_code == 200, created.text
    selection = created.json()["runtime_model_selection"]
    assert selection["generation"]["provider_id"] == provider.provider_id
    assert selection["embedding"]["provider_id"] == provider.provider_id
    assert provider.endpoint not in created.text

    preview = client.get(
        f"/api/v1/product/evaluation-drafts/{created.json()['draft_id']}/preview"
    )
    assert preview.status_code == 200, preview.text
    model = preview.json()["experiment"]["adapter_config"]["model"]
    assert model["llm_binding"] == "ollama"
    assert model["llm_model"] == "qwen3:4b-instruct"
    assert model["embedding_model"] == "bge-m3:latest"
    assert all("host" not in key for key in model)
    assert provider.endpoint not in preview.text

    rejected = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            **payload,
            "adapter_overrides": {
                "model": {"llm_host": "http://untrusted.invalid"}
            },
        },
    )
    assert rejected.status_code == 422


def test_system_secret_rotation_rolls_back_when_configuration_write_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)

    class FakeSecrets:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.deleted: list[str] = []

        def set(self, value: str) -> str:
            reference = f"secret://local/ref-{len(self.values) + 1}"
            self.values[reference] = value
            return reference

        def get(self, reference: str) -> str:
            return self.values[reference]

        def delete(self, reference: str) -> None:
            self.deleted.append(reference)
            self.values.pop(reference, None)

    secrets = FakeSecrets()
    service.secrets = secrets  # type: ignore[assignment]
    client = TestClient(create_app(service, start_supervisor=False))
    first = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(),
            "secrets": {"QUERY_LLM_BINDING_API_KEY": "first"},
        },
    )
    assert first.status_code == 200
    assert service.products is not None
    original = service.products.get_connection("lightrag")
    original_reference = original.secret_bindings["QUERY_LLM_BINDING_API_KEY"]

    def fail_save(_connection):
        raise OSError("simulated atomic write failure")

    monkeypatch.setattr(service.products, "save_connection", fail_save)
    rotated = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(),
            "secrets": {"QUERY_LLM_BINDING_API_KEY": "second"},
            "expected_updated_at": first.json()["updated_at"],
        },
    )

    assert rotated.status_code == 400
    persisted = service.products.get_connection("lightrag")
    assert (
        persisted.secret_bindings["QUERY_LLM_BINDING_API_KEY"]
        == original_reference
    )
    assert secrets.values == {original_reference: "first"}
    assert secrets.deleted == ["secret://local/ref-2"]
