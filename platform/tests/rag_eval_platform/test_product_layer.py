from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.products import (
    EvaluationDraft,
    SystemConnection,
    canonical_experiment,
)
from rag_eval.secrets import EncryptedDevFileSecretStore, safe_environment
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import SystemRegistration
from tests.rag_eval_platform.test_native_formal_cutover import (
    _mark_connection_ready,
)


def test_versioned_profile_defaults_are_expanded_not_runtime_lookups(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="My LightRAG",
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            python_executable=sys.executable,
        )
    )
    draft = EvaluationDraft(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.1",
        display_name="basic",
    )
    spec = canonical_experiment(draft, connection, profile, case_ids=["case-1"])
    assert spec.display_name == "basic"
    assert spec.adapter_config["retrieval_candidate_k"] == 20
    assert spec.adapter_config["final_context_k"] == 5
    assert spec.query_config["retrieval_candidate_k"] == 20
    assert spec.metric_config == {"k_values": [1, 3, 5]}
    assert "profile_version" not in spec.adapter_config
    assert spec.adapter_config["model"] == {
        "llm_binding": "ollama",
        "embedding_binding": "ollama",
        "llm_model": "qwen3:4b-instruct",
        "embedding_model": "bge-m3:latest",
    }


def test_concise_lightrag_profile_freezes_generation_policy_in_experiment(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    legacy = service.products.profiles.get("lightrag", "1.0.1")
    concise = service.products.profiles.get("lightrag", "1.0.2")
    legacy_connection = SystemConnection(
        system_id="lightrag",
        display_name="LightRAG",
        profile_id="lightrag",
        profile_version="1.0.1",
        python_executable=sys.executable,
    )
    concise_connection = legacy_connection.model_copy(
        update={"profile_version": "1.0.2"}
    )
    base = {
        "dataset_release_id": "release-1",
        "system_id": "lightrag",
        "profile_id": "lightrag",
        "display_name": "same-visible-name",
    }

    legacy_spec = canonical_experiment(
        EvaluationDraft(profile_version="1.0.1", **base),
        legacy_connection,
        legacy,
        case_ids=["case-1"],
    )
    concise_spec = canonical_experiment(
        EvaluationDraft(profile_version="1.0.2", **base),
        concise_connection,
        concise,
        case_ids=["case-1"],
    )

    assert concise_spec.adapter_config["generation"] == {
        "user_prompt": (
            "When a short label, value, or phrase fully answers the question, output only "
            "that answer. Otherwise answer directly in at most one or two concise sentences, "
            "using only facts supported by the provided context. Do not restate the question "
            "or add introductions, background, speculation, headings, bullet lists, a "
            "references section, or unrelated details."
        ),
        "response_type": (
            "A direct short answer: one value or phrase, or at most two concise sentences"
        ),
    }
    assert concise_spec.experiment_id != legacy_spec.experiment_id


def test_startup_preserves_saved_connections_and_respects_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAG_EVAL_BOOTSTRAP_LOCAL_SYSTEM", "1")
    paths = PlatformPaths(tmp_path / "platform")
    initial = PlatformService(paths, product_enabled=True)
    assert initial.products is not None
    saved = initial.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="Existing connection",
            profile_id="lightrag",
            profile_version="1.0.1",
            python_executable=sys.executable,
            query_overrides={"generation_options": {"user_prompt": "custom"}},
        )
    )

    monkeypatch.setenv("RAG_EVAL_LIGHTRAG_WORKER_PYTHON", "/other/venv/bin/python")
    reopened = PlatformService(paths, product_enabled=True)
    assert reopened.products is not None
    assert reopened.products.connections.list() == [saved]

    reopened.products.delete_connection(saved.system_id)
    restarted = PlatformService(paths, product_enabled=True)
    assert restarted.products is not None
    assert restarted.products.connections.list() == []


def test_legacy_profile_without_model_identity_fails_before_execution(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.0")
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="Legacy LightRAG",
            profile_id="lightrag",
            profile_version="1.0.0",
            python_executable=sys.executable,
        )
    )
    draft = EvaluationDraft(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.0",
        display_name="legacy-basic",
    )
    with pytest.raises(ValueError, match="generation model, embedding model"):
        canonical_experiment(draft, connection, profile, case_ids=["case-1"])


