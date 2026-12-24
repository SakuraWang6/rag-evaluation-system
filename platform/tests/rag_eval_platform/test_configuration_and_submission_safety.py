from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.contracts.run import (
    ExperimentSpec,
    RuntimeModelBinding,
    RuntimeModelSelection,
)
from rag_eval.llm import LLMHealthStatus, runtime_provider_config_digest
from rag_eval.products import SystemConnection
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_native_formal_cutover import (
    _native_draft,
    _native_product_service,
)


class RecordingSecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.set_values: list[str] = []
        self.deleted: list[str] = []

    def set(self, value: str) -> str:
        self.set_values.append(value)
        reference = f"secret://local/ref-{len(self.set_values)}"
        self.values[reference] = value
        return reference

    def get(self, reference: str) -> str:
        return self.values[reference]

    def delete(self, reference: str) -> None:
        self.deleted.append(reference)
        self.values.pop(reference, None)


def _active_job(
    service: PlatformService,
    *,
    runtime_model_selection: RuntimeModelSelection | None = None,
):
    experiment = ExperimentSpec(
        experiment_id="active-configuration-test",
        dataset_release_id="release-fixture",
        system_id="lightrag",
        adapter_id="lightrag",
        runtime_model_selection=runtime_model_selection,
        case_selection_id="selection-fixture",
    )
    return service.jobs.create(
        experiment,
        resolved_plan=ResolvedRunPlanReferenceV2(
            path="resolved-run-plans/active-configuration-test.json",
            digest="sha256:" + "a" * 64,
        ),
        execution_provider="local",
    )


def _connection_payload(*, timeout_seconds: float = 600.0) -> dict[str, object]:
    return {
        "system_id": "lightrag",
        "display_name": "LightRAG",
        "profile_id": "lightrag",
        "profile_version": "1.0.2",
        "execution_provider": "local",
        "logical_endpoint_ref": "ollama.local",
        "request_timeout_seconds": timeout_seconds,
    }


def test_active_job_freezes_system_runtime_and_credentials(tmp_path: Path) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.products is not None
    secrets = RecordingSecrets()
    credential = secrets.set("existing")
    secrets.set_values.clear()
    service.secrets = secrets  # type: ignore[assignment]
    service.system_resolver.secrets = secrets  # type: ignore[assignment]
    service.products.save_connection(
        SystemConnection(
            **_connection_payload(),
            python_executable=sys.executable,
            secret_bindings={"LLM_BINDING_API_KEY": credential},
        )
    )
    loaded_updated_at = service.products.get_connection("lightrag").updated_at.isoformat()
    job = _active_job(service)
    client = TestClient(create_app(service, start_supervisor=False))

    changed = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(timeout_seconds=601),
            "secrets": {},
        },
    )
    assert changed.status_code == 409
    assert job.job_id in changed.text

    rotated = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(),
            "secrets": {"LLM_BINDING_API_KEY": "replacement"},
        },
    )
    assert rotated.status_code == 409
    assert secrets.set_values == []
    assert secrets.values[credential] == "existing"

    removed_secret = client.delete(
        "/api/v1/product/systems/lightrag/secrets/LLM_BINDING_API_KEY",
        params={"expected_updated_at": loaded_updated_at},
    )
    assert removed_secret.status_code == 409
    assert secrets.deleted == []
    assert client.delete(
        "/api/v1/product/systems/lightrag",
        params={"expected_updated_at": loaded_updated_at},
    ).status_code == 409

    # Presentation-only edits do not alter the frozen launch digest.
    renamed = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                **_connection_payload(),
                "display_name": "Renamed only",
            },
            "secrets": {},
            "expected_updated_at": loaded_updated_at,
        },
    )
    assert renamed.status_code == 200
    assert renamed.json()["display_name"] == "Renamed only"


