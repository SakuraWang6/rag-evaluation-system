from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.providers import DEFAULT_OLLAMA_MODEL
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.execution_provider import runtime_endpoint, runtime_service_endpoint
from rag_eval.llm import (
    STAGE_ORDER,
    LLMConfigurationService,
    LLMHealthStatus,
    LLMProviderConfig,
    LLMProviderKind,
    LLMStage,
    LLMStageBinding,
    configuration_digest,
)
from rag_eval.products import (
    ConnectionComponentStatus,
    EvaluationDraft,
    ProductResources,
    SystemConnection,
    SystemConnectionReadiness,
    canonical_experiment,
    readiness_api_view,
)
from rag_eval.secrets import persist_with_secret_rotation
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import (
    ModelReadinessRequirement,
    SystemRegistry,
    SystemResolver,
    probe_model_requirement,
)
from tests.rag_eval_platform.test_native_formal_cutover import (
    _native_draft,
    _native_product_service,
)


class FakeSecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []

    def set(self, value: str) -> str:
        reference = f"secret://local/{len(self.values) + 1}"
        self.values[reference] = value
        return reference

    def get(self, reference: str) -> str:
        return self.values[reference]

    def delete(self, reference: str) -> None:
        self.deleted.append(reference)
        self.values.pop(reference, None)


def resources(tmp_path: Path) -> ProductResources:
    return ProductResources(
        drafts=tmp_path / "drafts",
        connections=tmp_path / "connections",
    )


def connection(*, endpoint: str = "ollama.local") -> SystemConnection:
    return SystemConnection(
        system_id="lightrag",
        display_name="LightRAG",
        profile_id="lightrag",
        profile_version="1.0.2",
        logical_endpoint_ref=endpoint,
        python_executable=sys.executable,
    )


def endpoint_digest(value: SystemConnection) -> str:
    _, metadata = runtime_endpoint(
        value.logical_endpoint_ref,
        value.execution_provider,
    )
    return str(metadata["effective_endpoint_identity_digest"])


def test_latest_profile_is_first_and_saved_version_is_never_rewritten(
    tmp_path: Path,
) -> None:
    product = resources(tmp_path)
    versions = [
        item.profile_version
        for item in product.profiles.list()
        if item.profile_id == "lightrag"
    ]
    assert versions == ["1.1.0", "1.0.2", "1.0.1", "1.0.0"]
    assert product.profiles.latest("lightrag").profile_version == "1.1.0"
    assert product.profiles.is_latest("lightrag", "1.1.0") is True
    pinned = connection().model_copy(update={"profile_version": "1.0.1"})
    product.save_connection(pinned)
    assert product.get_connection("lightrag").profile_version == "1.0.1"


def test_docker_runtime_translates_only_loopback_model_endpoints() -> None:
    assert runtime_service_endpoint(
        "http://127.0.0.1:11434/v1", "docker"
    ) == "http://host.docker.internal:11434/v1"
    assert runtime_service_endpoint(
        "https://models.example.invalid/v1", "docker"
    ) == "https://models.example.invalid/v1"


def test_readiness_is_componentized_digest_bound_and_invalidated_on_change(
    tmp_path: Path,
) -> None:
    product = resources(tmp_path)
    saved = product.save_connection(connection())
    readiness = SystemConnectionReadiness(
        configuration_digest=saved.configuration_digest(),
        effective_endpoint_identity_digest=endpoint_digest(saved),
        worker_status=ConnectionComponentStatus.PASSED,
        generation_model_status=ConnectionComponentStatus.PASSED,
        embedding_model_status=ConnectionComponentStatus.PASSED,
    )
    tested = product.record_connection_readiness(saved, readiness)
    assert tested.readiness_is_current is True
    assert readiness_api_view(readiness) == {
        "status": "passed",
        "config_digest": saved.configuration_digest(),
        "effective_endpoint_identity_digest": endpoint_digest(saved),
        "tested_at": readiness.tested_at,
        "worker": {"status": "passed", "message": None},
        "model": {"status": "passed", "message": None},
        "embedding": {"status": "passed", "message": None},
    }

    renamed = product.save_connection(
        tested.model_copy(update={"display_name": "Renamed LightRAG"})
    )
    assert renamed.readiness_is_current is True
    changed = product.save_connection(
        renamed.model_copy(update={"logical_endpoint_ref": "ollama.other"})
    )
    assert changed.connection_test_status == "not_tested"
    assert changed.connection_test_config_digest is None
    assert changed.readiness_is_current is False


def test_readiness_rejects_a_result_for_another_candidate() -> None:
    candidate = connection()
    stale = SystemConnectionReadiness(
        configuration_digest="sha256:" + "0" * 64,
        effective_endpoint_identity_digest=endpoint_digest(candidate),
        worker_status=ConnectionComponentStatus.PASSED,
        generation_model_status=ConnectionComponentStatus.PASSED,
        embedding_model_status=ConnectionComponentStatus.PASSED,
    )
    with pytest.raises(ValueError, match="does not match candidate"):
        candidate.with_readiness(stale)