def test_basic_and_advanced_compile_to_the_same_explicit_spec(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="LightRAG",
            profile_id="lightrag",
            profile_version="1.0.1",
            python_executable=sys.executable,
        )
    )
    fields = dict(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.1",
        display_name="same-input",
        adapter_overrides={"model": {"llm_model": "qwen3:4b-instruct", "embedding_model": "bge-m3:latest"}},
        query_overrides={"retrieval_candidate_k": 20, "final_context_k": 5},
    )
    basic = canonical_experiment(EvaluationDraft(mode="basic", **fields), connection, profile, case_ids=["case-1"])
    advanced = canonical_experiment(EvaluationDraft(mode="advanced", **fields), connection, profile, case_ids=["case-1"])
    assert basic.model_dump(mode="json") == advanced.model_dump(mode="json")


def test_lightrag_query_timeout_override_is_frozen_in_the_experiment(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="LightRAG",
            profile_id="lightrag",
            profile_version="1.0.1",
            python_executable=sys.executable,
        )
    )

    spec = canonical_experiment(
        EvaluationDraft(
            dataset_release_id="release-1",
            system_id="lightrag",
            profile_id="lightrag",
            profile_version="1.0.1",
            display_name="timeout-configured",
            adapter_overrides={
                "model": {
                    "llm_model": "qwen3:4b-instruct",
                    "embedding_model": "bge-m3:latest",
                },
                "query_timeout_seconds": 360,
            },
        ),
        connection,
        profile,
        case_ids=["case-1"],
    )

    assert spec.adapter_config["query_timeout_seconds"] == 360


def test_experiment_id_includes_the_effective_model_and_run_configuration(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="LightRAG",
            profile_id="lightrag",
            profile_version="1.0.1",
            python_executable=sys.executable,
        )
    )
    fields = dict(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.1",
        display_name="same-visible-name",
    )
    first = canonical_experiment(
        EvaluationDraft(
            **fields,
            adapter_overrides={"model": {"llm_model": "qwen3:4b-instruct", "embedding_model": "bge-m3:latest"}},
        ),
        connection,
        profile,
        case_ids=["case-1"],
    )
    second = canonical_experiment(
        EvaluationDraft(
            **fields,
            adapter_overrides={"model": {"llm_model": "qwen3:8b", "embedding_model": "bge-m3:latest"}},
        ),
        connection,
        profile,
        case_ids=["case-1"],
    )

    assert first.experiment_id != second.experiment_id
    assert first.adapter_config["model"]["llm_model"] == "qwen3:4b-instruct"
    assert second.adapter_config["model"]["llm_model"] == "qwen3:8b"


