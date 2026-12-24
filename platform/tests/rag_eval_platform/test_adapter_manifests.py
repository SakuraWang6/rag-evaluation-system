"""The optional demo adapter follows exactly the same product flow as a real Worker."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.api import create_app
from rag_eval.jobs import JobStatus
from rag_eval.runs import ArtifactV2Reader
from rag_eval.runs.plans import digest_json
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_bundle_v3 import _release_context
from tests.rag_eval_platform.test_executor_integration import require_loopback_bind
from tests.rag_eval_platform.test_system_routing_and_readiness import (
    FakeSecrets,
    connection,
)

DEMO = Path(__file__).resolve().parents[2] / "examples/adapters/fake.json"


def test_demo_manifest_runs_through_product_api_without_model_or_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_loopback_bind()
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(DEMO.parent))
    monkeypatch.setenv("RAG_EVAL_DEMO_WORKER_PYTHON", sys.executable)
    monkeypatch.setattr(
        "rag_eval.api.probe_model_requirement", lambda *_: pytest.fail("model probe")
    )
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    _, formal, release, _, _ = _release_context(tmp_path / "fixture")
    service.formal_datasets = service.executor.benchmark_service = formal
    client = TestClient(create_app(service, start_supervisor=False))
    assert client.get("/api/v1/product/systems").json() == []
    profiles = client.get("/api/v1/product/profiles").json()
    demo = next(item for item in profiles if item["profile_id"] == "demo")
    assert demo["model_binding"] == "worker_managed"
    assert not demo["docker_available"] and not demo["direct_service_supported"]
    assert "adapter_factory" not in demo
    ids = {key: demo[key] for key in ("system_id", "profile_id", "profile_version")}
    saved = client.post(
        "/api/v1/product/systems",
        json={
            "connection": {
                **ids,
                "display_name": demo["display_name"],
                "logical_endpoint_ref": demo["default_logical_endpoint"],
            }
        },
    )
    assert saved.status_code == 200, saved.text
    tested = client.post("/api/v1/product/systems/fake-rag/test")
    assert tested.json()["status"] == "passed", tested.text
    assert "no separate model probe" in tested.json()["model"]["message"]
    draft = client.post(
        "/api/v1/product/evaluation-drafts",
        json={**ids, "dataset_release_id": release.release_id},
    )
    assert draft.status_code == 200, draft.text
    url = f"/api/v1/product/evaluation-drafts/{draft.json()['draft_id']}"
    preview = client.get(f"{url}/preview")
    assert preview.status_code == 200, preview.text
    result = client.post(
        f"{url}/finalize", json={"preview_digest": preview.json()["preview_digest"]}
    )
    assert result.status_code == 200, result.text
    assert "model" not in result.json()["experiment"]["adapter_config"]
    assert service.supervisor.run_once()
    job = service.jobs.get(result.json()["job"]["job_id"])
    assert job.status == JobStatus.COMPLETED, job.error
    assert job.run_id
    artifact = ArtifactV2Reader(service.paths.runs / job.run_id / "artifact-v2")
    assert artifact.verify().valid
    assert artifact.cases()[0].adapter_result.system_version == "fake-rag-2"


def test_only_declared_profiles_supply_images_and_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra = tmp_path / "profiles"
    extra.mkdir()
    manifest = json.loads(DEMO.read_text())
    manifest.update(
        docker_image="example/demo:1",
        direct_service_supported=True,
        direct_service_credential_key="DEMO_API_KEY",
    )
    (extra / "extra.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(extra))
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    client = TestClient(create_app(service, start_supervisor=False))
    profiles = client.get("/api/v1/product/profiles").json()
    demo = next(item for item in profiles if item["profile_id"] == "demo")
    assert demo["docker_available"] and demo["direct_service_supported"]
    assert demo["direct_service_credential_key"] == "DEMO_API_KEY"
    assert service.providers.get("docker").image_by_adapter["fake"] == "example/demo:1"
    assert {
        item["profile_version"]: item["query_modes"]
        for item in profiles
        if item["adapter_id"] == "lightrag"
    } == {
        "1.0.0": ["naive"],
        "1.0.1": ["naive"],
        "1.0.2": ["naive"],
        "1.1.0": ["naive", "local", "global", "hybrid", "mix"],
    }
    assert all(
        not item["managed_credential_keys"]
        for item in profiles
        if item["adapter_id"] == "rag-anything"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"system_id": "lightrag"},
        {"adapter_factory": "rag_eval_lightrag_adapter.adapter:create_worker_definition"},
        {"adapter_factory": "rag_eval_lightrag_adapter:create_worker_definition"},
        {"adapter_id": "fake", "profile_id": "rag_anything"},
        {"managed_credential_keys": ["PYTHONPATH"]},
        {"direct_service_credential_key": "SECRET_API_KEY"},
        {"model_binding": "unknown"},
        {"retrieval_supported": False},
        {"offline_bindings": ["deterministic_hash"]},
    ],
)
def test_ambiguous_or_unsafe_manifests_fail_at_startup(
    tmp_path, monkeypatch, changes
) -> None:
    manifest = json.loads(DEMO.read_text())
    (tmp_path / "invalid.json").write_text(json.dumps({**manifest, **changes}))
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        SystemProfileRegistry()


def test_profile_and_mode_gate_credential_forwarding(tmp_path: Path) -> None:
    service = PlatformService(PlatformPaths(tmp_path))
    secrets = FakeSecrets()
    service.system_resolver.secrets = secrets
    managed = connection().model_copy(
        update={
            "secret_bindings": {
                "LLM_BINDING_API_KEY": secrets.set("model-only"),
                "LIGHTRAG_API_KEY": secrets.set("service-only"),
            }
        }
    )
    direct = managed.model_copy(
        update={
            "connection_mode": "direct_service",
            "service_url": "https://example.invalid",
        }
    )
    resolve = service.system_resolver.resolve_candidate
    assert "LIGHTRAG_API_KEY" not in resolve(managed).command.environment
    assert "LLM_BINDING_API_KEY" not in resolve(direct).command.environment
    assert resolve(direct).command.environment["LIGHTRAG_API_KEY"] == "service-only"
    with pytest.raises(ValueError, match="unsupported transient"):
        resolve(direct, transient_secrets={"LLM_BINDING_API_KEY": "no"})
    other = direct.model_copy(
        update={
            "system_id": "rag-anything",
            "profile_id": "rag-anything",
            "profile_version": "1.0.1",
        }
    )
    with pytest.raises(ValueError, match="does not support direct"):
        resolve(other)


def test_profile_digest_includes_all_resolved_capabilities(tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(DEMO.parent))
    service = PlatformService(PlatformPaths(tmp_path))
    registry = service.products.profiles
    for profile in registry.list():
        saved = service.products.save_connection(
            connection(endpoint=profile.default_logical_endpoint).model_copy(
                update={
                    "system_id": profile.system_id,
                    "profile_id": profile.profile_id,
                    "profile_version": profile.profile_version,
                }
            )
        )
        plan = service.system_resolver.plan_identity(
            saved.key, expected_adapter_id=profile.adapter_id
        )
        assert plan.worker_profile_digest == digest_json(
            profile.model_dump(mode="json")
        )

    assert registry.latest("closed-book").retrieval_supported is False
    assert "deterministic_hash" in registry.latest("hybrid-rag").offline_bindings
    latest = registry.latest("lightrag").defaults["adapter_config"]
    assert latest["query_mode"] == "naive"
    assert latest["context_policy"] == "native"


def test_profile_capability_change_invalidates_the_plan_identity(tmp_path, monkeypatch):
    directory = tmp_path / "profiles"
    directory.mkdir()
    monkeypatch.setenv("RAG_EVAL_ADAPTER_MANIFEST_DIR", str(directory))
    manifest = json.loads(DEMO.read_text())
    manifest.update(
        model_binding="independent", default_logical_endpoint="ollama.local"
    )

    def resolve(**capabilities):
        (directory / "worker.json").write_text(json.dumps(manifest | capabilities))
        service = PlatformService(PlatformPaths(tmp_path / "home"))
        saved = service.products.save_connection(
            connection().model_copy(
                update={
                    "system_id": manifest["system_id"],
                    "profile_id": manifest["profile_id"],
                    "profile_version": manifest["versions"][0]["profile_version"],
                }
            )
        )
        return service.system_resolver.plan_identity(
            saved.key, expected_adapter_id=manifest["adapter_id"]
        )

    original = resolve()
    assert original == resolve(retrieval_supported=True, offline_bindings=[])
    for changed in (
        resolve(retrieval_supported=False),
        resolve(offline_bindings=["deterministic"]),
    ):
        assert changed.worker_profile_version == original.worker_profile_version
        assert changed.worker_profile_digest != original.worker_profile_digest
        assert changed.system_config_digest != original.system_config_digest


def test_generation_only_worker_cannot_receive_retrieval_credentials(
    tmp_path: Path,
) -> None:
    resolve = PlatformService(PlatformPaths(tmp_path)).system_resolver.resolve_candidate
    closed, hybrid = (
        connection().model_copy(
            update={"profile_id": name, "system_id": name, "profile_version": "1.0.0"}
        )
        for name in ("closed-book", "hybrid-rag")
    )
    for key in ("EMBEDDING_BINDING_API_KEY", "RERANK_BINDING_API_KEY"):
        with pytest.raises(ValueError, match="unsupported transient"):
            resolve(closed, transient_secrets={key: "demo"})
        resolved = resolve(hybrid, transient_secrets={key: "demo"})
        assert resolved.command.environment[key] == "demo"