def test_product_system_mutations_reject_stale_browser_versions(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    secrets = RecordingSecrets()
    service.secrets = secrets  # type: ignore[assignment]
    service.system_resolver.secrets = secrets  # type: ignore[assignment]
    client = TestClient(create_app(service, start_supervisor=False))

    created = client.post(
        "/api/v1/product/systems",
        json={
            "connection": _connection_payload(),
            "secrets": {"LLM_BINDING_API_KEY": "first"},
        },
    )
    assert created.status_code == 200
    stale_version = created.json()["updated_at"]
    assert created.json()["configuration_digest"].startswith("sha256:")

    updated = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                **_connection_payload(),
                "display_name": "First browser update",
            },
            "secrets": {},
            "expected_updated_at": stale_version,
        },
    )
    assert updated.status_code == 200
    current_version = updated.json()["updated_at"]

    missing_version = client.post(
        "/api/v1/product/systems",
        json={"connection": _connection_payload(), "secrets": {}},
    )
    assert missing_version.status_code == 409

    stale_save = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                **_connection_payload(),
                "display_name": "Stale overwrite",
            },
            "secrets": {},
            "expected_updated_at": stale_version,
        },
    )
    assert stale_save.status_code == 409
    assert client.get("/api/v1/product/systems").json()[0]["display_name"] == (
        "First browser update"
    )

    stale_revoke = client.delete(
        "/api/v1/product/systems/lightrag/secrets/LLM_BINDING_API_KEY",
        params={"expected_updated_at": stale_version},
    )
    assert stale_revoke.status_code == 409
    assert secrets.deleted == []

    stale_delete = client.delete(
        "/api/v1/product/systems/lightrag",
        params={"expected_updated_at": stale_version},
    )
    assert stale_delete.status_code == 409

    deleted = client.delete(
        "/api/v1/product/systems/lightrag",
        params={"expected_updated_at": current_version},
    )
    assert deleted.status_code == 200
    assert secrets.deleted == ["secret://local/ref-1"]


def test_active_job_freezes_referenced_llm_provider_route_and_secret(
    tmp_path: Path,
) -> None:
    service = PlatformService(
        PlatformPaths(tmp_path / "platform"), product_enabled=True
    )
    assert service.llm is not None
    secrets = RecordingSecrets()
    service.secrets = secrets  # type: ignore[assignment]
    service.system_resolver.secrets = secrets  # type: ignore[assignment]
    current = service.llm.current()
    provider = current.providers[0]
    selection = RuntimeModelSelection(
        generation=RuntimeModelBinding(
            provider_id=provider.provider_id,
            provider_kind=provider.kind.value,
            logical_endpoint_ref=f"llm-provider.{provider.provider_id}",
            model=provider.model,
            provider_config_digest=runtime_provider_config_digest(provider),
            api_key_configured=False,
        ),
        embedding=RuntimeModelBinding(
            provider_id=provider.provider_id,
            provider_kind=provider.kind.value,
            logical_endpoint_ref=f"llm-provider.{provider.provider_id}",
            model=provider.embedding_model or "bge-m3:latest",
            provider_config_digest=runtime_provider_config_digest(provider),
            api_key_configured=False,
        ),
    )
    job = _active_job(service, runtime_model_selection=selection)
    client = TestClient(create_app(service, start_supervisor=False))
    view = client.get("/api/v1/product/llm/config").json()
    local = {
        key: value
        for key, value in view["providers"][0].items()
        if key
        in {
            "provider_id",
            "display_name",
            "kind",
            "endpoint",
            "model",
            "embedding_model",
            "enabled",
        }
    }

    route_changed = client.put(
        "/api/v1/product/llm/config",
        json={
            "base_revision_id": view["revision_id"],
            "providers": [
                {**local, "endpoint": "http://127.0.0.1:19999"}
            ],
            "bindings": view["bindings"],
        },
    )
    assert route_changed.status_code == 409
    assert job.job_id in route_changed.text

    secret_changed = client.put(
        "/api/v1/product/llm/config",
        json={
            "base_revision_id": view["revision_id"],
            "providers": [local],
            "bindings": view["bindings"],
            "secrets": {provider.provider_id: "must-not-be-stored"},
        },
    )
    assert secret_changed.status_code == 409
    assert secrets.set_values == []

    removed = client.put(
        "/api/v1/product/llm/config",
        json={
            "base_revision_id": view["revision_id"],
            "providers": [],
            "bindings": view["bindings"],
        },
    )
    assert removed.status_code == 409