def test_experiment_id_includes_the_resolved_system_configuration(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = SystemConnection(
        system_id="lightrag",
        display_name="LightRAG",
        profile_id="lightrag",
        profile_version="1.0.1",
        python_executable=sys.executable,
    )
    draft = EvaluationDraft(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.1",
        adapter_overrides={
            "model": {
                "llm_model": "qwen3:4b-instruct",
                "embedding_model": "bge-m3:latest",
            }
        },
    )

    first = canonical_experiment(
        draft,
        connection,
        profile,
        case_ids=["case-1"],
        system_config_digest="sha256:first-runtime",
    )
    second = canonical_experiment(
        draft,
        connection,
        profile,
        case_ids=["case-1"],
        system_config_digest="sha256:repaired-runtime",
    )

    assert first.experiment_id != second.experiment_id


def test_experiment_id_includes_the_scorer_identity(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    profile = service.products.profiles.get("lightrag", "1.0.1")
    connection = SystemConnection(
        system_id="lightrag",
        display_name="LightRAG",
        profile_id="lightrag",
        profile_version="1.0.1",
        python_executable=sys.executable,
    )
    draft = EvaluationDraft(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.1",
        adapter_overrides={
            "model": {
                "llm_model": "qwen3:4b-instruct",
                "embedding_model": "bge-m3:latest",
            }
        },
    )

    first = canonical_experiment(
        draft,
        connection,
        profile,
        case_ids=["case-1"],
        scorer_digest="sha256:first-scorer",
    )
    second = canonical_experiment(
        draft,
        connection,
        profile,
        case_ids=["case-1"],
        scorer_digest="sha256:repaired-scorer",
    )

    assert first.experiment_id != second.experiment_id


def test_text_safe_rag_anything_profile_is_versioned_and_fully_expanded(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    legacy = service.products.profiles.get("rag-anything", "1.0.0")
    profile = service.products.profiles.get("rag-anything", "1.0.1")
    assert "enable_image_processing" not in legacy.defaults["adapter_config"]
    assert profile.defaults["adapter_config"]["enable_image_processing"] is False
    connection = service.products.save_connection(
        SystemConnection(
            system_id="rag-anything",
            display_name="RAG-Anything",
            profile_id="rag-anything",
            profile_version="1.0.1",
            python_executable=sys.executable,
        )
    )
    spec = canonical_experiment(
        EvaluationDraft(
            dataset_release_id="release-1",
            system_id="rag-anything",
            profile_id="rag-anything",
            profile_version="1.0.1",
            display_name="text-only",
        ),
        connection,
        profile,
        case_ids=["case-1"],
    )
    assert spec.adapter_config["enable_table_processing"] is False
    assert spec.query_config["retrieval_candidate_k"] == 3


def test_basic_system_uses_profile_runtime_configuration_without_exposing_a_path(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("RAG_EVAL_LIGHTRAG_WORKER_PYTHON", "/managed/lightrag/python")
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                "system_id": "lightrag",
                "display_name": "LightRAG",
                "profile_id": "lightrag",
                "profile_version": "1.0.1",
            }
        },
    )
    assert response.status_code == 200
    assert "python_executable" not in response.text
    assert service.products is not None
    assert service.products.get_connection("lightrag").python_executable == "/managed/lightrag/python"


def test_local_worker_uses_installed_packages_even_with_a_legacy_source_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "LightRAG"
    (checkout / "lightrag").mkdir(parents=True)
    monkeypatch.delenv("RAG_EVAL_LIGHTRAG_SOURCE", raising=False)
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    assert service.products is not None
    connection = service.products.save_connection(
        SystemConnection(
            system_id="lightrag",
            display_name="Isolated worker",
            profile_id="lightrag",
            profile_version="1.0.2",
            python_executable="/worker/venv/bin/python",
        )
    )
    resolver = service.system_resolver
    before = resolver.plan_identity(connection.system_id, expected_adapter_id="lightrag")
    monkeypatch.setenv("RAG_EVAL_LIGHTRAG_SOURCE", str(checkout))
    resolved = resolver.resolve_candidate(connection)
    after = resolver.plan_identity(connection.system_id, expected_adapter_id="lightrag")

    assert before == after
    assert resolved.command.python_executable == connection.python_executable
    assert "PYTHONPATH" not in resolved.command.environment


def test_product_disabled_does_not_restore_retired_dataset_routes(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=False)
    assert not service.paths.product.exists()
    service.systems.register(
        SystemRegistration(
            system_id="fake-rag",
            adapter_id="fake",
            adapter_factory="rag_eval.adapters.fake:create_worker_definition",
            python_executable=sys.executable,
        )
    )
    client = TestClient(create_app(service, start_supervisor=False))
    assert client.get("/api/v1/product/profiles").status_code == 404
    assert client.get("/api/v1/datasets").status_code == 404
    assert client.get("/api/v1/systems").json()[0]["system_id"] == "fake-rag"


def test_retired_upload_route_is_absent_and_system_api_never_returns_secrets(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)

    class FakeSecrets:
        def set(self, value: str) -> str:
            assert value == "super-secret"
            return "secret://local/redacted"
        def get(self, reference: str) -> str:
            raise AssertionError("launch not expected")
        def delete(self, reference: str) -> None:
            return None

    service.secrets = FakeSecrets()  # type: ignore[assignment]
    client = TestClient(create_app(service, start_supervisor=False))
    profiles = client.get("/api/v1/product/profiles")
    assert profiles.status_code == 200
    assert "adapter_factory" not in profiles.text
    assert "defaults" not in profiles.text
    uploaded = client.post(
        "/api/v1/product/datasets/upload",
        content=b"retired-bundle-format",
        headers={"content-type": "application/zip"},
    )
    assert uploaded.status_code == 404
    response = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                "system_id": "lightrag",
                "display_name": "LightRAG",
                "profile_id": "lightrag",
                "profile_version": "1.0.1",
                "python_executable": sys.executable,
            },
            "secrets": {"QUERY_LLM_BINDING_API_KEY": "super-secret"},
        },
    )
    assert response.status_code == 200
    assert response.json()["secret_keys"] == ["QUERY_LLM_BINDING_API_KEY"]
    assert response.json()["connection_test_status"] == "not_tested"
    assert "super-secret" not in response.text
    assert "super-secret" not in client.get("/api/v1/product/systems").text