def _configured_llm(tmp_path: Path, secrets: FakeSecrets) -> LLMConfigurationService:
    llm = LLMConfigurationService(tmp_path / "llm")
    remote_ref = secrets.set("remote-key")
    providers = [
        LLMProviderConfig(
            provider_id="ollama-local",
            display_name="Local",
            kind=LLMProviderKind.OLLAMA,
            endpoint="http://127.0.0.1:11434",
            model=DEFAULT_OLLAMA_MODEL,
            embedding_model="bge-m3:latest",
        ),
        LLMProviderConfig(
            provider_id="remote-one",
            display_name="Remote",
            kind=LLMProviderKind.OPENAI_COMPATIBLE,
            endpoint="https://models.example.invalid/v1",
            model="gpt-test",
            api_key_ref=remote_ref,
        ),
    ]
    bindings = [
        LLMStageBinding(
            stage=stage,
            provider_id="ollama-local",
            model=(
                "bge-m3:latest"
                if stage == LLMStage.RUNTIME_EMBEDDING
                else DEFAULT_OLLAMA_MODEL
            ),
        )
        for stage in STAGE_ORDER
    ]
    llm.save(providers, bindings, actor="test", reason="provider routing")
    llm.update_health(
        "ollama-local",
        status=LLMHealthStatus.HEALTHY,
        models=[DEFAULT_OLLAMA_MODEL, "bge-m3:latest"],
        chat_models=[DEFAULT_OLLAMA_MODEL],
        embedding_models=["bge-m3:latest"],
        message=None,
    )
    llm.update_health(
        "remote-one",
        status=LLMHealthStatus.HEALTHY,
        models=["gpt-test"],
        chat_models=["gpt-test"],
        embedding_models=[],
        message=None,
    )
    return llm


def test_provider_aware_selection_reaches_worker_launch_without_endpoint_in_spec(
    tmp_path: Path,
) -> None:
    secrets = FakeSecrets()
    llm = _configured_llm(tmp_path, secrets)
    selection = llm.runtime_model_selection(
        generation_provider_id="remote-one",
        generation_model="gpt-test",
        embedding_provider_id="ollama-local",
        embedding_model="bge-m3:latest",
    )
    product = resources(tmp_path / "product")
    candidate = product.save_connection(connection())
    profile = product.profiles.get("lightrag", "1.0.2")
    draft = EvaluationDraft(
        dataset_release_id="release-1",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.0.2",
        runtime_model_selection=selection,
    )
    experiment = canonical_experiment(
        draft,
        candidate,
        profile,
        case_ids=["case-1"],
    )
    serialized = experiment.model_dump_json()
    assert "models.example.invalid" not in serialized
    assert experiment.adapter_config["model"] == {
        "llm_binding": "openai",
        "embedding_binding": "ollama",
        "llm_model": "gpt-test",
        "embedding_model": "bge-m3:latest",
        "query_llm_binding": "openai",
        "query_llm_model": "gpt-test",
    }

    resolver = SystemResolver(
        SystemRegistry(tmp_path / "legacy"),
        product,
        secrets,
        llm,
    )
    resolved = resolver.resolve(
        "lightrag",
        runtime_model_selection=experiment.runtime_model_selection,
    )
    assert resolved.command.environment["QUERY_LLM_BINDING_HOST"] == (
        "https://models.example.invalid/v1"
    )
    assert resolved.command.environment["QUERY_LLM_BINDING_API_KEY"] == "remote-key"
    assert resolved.command.environment["EMBEDDING_BINDING_HOST"] == (
        "http://127.0.0.1:11434"
    )
    identity = resolver.plan_identity(
        "lightrag",
        expected_adapter_id="lightrag",
        runtime_model_selection=experiment.runtime_model_selection,
    )
    assert identity.system_config_digest.startswith("sha256:")


def test_runtime_selection_fails_closed_after_provider_endpoint_change(
    tmp_path: Path,
) -> None:
    secrets = FakeSecrets()
    llm = _configured_llm(tmp_path, secrets)
    selection = llm.runtime_model_selection(
        generation_provider_id="remote-one",
        generation_model="gpt-test",
        embedding_provider_id="ollama-local",
        embedding_model="bge-m3:latest",
    )
    current = llm.current()
    changed = [
        item.model_copy(update={"endpoint": "https://changed.example.invalid/v1"})
        if item.provider_id == "remote-one"
        else item
        for item in current.providers
    ]
    llm.save(changed, current.bindings, actor="test", reason="endpoint changed")
    with pytest.raises(ValueError, match="configuration changed after admission"):
        llm.resolve_runtime_model_selection(
            selection,
            execution_provider="local",
            secret_store=secrets,
        )


def test_empty_model_catalogue_is_not_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[object]]:
            return {"models": []}

    monkeypatch.setattr("rag_eval.llm.httpx.get", lambda *args, **kwargs: Response())
    llm = LLMConfigurationService(tmp_path / "llm")
    checked = llm.check_provider("ollama-local")
    assert checked.health_status == LLMHealthStatus.MODEL_UNAVAILABLE
    assert checked.health_message == "endpoint returned an empty model catalogue"
    assert checked.health_config_digest is not None


def test_candidate_resolution_and_model_probe_are_side_effect_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[dict[str, str]]]:
            return {"models": [{"name": DEFAULT_OLLAMA_MODEL}]}

    class InvocationResponse(Response):
        def json(self) -> dict[str, str]:
            return {"response": "O"}

    product = resources(tmp_path / "product")
    resolver = SystemResolver(SystemRegistry(tmp_path / "legacy"), product)
    before = product.connections.list()
    requirements = resolver.readiness_requirements(connection())
    assert product.connections.list() == before
    assert requirements.generation.model == DEFAULT_OLLAMA_MODEL
    monkeypatch.setattr("rag_eval.systems.httpx.get", lambda *args, **kwargs: Response())
    monkeypatch.setattr(
        "rag_eval.systems.httpx.post",
        lambda *args, **kwargs: InvocationResponse(),
    )
    status, message = probe_model_requirement(requirements.generation)
    assert status == ConnectionComponentStatus.PASSED
    assert message is None

    missing, detail = probe_model_requirement(
        ModelReadinessRequirement(
            role="embedding",
            binding="ollama",
            model="missing-model",
            endpoint="http://127.0.0.1:11434",
        )
    )
    assert missing == ConnectionComponentStatus.FAILED
    assert "not advertised" in str(detail)


