from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from rag_eval.api import create_app
from rag_eval.llm import LLMHealthStatus, LLMProviderConfig, LLMProviderKind
from rag_eval.service import PlatformService

from tests.rag_eval_platform.test_native_formal_cutover import (
    _mark_connection_ready,
    _native_draft,
    _native_product_service,
)

DRAFTS = "/api/v1/product/evaluation-drafts"


def test_preview_identifies_the_saved_draft_even_when_another_page_saves_first(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    payload = _native_draft(release_id)
    saved_a = client.post(DRAFTS, json=payload).json()
    draft_id = saved_a["draft_id"]
    saved_b = client.post(
        DRAFTS, json={**payload, "draft_id": draft_id, "seed": 7, "repetitions": 2}
    ).json()

    preview = client.get(f"{DRAFTS}/{draft_id}/preview").json()

    assert saved_a["draft_digest"] != saved_b["draft_digest"]
    assert saved_b == client.get(DRAFTS).json()[0]
    assert preview["draft_digest"] == saved_b["draft_digest"]
    assert preview["experiment"]["seed"] == 7
    assert preview["experiment"]["repetitions"] == 2
    assert preview["preview_digest"].startswith("sha256:")
    assert preview["finalized"] is saved_b["finalized"] is False
    assert preview["queue_requested"] is preview["job"] is None
    assert service.resolved_run_plans.list() == []
    assert service.jobs.list() == []


def test_first_submission_must_match_exact_preview_after_another_page_edited(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    payload = _native_draft(release_id)
    draft_id = client.post(DRAFTS, json=payload).json()["draft_id"]
    url = f"{DRAFTS}/{draft_id}"
    preview_a = client.get(f"{url}/preview").json()
    assert preview_a["experiment"]["repetitions"] == 1
    response = client.post(
        DRAFTS, json={**payload, "draft_id": draft_id, "seed": 7, "repetitions": 2}
    )
    assert response.status_code == 200

    stale = client.post(
        f"{url}/finalize",
        json={"queue": True, "preview_digest": preview_a["preview_digest"]},
    )

    assert stale.status_code == 409
    assert "preview" in stale.text.lower()
    assert service.products is not None
    assert service.products.submissions.list() == []
    assert (
        service.resolved_run_plans.list()
        == service.experiments.list()
        == service.jobs.list()
        == []
    )
    preview_b = client.get(f"{url}/preview").json()
    queued = client.post(
        f"{url}/finalize",
        json={"queue": True, "preview_digest": preview_b["preview_digest"]},
    )
    assert queued.status_code == 200
    assert queued.json()["job"]["experiment"] == preview_b["experiment"]
    assert queued.json()["replayed"] is False
    assert queued.json()["submission"]["preview_digest"] == preview_b["preview_digest"]


def test_old_unversioned_submission_cannot_queue_an_unseen_revision(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    payload = _native_draft(release_id)
    draft_id = client.post(DRAFTS, json=payload).json()["draft_id"]
    url = f"{DRAFTS}/{draft_id}"
    assert client.get(f"{url}/preview").status_code == 200
    assert (
        client.post(
            DRAFTS, json={**payload, "draft_id": draft_id, "seed": 7, "repetitions": 2}
        ).status_code
        == 200
    )

    assert client.post(f"{url}/finalize", json={"queue": True}).status_code == 422
    assert client.post(f"{url}/finalize").status_code == 422
    assert service.jobs.list() == []


def test_retesting_the_same_connection_invalidates_an_outstanding_preview(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    saved = client.post(DRAFTS, json=_native_draft(release_id)).json()
    url = f"{DRAFTS}/{saved['draft_id']}"
    original = client.get(f"{url}/preview").json()

    _mark_connection_ready(service, "lightrag")
    stale = client.post(
        f"{url}/finalize", json={"preview_digest": original["preview_digest"]}
    )

    assert stale.status_code == 409
    assert service.jobs.list() == []
    current = client.get(f"{url}/preview").json()
    assert current["experiment"] == original["experiment"]
    assert current["draft_digest"] == original["draft_digest"]
    assert current["preview_digest"] != original["preview_digest"]
    queued = client.post(
        f"{url}/finalize", json={"preview_digest": current["preview_digest"]}
    )
    assert queued.status_code == 200


def test_reloading_a_finalized_draft_recovers_cancelled_job_after_configuration_drift(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    assert service.formal_datasets is not None
    cases = service.formal_datasets.resolve_native_benchmark(
        release_id, seed=4
    ).case_ids
    payload = {
        **_native_draft(release_id),
        "case_ids": [cases[0]],
        "metric_overrides": {"k_values": [1, 3, 5]},
        "seed": 4,
        "repetitions": 2,
    }
    saved = client.post(DRAFTS, json=payload).json()
    draft_id = saved["draft_id"]
    url = f"{DRAFTS}/{draft_id}"
    preview = client.get(f"{url}/preview").json()
    request = {"queue": True, "preview_digest": preview["preview_digest"]}
    first = client.post(f"{url}/finalize", json=request).json()
    job_id = first["job"]["job_id"]
    cancelled = client.post(f"/api/v1/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    assert service.products is not None
    service.products.delete_connection("lightrag")
    restarted = PlatformService(service.paths, product_enabled=True)
    after = TestClient(create_app(restarted, start_supervisor=False))

    replay = after.post(f"{url}/finalize", json=request)
    recovered = after.get(f"{url}/preview")

    assert replay.status_code == recovered.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["submission"] == first["submission"]
    assert replay.json()["job"]["status"] == "cancelled"
    assert replay.json()["job"]["job_id"] == job_id
    assert after.get(DRAFTS).json() == [{**saved, "finalized": True}]
    experiment = recovered.json()["experiment"]
    assert experiment["case_ids"] == payload["case_ids"]
    assert experiment["metric_config"] == payload["metric_overrides"]
    assert experiment["seed"] == 4
    assert experiment["repetitions"] == 2
    assert recovered.json() == {
        **preview,
        "finalized": True,
        "queue_requested": True,
        "job": replay.json()["job"],
    }
    assert len(restarted.jobs.list()) == 1


@pytest.mark.parametrize("queue", [True, False])
def test_idempotency_requires_the_original_queue_choice_and_preview(
    tmp_path: Path, queue: bool
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    draft_id = client.post(DRAFTS, json=_native_draft(release_id)).json()["draft_id"]
    url = f"{DRAFTS}/{draft_id}"
    preview = client.get(f"{url}/preview").json()
    request = {"queue": queue, "preview_digest": preview["preview_digest"]}
    first = client.post(f"{url}/finalize", json=request)
    assert first.status_code == 200

    changed_queue = client.post(f"{url}/finalize", json={**request, "queue": not queue})
    changed_preview = client.post(
        f"{url}/finalize", json={**request, "preview_digest": "sha256:" + "9" * 64}
    )

    assert changed_queue.status_code == changed_preview.status_code == 409
    retry = client.post(f"{url}/finalize", json=request)
    assert retry.json() == {**first.json(), "replayed": True}
    restored = client.get(f"{url}/preview").json()
    assert restored["finalized"] is True
    assert restored["queue_requested"] is queue
    assert restored["job"] == first.json().get("job")
    assert len(service.jobs.list()) == int(queue)


def _synthetic_catalogue(
    service: PlatformService, remote_kind: LLMProviderKind
) -> tuple[LLMProviderConfig, LLMProviderConfig]:
    assert service.llm is not None
    current = service.llm.current()
    local = current.providers[0]
    remote = LLMProviderConfig(
        provider_id="test-models",
        display_name="Synthetic remote catalogue",
        kind=remote_kind,
        endpoint="https://models.example.invalid/v1",
        model="synthetic-generation",
        embedding_model="synthetic-embedding",
    )
    service.llm.save([local, remote], current.bindings, actor="tests", reason="preview")
    for provider in (local, remote):
        embedding = provider.embedding_model or "bge-m3:latest"
        service.llm.update_health(
            provider.provider_id,
            status=LLMHealthStatus.HEALTHY,
            models=[provider.model, embedding],
            chat_models=[provider.model],
            embedding_models=[embedding],
            message=None,
        )
    return local, remote


@pytest.mark.parametrize(
    ("remote_role", "kind"),
    [
        ("generation", LLMProviderKind.OPENAI_COMPATIBLE),
        ("embedding", LLMProviderKind.OPENAI_COMPATIBLE),
        ("embedding", LLMProviderKind.OLLAMA),
    ],
)
def test_server_requires_confirmation_of_the_previewed_remote_role_before_dispatch(
    tmp_path: Path, remote_role: str, kind: LLMProviderKind
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    local, remote = _synthetic_catalogue(service, kind)
    payload = _native_draft(release_id)
    saved = client.post(DRAFTS, json=payload).json()
    url = f"{DRAFTS}/{saved['draft_id']}"
    local_preview = client.get(f"{url}/preview").json()
    assert local_preview["remote_confirmation_required"] is False
    generation = remote if remote_role == "generation" else local
    embedding = remote if remote_role == "embedding" else local
    changed = client.post(
        DRAFTS,
        json={
            **payload,
            "draft_id": saved["draft_id"],
            "generation_provider_id": generation.provider_id,
            "generation_model": generation.model,
            "embedding_provider_id": embedding.provider_id,
            "embedding_model": embedding.embedding_model or "bge-m3:latest",
        },
    )
    assert changed.status_code == 200, changed.text
    preview = client.get(f"{url}/preview").json()
    assert preview["remote_confirmation_required"] is True

    stale = client.post(
        f"{url}/finalize",
        json={
            "confirm_remote": True,
            "preview_digest": local_preview["preview_digest"],
        },
    )
    request = {"preview_digest": preview["preview_digest"]}
    unconfirmed = client.post(f"{url}/finalize", json=request)
    assert stale.status_code == unconfirmed.status_code == 409
    assert "confirm" in unconfirmed.text.lower()
    assert service.jobs.list() == service.experiments.list() == []

    queued = client.post(f"{url}/finalize", json={**request, "confirm_remote": True})
    assert queued.status_code == 200
    assert queued.json()["job"]["experiment"] == preview["experiment"]
    recovered = client.post(f"{url}/finalize", json=request)
    assert recovered.json() == {**queued.json(), "replayed": True}
    assert len(service.jobs.list()) == 1


@pytest.mark.parametrize("mode", ["direct_service", "managed_worker"])
def test_remote_system_routes_require_confirmation_without_a_catalogue_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    assert service.products is not None
    original = service.products.get_connection("lightrag")
    endpoint = "https://external-system.example.invalid"
    monkeypatch.setenv("RAG_EVAL_LOGICAL_ENDPOINT_MODELS_TEST", endpoint)
    route = (
        {"service_url": endpoint}
        if mode == "direct_service"
        else {"logical_endpoint_ref": "models.test"}
    )
    service.products.save_connection(
        original.model_copy(
            update={"connection_mode": mode, "profile_version": "1.0.2", **route}
        )
    )
    _mark_connection_ready(service, "lightrag")
    saved = client.post(
        DRAFTS, json={**_native_draft(release_id), "profile_version": "1.0.2"}
    ).json()
    url = f"{DRAFTS}/{saved['draft_id']}"

    preview = client.get(f"{url}/preview").json()

    assert preview["remote_confirmation_required"] is True
    blocked = client.post(
        f"{url}/finalize", json={"preview_digest": preview["preview_digest"]}
    )
    assert blocked.status_code == 409
    assert service.jobs.list() == []


def test_draft_cannot_override_the_host_covered_by_the_server_model_route(
    tmp_path: Path,
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    response = client.post(
        DRAFTS,
        json={
            **_native_draft(release_id),
            "adapter_overrides": {
                "model": {"embedding_host": "https://other-models.example.invalid"}
            },
        },
    )

    assert response.status_code == 400
    assert "physical endpoints" in response.text
    assert client.get(DRAFTS).json() == []
    assert service.jobs.list() == []


@pytest.mark.parametrize("changed_route", [False, True])
def test_interrupted_submission_recovers_only_the_original_approved_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_route: bool
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    saved = client.post(DRAFTS, json=_native_draft(release_id)).json()
    url = f"{DRAFTS}/{saved['draft_id']}"
    preview = client.get(f"{url}/preview").json()
    request = {"queue": True, "preview_digest": preview["preview_digest"]}
    replace = os.replace

    def fail_job_write(source, target):
        if Path(target).parent == service.paths.jobs:
            raise OSError("simulated unavailable job store")
        replace(source, target)

    with monkeypatch.context() as failure:
        failure.setattr(os, "replace", fail_job_write)
        interrupted = client.post(f"{url}/finalize", json=request)

    assert interrupted.status_code == 503
    assert service.jobs.list() == []
    restarted = PlatformService(service.paths)
    restarted.formal_datasets = service.formal_datasets
    if changed_route:
        _mark_connection_ready(restarted, "lightrag")
    after = TestClient(create_app(restarted, start_supervisor=False))
    assert after.get(f"{url}/preview").json() == {
        **preview,
        "finalized": True,
        "queue_requested": True,
        "job": None,
    }
    retry = after.post(f"{url}/finalize", json=request)
    if changed_route:
        assert retry.status_code == 409
        assert restarted.jobs.list() == []
    else:
        assert retry.status_code == 200
        assert retry.json()["replayed"] is False
        assert retry.json()["job"]["experiment"] == preview["experiment"]
        assert len(restarted.jobs.list()) == 1


@pytest.mark.parametrize("resource", ["draft", "connection"])
def test_other_api_cannot_replace_inputs_between_preview_validation_and_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    other_client = TestClient(
        create_app(PlatformService(service.paths), start_supervisor=False)
    )
    payload = _native_draft(release_id)
    saved = client.post(DRAFTS, json=payload).json()
    url = f"{DRAFTS}/{saved['draft_id']}"
    preview = client.get(f"{url}/preview").json()
    assert service.products is not None
    connection = service.products.get_connection("lightrag")
    started = Event()
    replace = os.replace

    def change_inputs():
        started.set()
        if resource == "connection":
            return other_client.post(
                "/api/v1/product/systems",
                json={
                    "connection": {
                        **connection.model_dump(mode="json"),
                        "request_timeout_seconds": 472,
                    },
                    "expected_updated_at": connection.updated_at.isoformat(),
                },
            )
        return other_client.post(
            DRAFTS, json={**payload, "draft_id": saved["draft_id"], "repetitions": 2}
        )

    attempts = []
    with ThreadPoolExecutor(max_workers=1) as writers:

        def save_during_publication(source, target):
            if Path(target).parent == service.paths.evaluation_submissions:
                attempts.append(writers.submit(change_inputs))
                assert started.wait(10)
                wait(attempts, timeout=0.5)
            replace(source, target)

        monkeypatch.setattr(os, "replace", save_during_publication)
        result = client.post(
            f"{url}/finalize", json={"preview_digest": preview["preview_digest"]}
        )

    assert result.status_code == 200
    assert len(attempts) == 1
    conflict = attempts[0].result()
    if resource == "connection":
        assert conflict.status_code == 409, conflict.text
        assert result.json()["job"]["job_id"] in conflict.text
    else:
        assert conflict.status_code == 400
        assert "already finalized" in conflict.text
    assert service.products.get_connection("lightrag") == connection
    assert client.get(DRAFTS).json() == [{**saved, "finalized": True}]
    assert result.json()["job"]["experiment"] == preview["experiment"]


def test_replay_rejects_a_job_with_a_different_frozen_plan(tmp_path: Path) -> None:
    service, client, release_id = _native_product_service(tmp_path)
    saved = client.post(DRAFTS, json=_native_draft(release_id)).json()
    url = f"{DRAFTS}/{saved['draft_id']}"
    preview = client.get(f"{url}/preview").json()
    request = {"preview_digest": preview["preview_digest"]}
    queued = client.post(f"{url}/finalize", json=request).json()["job"]
    path = service.paths.jobs / f"{queued['job_id']}.json"
    mismatched = {**queued, "resolved_plan_digest": "sha256:" + "2" * 64}
    path.write_text(json.dumps(mismatched), encoding="utf-8")

    retry = client.post(f"{url}/finalize", json=request)

    assert retry.status_code == 409
    assert client.get(f"{url}/preview").status_code == 400
    assert json.loads(path.read_text(encoding="utf-8")) == mismatched
    assert len(service.jobs.list()) == 1