def test_product_secret_rotation_and_removal_keep_values_out_of_api(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)

    class FakeSecrets:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.removed: list[str] = []
        def set(self, value: str) -> str:
            reference = f"secret://local/ref-{len(self.values) + 1}"
            self.values[reference] = value
            return reference
        def get(self, reference: str) -> str:
            return self.values[reference]
        def delete(self, reference: str) -> None:
            self.removed.append(reference)
            self.values.pop(reference, None)

    secrets = FakeSecrets()
    service.secrets = secrets  # type: ignore[assignment]
    client = TestClient(create_app(service, start_supervisor=False))
    connection = {
        "system_id": "lightrag",
        "display_name": "LightRAG",
        "profile_id": "lightrag",
        "profile_version": "1.0.1",
        "python_executable": sys.executable,
    }
    first = client.post("/api/v1/product/systems", json={"connection": connection, "secrets": {"QUERY_LLM_BINDING_API_KEY": "first-value"}})
    assert first.status_code == 200
    rotated = client.post("/api/v1/product/systems", json={"connection": connection, "secrets": {"QUERY_LLM_BINDING_API_KEY": "second-value"}, "expected_updated_at": first.json()["updated_at"]})
    assert rotated.status_code == 200
    assert rotated.json()["secret_keys"] == ["QUERY_LLM_BINDING_API_KEY"]
    assert "first-value" not in rotated.text and "second-value" not in rotated.text
    assert secrets.removed == ["secret://local/ref-1"]
    removed = client.delete(
        "/api/v1/product/systems/lightrag/secrets/QUERY_LLM_BINDING_API_KEY",
        params={"expected_updated_at": rotated.json()["updated_at"]},
    )
    assert removed.status_code == 200
    assert removed.json()["secret_keys"] == []
    assert secrets.removed == ["secret://local/ref-1", "secret://local/ref-2"]