@pytest.mark.parametrize(
    ("profile_id", "model", "roles"),
    [
        ("closed-book", {}, ["generation"]),
        ("hybrid-rag", {"llm_binding": "deterministic"}, ["embedding"]),
        ("hybrid-rag", {"embedding_binding": "deterministic_hash"}, ["generation"]),
        ("hybrid-rag", {}, ["generation", "embedding"]),
    ],
)
def test_readiness_probes_only_required_remote_model_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile_id: str,
    model: dict[str, str],
    roles: list[str],
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    identity = SimpleNamespace(system_id=profile_id, adapter_id=profile_id)
    health = SimpleNamespace(identity=identity, ready=True)
    handle = SimpleNamespace(client=SimpleNamespace(health=lambda: health), stop=lambda: None)
    probes = []

    def failed_probe(requirement: ModelReadinessRequirement):
        probes.append(requirement.role)
        return ConnectionComponentStatus.FAILED, "model unavailable"

    monkeypatch.setattr(service.providers.get("local"), "start", lambda _request: handle)
    monkeypatch.setattr("rag_eval.api.probe_model_requirement", failed_probe)
    client = TestClient(create_app(service, start_supervisor=False))
    result = client.post(
        "/api/v1/product/systems/test-draft",
        json={
            "connection": {
                "system_id": profile_id,
                "profile_id": profile_id,
                "profile_version": "1.0.0",
                "display_name": profile_id,
                "adapter_overrides": {"model": model},
            }
        },
    )
    assert result.status_code == 200, result.text
    assert probes == roles
    readiness = result.json()
    assert readiness["worker"]["status"] == "passed"
    assert readiness["status"] == "failed"
    for check, role in (("model", "generation"), ("embedding", "embedding")):
        assert readiness[check]["status"] == ("failed" if role in roles else "passed")


def test_unsaved_secret_is_bound_to_draft_test_digest_without_being_exposed(
    tmp_path: Path,
) -> None:
    product = resources(tmp_path / "product")
    resolver = SystemResolver(SystemRegistry(tmp_path / "legacy"), product)
    first = resolver.readiness_requirements(
        connection(),
        transient_secrets={"QUERY_LLM_BINDING_API_KEY": "first-secret"},
    )
    second = resolver.readiness_requirements(
        connection(),
        transient_secrets={"QUERY_LLM_BINDING_API_KEY": "second-secret"},
    )
    assert first.configuration_digest != second.configuration_digest
    assert "first-secret" not in first.configuration_digest
    assert "second-secret" not in second.configuration_digest
    assert product.connections.list() == []


def test_secret_rotation_rolls_back_new_reference_when_config_write_fails() -> None:
    secrets = FakeSecrets()
    old_reference = secrets.set("old")

    def fail(_bindings: dict[str, str]) -> None:
        raise RuntimeError("disk unavailable")

    with pytest.raises(RuntimeError, match="disk unavailable"):
        persist_with_secret_rotation(
            secrets,
            {"API_KEY": old_reference},
            {"API_KEY": "new"},
            fail,
        )
    assert secrets.get(old_reference) == "old"
    assert list(secrets.values) == [old_reference]


def test_secret_rotation_deletes_old_reference_only_after_config_write() -> None:
    secrets = FakeSecrets()
    old_reference = secrets.set("old")
    persisted: list[dict[str, str]] = []

    result = persist_with_secret_rotation(
        secrets,
        {"API_KEY": old_reference},
        {"API_KEY": "new"},
        lambda bindings: persisted.append(dict(bindings)) or dict(bindings),
    )

    assert result == persisted[0]
    new_reference = result["API_KEY"]
    assert secrets.get(new_reference) == "new"
    assert old_reference not in secrets.values
    assert secrets.deleted == [old_reference]


def test_secret_rotation_cleanup_failure_does_not_report_persist_failure() -> None:
    class CleanupFailureSecrets(FakeSecrets):
        def delete(self, reference: str) -> None:
            if self.values.get(reference) == "old":
                raise RuntimeError("keychain cleanup unavailable")
            super().delete(reference)

    secrets = CleanupFailureSecrets()
    old_reference = secrets.set("old")
    result = persist_with_secret_rotation(
        secrets,
        {"API_KEY": old_reference},
        {"API_KEY": "new"},
        lambda bindings: dict(bindings),
    )

    assert secrets.get(result["API_KEY"]) == "new"
    # Old-reference cleanup is best effort after the authoritative config
    # write; it must not turn a successful rotation into a false API failure.
    assert secrets.get(old_reference) == "old"


def test_llm_candidate_validation_does_not_persist(tmp_path: Path) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")
    current = llm.current()
    before = llm.current_path.read_bytes()
    invalid = list(current.bindings)
    invalid[0] = invalid[0].model_copy(update={"provider_id": "missing-provider"})
    with pytest.raises(ValueError, match="unknown provider"):
        llm.prepare_candidate(current.providers, invalid)
    assert llm.current_path.read_bytes() == before
    assert len(llm.revisions()) == 1


def test_llm_configuration_digest_binds_secret_reference_without_exposing_it(
    tmp_path: Path,
) -> None:
    llm = LLMConfigurationService(tmp_path / "llm")
    current = llm.current()
    original = current.providers[0].model_copy(
        update={"api_key_ref": "secret://local/first-private-reference"}
    )
    rotated = original.model_copy(
        update={"api_key_ref": "secret://local/second-private-reference"}
    )
    first = configuration_digest([original], current.bindings)
    second = configuration_digest([rotated], current.bindings)
    assert first != second
    assert "private-reference" not in first
    assert "private-reference" not in second