def test_finalize_is_durable_and_idempotent_even_after_job_terminal_state(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    draft_payload = _native_draft(release_id)
    created = client.post(
        "/api/v1/product/evaluation-drafts", json=draft_payload
    )
    draft_id = created.json()["draft_id"]
    url = f"/api/v1/product/evaluation-drafts/{draft_id}"
    preview = client.get(f"{url}/preview")
    assert preview.status_code == 200, preview.text

    def finalize():
        return client.post(
            f"{url}/finalize", json={"preview_digest": preview.json()["preview_digest"]}
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _index: finalize(), range(12)))

    assert {response.status_code for response in responses} == {200}
    assert sum(not response.json()["replayed"] for response in responses) == 1
    first = responses[0]
    assert {
        response.json()["submission"]["submission_id"]
        for response in responses
    } == {draft_id}
    assert {
        response.json()["job"]["job_id"] for response in responses
    } == {first.json()["job"]["job_id"]}
    assert len(service.jobs.list()) == 1
    service.jobs.request_cancel(first.json()["job"]["job_id"])

    terminal_retry = finalize()
    assert terminal_retry.status_code == 200
    assert terminal_retry.json()["replayed"] is True
    assert terminal_retry.json()["job"]["job_id"] == first.json()["job"]["job_id"]
    assert terminal_retry.json()["job"]["status"] == "cancelled"
    assert len(service.jobs.list()) == 1
    assert len(service.products.submissions.list()) == 1  # type: ignore[union-attr]

    edited = client.post(
        "/api/v1/product/evaluation-drafts",
        json={**draft_payload, "draft_id": draft_id, "seed": 7},
    )
    assert edited.status_code == 400
    assert "already finalized" in edited.text

    rerun_draft = client.post(
        "/api/v1/product/evaluation-drafts", json=draft_payload
    )
    rerun_url = f"/api/v1/product/evaluation-drafts/{rerun_draft.json()['draft_id']}"
    rerun_preview = client.get(f"{rerun_url}/preview")
    assert rerun_preview.status_code == 200, rerun_preview.text
    rerun = client.post(
        f"{rerun_url}/finalize",
        json={"preview_digest": rerun_preview.json()["preview_digest"]},
    )
    assert rerun.status_code == 200
    assert rerun.json()["replayed"] is False
    assert rerun.json()["submission"]["submission_id"] != draft_id
    assert rerun.json()["job"]["job_id"] != first.json()["job"]["job_id"]
    assert len(service.jobs.list()) == 2


@pytest.mark.parametrize("missing_role", ["generation", "embedding"])
def test_finalize_rechecks_typed_healthy_model_catalogues(
    tmp_path: Path,
    missing_role: str,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    assert service.llm is not None
    provider = service.llm.current().providers[0]
    generation_model = provider.model
    embedding_model = provider.embedding_model or "bge-m3:latest"
    service.llm.update_health(
        provider.provider_id,
        status=LLMHealthStatus.HEALTHY,
        models=[generation_model, embedding_model],
        chat_models=[generation_model],
        embedding_models=[embedding_model],
        message=None,
    )
    payload = {
        **_native_draft(release_id),
        "generation_provider_id": provider.provider_id,
        "generation_model": generation_model,
        "embedding_provider_id": provider.provider_id,
        "embedding_model": embedding_model,
    }
    created = client.post("/api/v1/product/evaluation-drafts", json=payload)
    assert created.status_code == 200
    url = f"/api/v1/product/evaluation-drafts/{created.json()['draft_id']}"
    preview = client.get(f"{url}/preview")
    assert preview.status_code == 200, preview.text

    service.llm.update_health(
        provider.provider_id,
        status=LLMHealthStatus.HEALTHY,
        models=[generation_model, embedding_model],
        chat_models=[] if missing_role == "generation" else [generation_model],
        embedding_models=[] if missing_role == "embedding" else [embedding_model],
        message=None,
    )
    finalized = client.post(
        f"{url}/finalize", json={"preview_digest": preview.json()["preview_digest"]}
    )

    assert finalized.status_code == 409
    assert f"{missing_role} model" in finalized.text
    assert service.jobs.list() == []
    assert service.experiments.list() == []
    assert service.products is not None
    assert service.products.submissions.list() == []