def test_product_system_provider_is_single_record_and_can_be_deleted(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    base = {
        "system_id": "lightrag",
        "display_name": "LightRAG",
        "profile_id": "lightrag",
        "profile_version": "1.0.1",
        "python_executable": sys.executable,
    }
    local = client.post("/api/v1/product/systems", json={"connection": {**base, "execution_provider": "local"}})
    docker = client.post("/api/v1/product/systems", json={"connection": {**base, "execution_provider": "docker"}, "expected_updated_at": local.json()["updated_at"]})
    assert local.status_code == 200
    assert docker.status_code == 200
    systems = client.get("/api/v1/product/systems")
    assert systems.status_code == 200
    assert len(systems.json()) == 1
    assert systems.json()[0]["execution_provider"] == "docker"

    removed = client.delete(
        "/api/v1/product/systems/lightrag",
        params={"expected_updated_at": docker.json()["updated_at"]},
    )
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True
    assert client.get("/api/v1/product/systems").json() == []
    assert client.delete(
        "/api/v1/product/systems/lightrag",
        params={"expected_updated_at": docker.json()["updated_at"]},
    ).status_code == 404


def test_runtime_endpoint_is_not_serialized_by_reproducibility_environment() -> None:
    assert "OLLAMA_HOST" not in safe_environment({"OLLAMA_HOST": "http://private-host:11434"})


def test_explicit_development_secret_store_encrypts_without_serializing_value(tmp_path: Path) -> None:
    key = base64.urlsafe_b64encode(b"x" * 32).decode("ascii")
    path = tmp_path / "secrets.enc"
    store = EncryptedDevFileSecretStore(path, key)
    reference = store.set("super-secret")
    assert store.get(reference) == "super-secret"
    assert "super-secret" not in path.read_text(encoding="utf-8")
    assert path.stat().st_mode & 0o777 == 0o600
    store.delete(reference)


def test_wizard_rejects_a_legacy_bundle_as_a_new_evaluation_source(
    tmp_path: Path,
) -> None:
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    client = TestClient(create_app(service, start_supervisor=False))
    connection = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                "system_id": "lightrag",
                "display_name": "LightRAG",
                "profile_id": "lightrag",
                "profile_version": "1.0.1",
                "python_executable": sys.executable,
            }
        },
    )
    assert connection.status_code == 200
    created = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            "mode": "basic",
            "bundle_id": "a" * 64,
            "system_id": "lightrag",
            "profile_id": "lightrag",
            "profile_version": "1.0.1",
            "display_name": "guided-run",
            "adapter_overrides": {},
            "query_overrides": {},
            "metric_overrides": {},
            "case_ids": None,
            "seed": 0,
            "repetitions": 1,
            "formal": False,
        },
    )
    assert created.status_code == 422
    assert service.jobs.list() == []


def test_wizard_draft_uses_a_lossless_formal_release_without_an_authoring_workspace(tmp_path: Path) -> None:
    from tests.rag_eval_platform.test_bundle_v3 import _release_context

    _authoring, formal, release, _store, _target = _release_context(tmp_path / "formal-fixture")
    service = PlatformService(PlatformPaths(tmp_path / "platform"), product_enabled=True)
    service.formal_datasets = formal
    client = TestClient(create_app(service, start_supervisor=False))
    connection = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                "system_id": "lightrag",
                "display_name": "LightRAG",
                "profile_id": "lightrag",
                "profile_version": "1.0.1",
                "python_executable": sys.executable,
            }
        },
    )
    assert connection.status_code == 200
    _mark_connection_ready(service, "lightrag")

    # The global catalog is a navigation/status read.  It must not rebuild the
    # document-scale Canonical graph on every poll; preview/finalize remains
    # the authoritative full-resolution gate.
    original_resolve = formal.resolve_native_benchmark
    formal.resolve_native_benchmark = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("catalog performed a full Native benchmark resolution")
    )
    catalog = client.get("/api/v1/product/formal-datasets")
    formal.resolve_native_benchmark = original_resolve
    listed = next(item for item in catalog.json()["releases"] if item["release_id"] == release.release_id)
    assert listed["runnable"] is True

    created = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            "mode": "basic",
            "dataset_release_id": release.release_id,
            "system_id": "lightrag",
            "profile_id": "lightrag",
            "profile_version": "1.0.1",
            "display_name": "formal-guided-run",
            "adapter_overrides": {"model": {"llm_model": "qwen", "embedding_model": "nomic-embed-text"}},
            "query_overrides": {},
            "metric_overrides": {},
            "case_ids": None,
            "seed": 0,
            "repetitions": 1,
        },
    )
    assert created.status_code == 200
    preview = client.get(f"/api/v1/product/evaluation-drafts/{created.json()['draft_id']}/preview")
    assert preview.status_code == 200
    experiment = preview.json()["experiment"]
    assert experiment["dataset_release_id"] == release.release_id
    assert "evaluation_corpus" not in experiment["adapter_config"]
    assert "bundle_id" not in experiment
    assert client.get("/api/v1/datasets").status_code == 404
    finalized = client.post(
        f"/api/v1/product/evaluation-drafts/{created.json()['draft_id']}/finalize",
        json={"preview_digest": preview.json()["preview_digest"]},
    )
    assert finalized.status_code == 200
    assert finalized.json()["job"]["execution_provider"] == "local"
    assert (
        service.jobs.list()[0].experiment.experiment_id
        == finalized.json()["experiment"]["experiment_id"]
    )