def test_evaluation_draft_api_resolves_provider_ids_server_side(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    secrets = FakeSecrets()
    service.secrets = secrets  # type: ignore[assignment]
    service.llm = _configured_llm(tmp_path / "configured", secrets)
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            "mode": "basic",
            "dataset_release_id": "release-1",
            "system_id": "lightrag",
            "profile_id": "lightrag",
            "profile_version": "1.0.2",
            "display_name": "provider-aware",
            "adapter_overrides": {},
            "query_overrides": {},
            "metric_overrides": {},
            "generation_provider_id": "remote-one",
            "generation_model": "gpt-test",
            "embedding_provider_id": "ollama-local",
            "embedding_model": "bge-m3:latest",
            "case_ids": None,
            "seed": 0,
            "repetitions": 1,
        },
    )
    assert response.status_code == 200
    selection = response.json()["runtime_model_selection"]
    assert selection["generation"]["provider_id"] == "remote-one"
    assert selection["embedding"]["provider_id"] == "ollama-local"
    assert "models.example.invalid" not in response.text


def test_draft_system_test_returns_component_readiness_without_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )

    def fake_readiness(
        _service: PlatformService,
        candidate: SystemConnection,
        *,
        transient_secrets: dict[str, str] | None = None,
    ) -> tuple[SystemConnectionReadiness, str, str]:
        assert transient_secrets == {
            "QUERY_LLM_BINDING_API_KEY": "unsaved-secret"
        }
        return (
            SystemConnectionReadiness(
                configuration_digest=candidate.configuration_digest(),
                effective_endpoint_identity_digest=(
                    _service.system_resolver.readiness_requirements(
                        candidate
                    ).effective_endpoint_identity_digest
                ),
                worker_status=ConnectionComponentStatus.PASSED,
                generation_model_status=ConnectionComponentStatus.PASSED,
                embedding_model_status=ConnectionComponentStatus.PASSED,
            ),
            "lightrag",
            "local",
        )

    monkeypatch.setattr("rag_eval.api._run_product_system_readiness", fake_readiness)
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/product/systems/test-draft",
        json={
            "connection": connection().model_dump(mode="json"),
            "secrets": {"QUERY_LLM_BINDING_API_KEY": "unsaved-secret"},
        },
    )
    assert response.status_code == 200
    assert response.json()["worker"] == {"status": "passed", "message": None}
    assert response.json()["model"] == {"status": "passed", "message": None}
    assert response.json()["embedding"] == {"status": "passed", "message": None}
    assert service.products is not None
    assert service.products.connections.list() == []


def test_saved_system_test_persists_digest_bound_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )

    def fake_readiness(
        _service: PlatformService,
        candidate: SystemConnection,
        *,
        transient_secrets: dict[str, str] | None = None,
    ) -> tuple[SystemConnectionReadiness, str, str]:
        assert transient_secrets is None
        return (
            SystemConnectionReadiness(
                configuration_digest=candidate.configuration_digest(),
                effective_endpoint_identity_digest=(
                    _service.system_resolver.readiness_requirements(
                        candidate
                    ).effective_endpoint_identity_digest
                ),
                worker_status=ConnectionComponentStatus.PASSED,
                generation_model_status=ConnectionComponentStatus.PASSED,
                embedding_model_status=ConnectionComponentStatus.PASSED,
            ),
            "lightrag",
            "local",
        )

    monkeypatch.setattr("rag_eval.api._run_product_system_readiness", fake_readiness)
    client = TestClient(create_app(service, start_supervisor=False))
    saved = client.post(
        "/api/v1/product/systems",
        json={"connection": connection().model_dump(mode="json")},
    )
    assert saved.status_code == 200
    tested = client.post("/api/v1/product/systems/lightrag/test")
    assert tested.status_code == 200
    summary = client.get("/api/v1/product/systems").json()[0]
    assert summary["profile_available"] is True
    assert summary["readiness_current"] is True
    assert summary["worker_test_status"] == "passed"
    assert summary["generation_model_test_status"] == "passed"
    assert summary["embedding_model_test_status"] == "passed"


def test_saved_system_with_retired_profile_is_reported_but_not_ready(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.products is not None
    retired = connection().model_copy(
        update={
            "system_id": "retired-system",
            "display_name": "Retired profile system",
            "profile_id": "retired-profile",
            "profile_version": "9.9.9",
            "connection_test_status": "passed",
        }
    )
    service.products.connections.save(retired, retired.system_id)

    client = TestClient(create_app(service, start_supervisor=False))
    response = client.get("/api/v1/product/systems")

    assert response.status_code == 200
    summary = response.json()[0]
    assert summary["system_id"] == "retired-system"
    assert summary["profile_available"] is False
    assert summary["readiness_current"] is False


def test_saved_system_rejects_duplicate_connection_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    started = Event()
    release = Event()

    def blocking_readiness(
        _service: PlatformService,
        candidate: SystemConnection,
        *,
        transient_secrets: dict[str, str] | None = None,
    ) -> tuple[SystemConnectionReadiness, str, str]:
        assert transient_secrets is None
        started.set()
        assert release.wait(timeout=5)
        return (
            SystemConnectionReadiness(
                configuration_digest=candidate.configuration_digest(),
                effective_endpoint_identity_digest=endpoint_digest(candidate),
                worker_status=ConnectionComponentStatus.PASSED,
                generation_model_status=ConnectionComponentStatus.PASSED,
                embedding_model_status=ConnectionComponentStatus.PASSED,
            ),
            "lightrag",
            "local",
        )

    monkeypatch.setattr(
        "rag_eval.api._run_product_system_readiness", blocking_readiness
    )
    with TestClient(create_app(service, start_supervisor=False)) as client:
        saved = client.post(
            "/api/v1/product/systems",
            json={"connection": connection().model_dump(mode="json")},
        )
        assert saved.status_code == 200
        responses: list[int] = []
        first = Thread(
            target=lambda: responses.append(
                client.post("/api/v1/product/systems/lightrag/test").status_code
            )
        )
        first.start()
        assert started.wait(timeout=5)
        duplicate = client.post("/api/v1/product/systems/lightrag/test")
        assert duplicate.status_code == 409
        assert "already running" in duplicate.json()["detail"]
        release.set()
        first.join(timeout=5)
        assert responses == [200]


def test_direct_lightrag_connection_is_query_only_and_strips_model_claims(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.products is not None
    direct = SystemConnection(
        system_id="lightrag",
        display_name="Existing LightRAG",
        profile_id="lightrag",
        profile_version="1.0.2",
        execution_provider="local",
        connection_mode="direct_service",
        service_url="http://127.0.0.1:49153/",
        python_executable=sys.executable,
    )
    assert direct.service_url == "http://127.0.0.1:49153"
    assert direct.provenance_capability == "answer_only"

    resolved = service.system_resolver.resolve_candidate(direct)
    assert resolved.execution_metadata["connection_mode"] == "direct_service"
    assert resolved.execution_metadata["provenance_capability"] == "answer_only"
    assert "OLLAMA_HOST" not in resolved.command.environment
    requirements = service.system_resolver.readiness_requirements(direct)
    assert requirements.generation is None and requirements.embedding is None
    assert resolved.command.environment["RAG_EVAL_SERVICE_URL"] == direct.service_url
    assert resolved.command.environment["RAG_EVAL_CONNECTION_MODE"] == "direct_service"

    profile = service.products.profiles.get("lightrag", "1.0.2")
    spec = canonical_experiment(
        EvaluationDraft(
            dataset_release_id="release-direct",
            system_id="lightrag",
            profile_id="lightrag",
            profile_version="1.0.2",
            display_name="direct run",
        ),
        direct,
        profile,
        case_ids=["case-1"],
    )
    assert spec.adapter_config["connection_mode"] == "direct_service"
    assert spec.adapter_config["service_url"] == "http://127.0.0.1:49153"
    assert "model" not in spec.adapter_config
    assert spec.runtime_model_selection is None

    with pytest.raises(ValueError, match="local Worker"):
        SystemConnection(
            **{**direct.model_dump(mode="python"), "execution_provider": "docker"}
        )
    with pytest.raises(ValueError, match="must not contain credentials"):
        SystemConnection(
            **{
                **direct.model_dump(mode="python"),
                "service_url": "http://user:secret@127.0.0.1:49153",
            }
        )


@pytest.mark.parametrize("ready", [True, False])
def test_direct_service_readiness_is_owned_by_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    calls = []
    identity = SimpleNamespace(system_id="lightrag", adapter_id="lightrag")

    def start(request):
        calls.append(request.command.environment)
        return SimpleNamespace(
            client=SimpleNamespace(health=lambda: SimpleNamespace(identity=identity, ready=ready)),
            stop=lambda: calls.append("stopped"),
        )

    monkeypatch.setattr(service.providers.get("local"), "start", start)
    monkeypatch.setattr("rag_eval.api.probe_model_requirement", lambda *_: pytest.fail("model probe"))
    monkeypatch.setattr("rag_eval.systems.httpx.get", lambda *_a, **_k: pytest.fail("service probe"))
    client = TestClient(create_app(service, start_supervisor=False))
    url = "http://127.0.0.1:49153"
    response = client.post(
        "/api/v1/product/systems/test-draft",
        json={
            "connection": {
                **connection().model_dump(mode="json"),
                "connection_mode": "direct_service",
                "service_url": url,
            },
            "secrets": {"LIGHTRAG_API_KEY": "test-key"},
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == ("passed" if ready else "failed")
    assert "test-key" not in response.text
    if ready:
        assert "unverified" in response.json()["model"]["message"]
    assert calls == [
        {
            "RAG_EVAL_CONNECTION_MODE": "direct_service",
            "RAG_EVAL_SERVICE_URL": url,
            "LIGHTRAG_API_KEY": "test-key",
        },
        "stopped",
    ]


def test_direct_system_api_exposes_boundary_and_rejects_platform_models(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    client = TestClient(create_app(service, start_supervisor=False))
    saved = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                "system_id": "lightrag",
                "display_name": "Existing LightRAG",
                "profile_id": "lightrag",
                "profile_version": "1.0.2",
                "execution_provider": "local",
                "connection_mode": "direct_service",
                "service_url": "http://127.0.0.1:49153",
                "logical_endpoint_ref": "ollama.local",
            }
        },
    )
    assert saved.status_code == 200
    assert saved.json()["connection_mode"] == "direct_service"
    assert saved.json()["provenance_capability"] == "answer_only"
    assert saved.json()["service_url"] == "http://127.0.0.1:49153"

    draft = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            "mode": "basic",
            "dataset_release_id": "release-direct",
            "system_id": "lightrag",
            "profile_id": "lightrag",
            "profile_version": "1.0.2",
            "display_name": "direct",
            "generation_provider_id": "provider-a",
            "generation_model": "model-a",
            "embedding_provider_id": "provider-a",
            "embedding_model": "embed-a",
        },
    )
    assert draft.status_code == 400
    assert "owns its model configuration" in draft.json()["detail"]


def _lightrag_worker(service, monkeypatch, details):
    checks = []

    def health():
        checks.append(True)
        return SimpleNamespace(
            ready=True,
            identity=SimpleNamespace(system_id="lightrag", adapter_id="lightrag"),
            details=details,
        )

    handle = SimpleNamespace(
        client=SimpleNamespace(
            health=health, query=lambda *_: pytest.fail("unexpected query")
        ),
        stop=lambda: None,
    )
    monkeypatch.setattr(
        service.providers.get("local"), "start", lambda _request: handle
    )
    monkeypatch.setattr(
        "rag_eval.api.probe_model_requirement",
        lambda _: (ConnectionComponentStatus.PASSED, None),
    )
    return checks


def _mix_target(*, protected=True):
    return {
        "target_source_digest": "sha256:" + "a" * 64,
        "evaluation_capabilities": {
            "query_modes": ["naive", "mix"],
            "stage_trace_modes": ["mix"],
            "protected_text_modes": ["mix"] if protected else [],
            "context_policies": ["native", "protected_text_kg"],
            "trace_schema_version": "1.2",
        },
    }


def _protected_mix(**overrides):
    return {"query_mode": "mix", "context_policy": "protected_text_kg", **overrides}


def _lightrag_preflight(tmp_path, monkeypatch, target, **settings):
    service = PlatformService(PlatformPaths(tmp_path))
    checks = _lightrag_worker(service, monkeypatch, target)
    candidate = {
        **connection().model_dump(mode="json"),
        "profile_version": "1.1.0",
        **settings,
    }
    client = TestClient(create_app(service, start_supervisor=False))
    response = client.post(
        "/api/v1/product/systems/test-draft", json={"connection": candidate}
    )
    if response.status_code == 200 and response.json()["status"] == "passed":
        assert len(checks) == 1
    return response


def _preflight_rejection_reason(response):
    if response.status_code == 200:
        result = response.json()
        assert result["status"] == result["worker"]["status"] == "failed"
        return result["worker"]["message"]
    assert response.status_code in (400, 422), response.text
    return str(response.json()["detail"])


@pytest.mark.parametrize(
    "missing",
    [
        "target_source_digest",
        "query_modes",
        "stage_trace_modes",
        "context_policies",
        "protected_text_modes",
        "trace_schema_version",
        None,
    ],
)
def test_mix_preflight_verifies_installed_source_and_capabilities(
    tmp_path, monkeypatch, missing
):
    target = _mix_target()
    pin = target["target_source_digest"]
    if missing == "target_source_digest":
        target[missing] = "sha256:" + "b" * 64
    elif missing:
        del target["evaluation_capabilities"][missing]
    response = _lightrag_preflight(
        tmp_path,
        monkeypatch,
        target,
        connection_id="target-B",
        adapter_overrides=_protected_mix(expected_target_source_digest=pin),
    )
    assert response.status_code == 200, response.text
    assert response.json()["connection_id"] == "target-B"
    worker = response.json()["worker"]
    assert worker["status"] == ("failed" if missing else "passed")
    if missing:
        assert "LightRAG" in worker["message"]


@pytest.mark.parametrize(
    "missing",
    ["query_modes", "context_policies", "protected_text_modes", None],
)
def test_direct_lightrag_mix_requires_query_support_without_provenance(
    tmp_path, monkeypatch, missing
):
    capabilities = {
        "query_modes": ["mix"],
        "context_policies": ["protected_text_kg"],
        "protected_text_modes": ["mix"],
    }
    if missing:
        del capabilities[missing]
    target = {
        "endpoint": "external_service",
        "provenance_capability": "answer_only",
        "evaluation_capabilities": capabilities,
    }
    response = _lightrag_preflight(
        tmp_path,
        monkeypatch,
        target,
        connection_mode="direct_service",
        service_url="http://127.0.0.1:49153",
        adapter_overrides=_protected_mix(),
    )
    if missing:
        assert "LightRAG" in _preflight_rejection_reason(response)
    else:
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "passed"
        assert "unverified" in response.json()["model"]["message"]


@pytest.mark.parametrize("version", ["1.0.2", "1.1.0"])
def test_lightrag_default_naive_accepts_target_without_graph_capabilities(
    tmp_path, monkeypatch, version
):
    response = _lightrag_preflight(tmp_path, monkeypatch, {}, profile_version=version)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "passed"


@pytest.mark.parametrize(
    ("modes", "overrides"),
    [(["mix"], {}), (["mix", 0], _protected_mix())],
    ids=["advertised-modes-exclude-naive", "malformed-mode-list"],
)
def test_lightrag_preflight_honors_declared_modes(
    tmp_path, monkeypatch, modes, overrides
):
    target = _mix_target()
    target["evaluation_capabilities"]["query_modes"] = modes
    response = _lightrag_preflight(
        tmp_path, monkeypatch, target, adapter_overrides=overrides
    )
    assert "LightRAG" in _preflight_rejection_reason(response)


@pytest.mark.parametrize(
    ("version", "overrides"),
    [
        ("1.1.0", {"context_policy": "protected_text_kg"}),
        ("1.1.0", {"query_mode": "naive", "context_policy": "protected_text_kg"}),
        ("1.0.2", {"query_mode": "mix"}),
        ("1.1.0", {"query_mode": "mix", "protected_text_tokens": 128}),
        ("1.1.0", _protected_mix(protected_text_tokens=True)),
        ("1.1.0", _protected_mix(protected_text_tokens=0)),
        ("1.1.0", _protected_mix(protected_text_tokens=129, max_context_tokens=128)),
    ],
    ids=[
        "implicit-naive",
        "explicit-naive",
        "retired-mode",
        "native-reservation",
        "boolean-reservation",
        "empty-reservation",
        "oversize-reservation",
    ],
)
def test_lightrag_preflight_rejects_invalid_effective_policy(
    tmp_path, monkeypatch, version, overrides
):
    # Even an installation that supports Mix cannot expand an older profile.
    response = _lightrag_preflight(
        tmp_path,
        monkeypatch,
        _mix_target(),
        profile_version=version,
        adapter_overrides=overrides,
    )
    message = _preflight_rejection_reason(response)
    assert message and any(
        word in message.lower() for word in ("mode", "protected", "policy")
    )


@pytest.mark.parametrize(("budget", "expected"), [(127, "failed"), (128, "passed")])
def test_lightrag_preflight_checks_reservation_against_query_budget(
    tmp_path, monkeypatch, budget, expected
):
    response = _lightrag_preflight(
        tmp_path,
        monkeypatch,
        _mix_target(),
        adapter_overrides=_protected_mix(protected_text_tokens=128),
        query_overrides={"max_context_tokens": budget},
    )
    if expected == "failed":
        assert "protected_text_tokens" in _preflight_rejection_reason(response)
    else:
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "passed"


@pytest.mark.parametrize(
    ("saved", "draft"),
    [
        ({}, {"context_policy": "protected_text_kg"}),
        (_protected_mix(), {"query_mode": "naive"}),
        (_protected_mix(protected_text_tokens=128), {"context_policy": "native"}),
        (_protected_mix(protected_text_tokens=128), {"max_context_tokens": 127}),
    ],
    ids=["implicit-naive", "changed-mode", "inherited-reservation", "changed-budget"],
)
def test_lightrag_product_draft_rejects_invalid_merged_policy(tmp_path, saved, draft):
    profile = resources(tmp_path).profiles.get("lightrag", "1.1.0")
    candidate = connection().model_copy(
        update={"profile_version": "1.1.0", "adapter_overrides": saved}
    )
    evaluation = EvaluationDraft(
        dataset_release_id="release",
        system_id="lightrag",
        profile_id="lightrag",
        profile_version="1.1.0",
        display_name="Policy",
        adapter_overrides=draft,
    )
    with pytest.raises(ValueError, match="(?i)naive|protected|policy"):
        canonical_experiment(evaluation, candidate, profile, case_ids=["case-1"])


def _ready_lightrag_service(
    tmp_path, monkeypatch, target, version, saved_overrides, **settings
):
    service, client, release_id = _native_product_service(tmp_path)
    checks = _lightrag_worker(service, monkeypatch, target)
    candidate = {
        **connection().model_dump(mode="json"),
        "profile_version": version,
        "adapter_overrides": saved_overrides,
        **settings,
    }
    assert service.products is not None
    previous = service.products.get_connection("lightrag")
    saved = client.post(
        "/api/v1/product/systems",
        json={
            "connection": candidate,
            "expected_updated_at": previous.updated_at.isoformat(),
        },
    )
    assert saved.status_code == 200, saved.text
    ready = client.post("/api/v1/product/systems/lightrag/test")
    assert ready.status_code == 200 and ready.json()["status"] == "passed", ready.text
    assert len(checks) == 1
    return service, client, release_id, checks


def _naive_lightrag_preview(client, release_id, version):
    draft = client.post(
        "/api/v1/product/evaluation-drafts",
        json={**_native_draft(release_id), "profile_version": version},
    )
    assert draft.status_code == 200, draft.text
    preview = client.get(
        f"/api/v1/product/evaluation-drafts/{draft.json()['draft_id']}/preview"
    )
    assert preview.status_code == 200, preview.text
    spec = preview.json()["experiment"]
    assert spec["adapter_config"]["query_mode"] == "naive"
    return spec


@pytest.mark.parametrize("mode", ["managed_worker", "direct_service"])
def test_advanced_lightrag_service_url_must_match_tested_connection(
    tmp_path, monkeypatch, mode
):
    approved = "http://127.0.0.1:49153" if mode == "direct_service" else None
    service, client, release_id, _ = _ready_lightrag_service(
        tmp_path,
        monkeypatch,
        {},
        "1.1.0",
        {},
        connection_mode=mode,
        service_url=approved,
    )
    spec = _naive_lightrag_preview(client, release_id, "1.1.0")
    assert spec["adapter_config"].get("service_url") == approved
    altered = {**spec["adapter_config"], "service_url": "http://127.0.0.1:49154"}
    rejected = client.post(
        "/api/v1/experiments", json={**spec, "adapter_config": altered}
    )
    assert rejected.status_code in (400, 422), rejected.text
    assert rejected.json()["detail"]
    assert service.experiments.list() == []
    assert service.resolved_run_plans.list() == []
    accepted = client.post("/api/v1/experiments", json=spec)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["adapter_config"].get("service_url") == approved


@pytest.mark.parametrize("already_saved", [False, True], ids=["create", "queue"])
@pytest.mark.parametrize(
    ("version", "target"),
    [("1.0.2", _mix_target()), ("1.1.0", {})],
    ids=["profile-forbids-mix", "target-lacks-mix"],
)
def test_advanced_lightrag_experiment_cannot_bypass_naive_readiness(
    tmp_path, monkeypatch, version, target, already_saved
):
    service, client, release_id, _ = _ready_lightrag_service(
        tmp_path, monkeypatch, target, version, {}
    )
    spec = _naive_lightrag_preview(client, release_id, version)
    spec["adapter_config"]["query_mode"] = "mix"
    if already_saved:
        # Persisted experiments from before the fix must face the same checks at queue time.
        service.experiments.create(ExperimentSpec.model_validate(spec))
        response = client.post(f"/api/v1/experiments/{spec['experiment_id']}/runs")
    else:
        response = client.post("/api/v1/experiments", json=spec)
    assert response.status_code in (400, 422), response.text
    assert response.json()["detail"]
    assert service.jobs.list() == []
    assert service.resolved_run_plans.list() == []
    if not already_saved:
        assert service.experiments.list() == []


@pytest.mark.parametrize(
    "target_changed", [False, True], ids=["supported", "support-lost"]
)
def test_advanced_lightrag_checks_mix_on_create_and_again_at_queue(
    tmp_path, monkeypatch, target_changed
):
    target = _mix_target()
    service, client, release_id, checks = _ready_lightrag_service(
        tmp_path, monkeypatch, target, "1.1.0", {}
    )
    spec = _naive_lightrag_preview(client, release_id, "1.1.0")
    spec["adapter_config"]["query_mode"] = "mix"
    assert len(checks) == 1
    created = client.post("/api/v1/experiments", json=spec)
    assert created.status_code == 200, created.text
    assert created.json()["adapter_config"]["query_mode"] == "mix"
    assert len(checks) == 2
    if target_changed:
        target["evaluation_capabilities"]["query_modes"] = ["naive"]
    queued = client.post(f"/api/v1/experiments/{spec['experiment_id']}/runs")
    if target_changed:
        assert queued.status_code in (400, 422), queued.text
        assert queued.json()["detail"]
        assert service.jobs.list() == []
    else:
        assert queued.status_code == 200, queued.text
        assert queued.json()["status"] == "queued"
        assert len(service.jobs.list()) == 1
    assert len(checks) == 3


@pytest.mark.parametrize(
    (
        "saved_overrides",
        "draft_overrides",
        "query",
        "target",
        "checks_expected",
        "error",
    ),
    [
        pytest.param({}, {}, {}, {}, 1, None, id="unchanged-naive"),
        pytest.param({}, {"query_mode": "mix"}, {}, {}, 2, "LightRAG", id="mode-only"),
        pytest.param(
            {}, _protected_mix(), {}, {}, 2, "LightRAG", id="unsupported-change"
        ),
        pytest.param(
            {}, _protected_mix(), {}, _mix_target(), 2, None, id="supported-change"
        ),
        pytest.param(
            {},
            {"expected_target_source_digest": "sha256:" + "b" * 64},
            {},
            _mix_target(),
            2,
            "LightRAG",
            id="digest-only",
        ),
        pytest.param(
            {"query_mode": "mix"},
            {"context_policy": "protected_text_kg"},
            {},
            _mix_target(protected=False),
            2,
            "LightRAG",
            id="policy-only",
        ),
        pytest.param(
            _protected_mix(protected_text_tokens=128, max_context_tokens=128),
            {},
            {"max_context_tokens": 128},
            _mix_target(),
            1,
            None,
            id="exact-budget",
        ),
        pytest.param(
            _protected_mix(protected_text_tokens=128),
            {},
            {"max_context_tokens": 127},
            _mix_target(),
            1,
            "protected_text_tokens",
            id="query-budget-too-small",
        ),
    ],
)
def test_lightrag_queue_rechecks_changed_target_requirements_only(
    tmp_path,
    monkeypatch,
    saved_overrides,
    draft_overrides,
    query,
    target,
    checks_expected,
    error,
):
    service, client, release_id, checks = _ready_lightrag_service(
        tmp_path, monkeypatch, target, "1.1.0", saved_overrides
    )
    draft = client.post(
        "/api/v1/product/evaluation-drafts",
        json={
            **_native_draft(release_id),
            "profile_version": "1.1.0",
            "adapter_overrides": draft_overrides,
            "query_overrides": query,
        },
    )
    assert draft.status_code == 200, draft.text
    url = f"/api/v1/product/evaluation-drafts/{draft.json()['draft_id']}"
    preview = client.get(f"{url}/preview")
    assert len(checks) == checks_expected
    if error:
        assert preview.status_code in (400, 422), preview.text
        assert error in preview.json()["detail"]
        response = client.post(
            f"{url}/finalize",
            json={"queue": True, "preview_digest": "sha256:" + "0" * 64},
        )
        assert response.status_code == 409, response.text
        assert service.jobs.list() == []
        assert service.experiments.list() == []
        with pytest.raises(FileNotFoundError):
            service.products.get_submission(draft.json()["draft_id"])
    else:
        assert preview.status_code == 200, preview.text
        response = client.post(
            f"{url}/finalize",
            json={"queue": True, "preview_digest": preview.json()["preview_digest"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["job"]["status"] == "queued"
        settings = response.json()["experiment"]["adapter_config"]
        for key, value in {**saved_overrides, **draft_overrides}.items():
            assert settings[key] == value
        assert len(service.jobs.list()) == 1
    # Only a validated preview can trigger another capability probe at admission.
    assert len(checks) == (checks_expected if error else 1 + 2 * (checks_expected - 1))
    assert (
        service.products.get_connection("lightrag").adapter_overrides == saved_overrides
    )


def test_stale_submission_does_not_probe_a_new_worker_target(tmp_path, monkeypatch):
    service, client, release_id, checks = _ready_lightrag_service(
        tmp_path, monkeypatch, _mix_target(), "1.1.0", {}
    )
    drafts = "/api/v1/product/evaluation-drafts"
    payload = {**_native_draft(release_id), "profile_version": "1.1.0"}
    saved = client.post(drafts, json=payload).json()
    url = f"{drafts}/{saved['draft_id']}"
    first = client.get(f"{url}/preview").json()
    assert len(checks) == 1
    changed = client.post(
        drafts,
        json={
            **payload,
            "draft_id": saved["draft_id"],
            "adapter_overrides": {"query_mode": "mix"},
        },
    )
    assert changed.status_code == 200

    stale = client.post(f"{url}/finalize", json={"preview_digest": first["preview_digest"]})

    assert stale.status_code == 409
    assert len(checks) == 1
    assert service.jobs.list() == []


def test_edit_during_worker_probe_wins_and_requires_another_preview(tmp_path, monkeypatch):
    service, client, release_id, checks = _ready_lightrag_service(
        tmp_path, monkeypatch, _mix_target(), "1.1.0", {}
    )
    drafts = "/api/v1/product/evaluation-drafts"
    payload = {
        **_native_draft(release_id),
        "profile_version": "1.1.0",
        "adapter_overrides": {"query_mode": "mix"},
    }
    saved = client.post(drafts, json=payload).json()
    url = f"{drafts}/{saved['draft_id']}"
    preview = client.get(f"{url}/preview").json()
    provider = service.providers.get("local")
    start = provider.start
    attempts = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        def edit_while_starting(request):
            updated = {**payload, "draft_id": saved["draft_id"], "repetitions": 2}
            attempts.append(pool.submit(client.post, drafts, json=updated))
            wait(attempts, timeout=0.75)
            return start(request)

        monkeypatch.setattr(provider, "start", edit_while_starting)
        stale = client.post(f"{url}/finalize", json={"preview_digest": preview["preview_digest"]})

    assert len(attempts) == 1
    assert attempts[0].result().status_code == 200
    assert stale.status_code == 409
    assert len(checks) == 3
    assert service.jobs.list() == []
    assert service.experiments.list() == []
