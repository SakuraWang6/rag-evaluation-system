"""Check configured authoring transports with a loopback-only HTTP origin."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

from tests.rag_eval_platform.test_configuration_and_submission_safety import (
    RecordingSecrets,
)
from tests.rag_eval_platform.test_publication_recovery import _start

REMOTE = {"provider": "remote", "remote_consent": True}
KEY = "synthetic-authoring-token"


class Origin:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None, dict]] = []
        self.status = 200
        self.responses: list[dict] = []
        self.url = ""
        self.handling = Event()
        self.resume = Event()
        self.resume.set()


@pytest.fixture
def upstream():
    origin = Origin()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            origin.requests.append((self.path, self.headers.get("Authorization"), {}))
            self.reply(200, {"data": [{"id": "author"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            origin.requests.append((self.path, self.headers.get("Authorization"), body))
            origin.handling.set()
            if not origin.resume.wait(10):
                self.reply(504, {})
                return
            if origin.status != 200:
                self.reply(origin.status, {"error": KEY})
                return
            result = origin.responses.pop(0) if origin.responses else {}
            self.reply(200, result)

        def reply(self, status, data):
            response = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            try:
                self.wfile.write(response)
            except BrokenPipeError:
                pass  # A timed-out client has already gone away.

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield origin
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _compatible(home: Path, upstream: Origin, path="/v1"):
    platform, client, dataset_id, target = _start(home)
    secrets = RecordingSecrets()
    platform.secrets = secrets
    platform.authoring.workflow.secret_store = secrets
    url = "/api/v1/product/llm/config"
    current = client.get(url).json()
    bindings = [
        {
            **item,
            "provider_id": "upstream",
            "model": "author",
            "enabled": item["stage"] != "runtime_embedding",
        }
        for item in current["bindings"]
    ]
    saved = client.put(
        url,
        json={
            "base_revision_id": current["revision_id"],
            "providers": [
                {
                    "provider_id": "upstream",
                    "display_name": "Test",
                    "kind": "openai_compatible",
                    "endpoint": upstream.url + path,
                    "model": "author",
                    "embedding_model": None,
                    "enabled": True,
                }
            ],
            "secrets": {"upstream": KEY},
            "bindings": bindings,
        },
    )
    assert saved.status_code == 200, saved.text
    assert KEY not in saved.text
    return client, f"/api/v1/authoring/datasets/{dataset_id}", target, secrets


def _chat(message: dict) -> dict:
    return {
        "choices": [
            {"message": {"content": json.dumps(message)}, "finish_reason": "stop"}
        ]
    }


def _question(target):
    return {
        "question": "表格给出的延迟是多少？",
        "source_object_ids": target.primary_object_ids,
    }


@pytest.mark.parametrize(
    "path", ["/v1", "/v1/models", "/v1/chat/completions", "/v1/completions/"]
)
def test_remote_generation_and_health_use_the_same_bound_origin(
    tmp_path, upstream, path
):
    client, root, target, _ = _compatible(tmp_path, upstream, path)
    health = client.post("/api/v1/product/llm/providers/upstream/health")
    assert health.status_code == 200 and health.json()["health_status"] == "healthy", (
        health.text
    )
    upstream.responses.append(_chat(_question(target)))
    generated = client.post(
        f"{root}/candidates/generate", json={**REMOTE, "target_id": target.target_id}
    )
    assert [(path, auth) for path, auth, _ in upstream.requests] == [
        ("/v1/models", f"Bearer {KEY}"),
        ("/v1/chat/completions", f"Bearer {KEY}"),
    ]
    payload = upstream.requests[1][2]
    assert payload["model"] == "author" and payload["stream"] is False
    assert payload["response_format"] == {"type": "json_object"}
    assert target.primary_object_ids[0] in payload["messages"][-1]["content"]
    assert generated.status_code == 201, generated.text
    assert generated.json()["question"] == _question(target)["question"]
    assert generated.json()["provider_metadata"]["provider"] == "upstream"
    assert generated.json()["generation_method"] == "remote"
    assert KEY not in generated.text


@pytest.mark.parametrize(
    "action", ["generate", "generate-proposal", "resolve/generate"]
)
def test_remote_auth_failure_is_explicit_without_rule_fallback(
    tmp_path, upstream, action
):
    client, root, target, _ = _compatible(tmp_path, upstream)
    candidates = f"{root}/candidates"
    if action == "resolve/generate":
        saved = client.post(
            candidates,
            json={"target_id": target.target_id, "question": "表中延迟是多少？"},
        )
        assert saved.status_code == 201, saved.text
        url = f"{candidates}/{saved.json()['candidate_id']}/{action}"
        request = {**REMOTE, "expected_candidate_version": 1}
    else:
        url = f"{candidates}/{action}"
        request = {**REMOTE, "target_id": target.target_id}
    before = client.get(candidates).json()
    upstream.status = 401
    failed = client.post(url, json=request)
    assert failed.status_code == 502, failed.text
    assert "provider_authentication" in failed.json()["detail"] and "401" in failed.text
    assert KEY not in failed.text
    assert len(upstream.requests) == 1
    assert client.get(candidates).json() == before


def _answer(target):
    return {
        "answer_kind": "text",
        "canonical_answer": "42 ms",
        "evidence": [{"source_object_id": target.primary_object_ids[0]}],
    }


def test_outdated_candidate_is_rejected_before_model_io(tmp_path, upstream):
    client, root, target, _ = _compatible(tmp_path, upstream)
    saved = client.post(
        f"{root}/candidates",
        json={"target_id": target.target_id, "question": "表中延迟是多少？"},
    )
    url = f"{root}/candidates/{saved.json()['candidate_id']}"
    resolved = client.post(
        f"{url}/resolve",
        json={"resolution": _answer(target), "expected_candidate_version": 1},
    )
    assert resolved.status_code == 200, resolved.text
    upstream.responses.append(_chat(_answer(target)))
    conflict = client.post(
        f"{url}/resolve/generate", json={**REMOTE, "expected_candidate_version": 1}
    )
    assert conflict.status_code == 409, conflict.text
    assert upstream.requests == []
    assert client.get(url).json() == resolved.json()


def test_provider_reply_cannot_overwrite_a_newer_resolution(tmp_path, upstream):
    client, root, target, _ = _compatible(tmp_path, upstream)
    created = client.post(
        f"{root}/candidates",
        json={"target_id": target.target_id, "question": "表中延迟是多少？"},
    )
    url = f"{root}/candidates/{created.json()['candidate_id']}"
    upstream.responses.append(_chat(_answer(target)))
    upstream.resume.clear()
    with ThreadPoolExecutor() as pool:
        generation = pool.submit(
            client.post,
            f"{url}/resolve/generate",
            json={**REMOTE, "expected_candidate_version": 1},
        )
        try:
            assert upstream.handling.wait(5)
            saved = client.post(
                f"{url}/resolve",
                json={"resolution": _answer(target), "expected_candidate_version": 1},
            )
            assert saved.status_code == 200, saved.text
        finally:
            upstream.resume.set()
        assert generation.result(timeout=5).status_code == 409
    assert client.get(url).json() == saved.json()


def test_missing_key_cannot_switch_the_request_to_an_environment_gateway(
    tmp_path, upstream, monkeypatch
):
    client, root, target, secrets = _compatible(tmp_path, upstream)
    monkeypatch.setenv(
        "RAG_EVAL_AUTHORING_REMOTE_URL", upstream.url + "/private-proposal"
    )
    monkeypatch.setenv("RAG_EVAL_AUTHORING_REMOTE_MODEL", "unexpected")
    secrets.values.clear()
    upstream.responses.append(_question(target))
    failed = client.post(
        f"{root}/candidates/generate", json={**REMOTE, "target_id": target.target_id}
    )
    assert upstream.requests == []
    assert failed.status_code == 502 and "provider_configuration" in failed.text, (
        failed.text
    )
    assert client.get(f"{root}/candidates").json() == []


def test_dedicated_gateway_is_not_advertised_as_chat_and_requires_consent(
    tmp_path, upstream, monkeypatch
):
    endpoint = upstream.url + "/custom"
    monkeypatch.setenv("RAG_EVAL_AUTHORING_REMOTE_URL", endpoint)
    monkeypatch.setenv("RAG_EVAL_AUTHORING_REMOTE_MODEL", "dedicated")
    monkeypatch.setenv("RAG_EVAL_AUTHORING_REMOTE_AUTH", "Custom " + KEY)
    _, client, dataset_id, target = _start(tmp_path)
    current = client.get("/api/v1/product/llm/config").json()
    assert all(provider["endpoint"] != endpoint for provider in current["providers"])
    url = f"/api/v1/authoring/datasets/{dataset_id}/candidates/generate"
    for unconfirmed in (False, "yes", "true", 1):
        rejected = client.post(
            url,
            json={
                **REMOTE,
                "remote_consent": unconfirmed,
                "target_id": target.target_id,
            },
        )
        assert rejected.status_code in {400, 422}, rejected.text
    assert not upstream.requests
    upstream.responses.append(_question(target))
    success = client.post(url, json={**REMOTE, "target_id": target.target_id})
    assert success.status_code == 201, success.text
    [(path, auth, body)] = upstream.requests
    assert (path, auth) == ("/custom", "Custom " + KEY)
    assert body["task"] == "question_generation" and body["source"]
    assert body["model"] == "dedicated" and "messages" not in body
    assert success.json()["provider_metadata"]["provider"] == "remote-configured"
    assert KEY not in success.text


def test_local_unavailability_records_rule_source_and_original_http_failure(
    tmp_path, upstream, monkeypatch
):
    monkeypatch.setenv("RAG_EVAL_AUTHORING_OLLAMA_URL", upstream.url)
    _, client, dataset_id, target = _start(tmp_path)
    upstream.status = 503
    response = client.post(
        f"/api/v1/authoring/datasets/{dataset_id}/candidates/generate-proposal",
        json={"provider": "ollama", "target_id": target.target_id},
    )
    assert response.status_code == 201, response.text
    assert [request[0] for request in upstream.requests] == ["/api/generate"] * 2
    candidate = response.json()
    assert (
        candidate["generation_method"]
        == candidate["answer_evidence"]["resolution_method"]
        == "rule"
    )
    for item in (candidate, candidate["answer_evidence"]):
        metadata = item["provider_metadata"]
        assert metadata["provider"] == "canonical-rule-fallback"
        assert metadata["reason"] == "local_model_unavailable"
        assert metadata["failure_code"] == "provider_http_error"
        assert metadata["http_status"] == 503
    assert KEY not in response.text


def test_remote_discovery_honors_the_requested_timeout(tmp_path, upstream):
    client, root, _, _ = _compatible(tmp_path, upstream)
    upstream.responses.append(_chat({"targets": []}))
    upstream.resume.clear()
    with ThreadPoolExecutor() as pool:
        result = pool.submit(
            client.post,
            f"{root}/targets/discover",
            json={**REMOTE, "timeout_seconds": 0.3},
        )
        try:
            assert upstream.handling.wait(5)
            response = result.result(timeout=3)
        finally:
            upstream.resume.set()
    assert response.status_code == 504 and "provider_timeout" in response.text


def test_question_reply_cannot_create_a_candidate_after_archive(tmp_path, upstream):
    client, root, target, _ = _compatible(tmp_path, upstream)
    upstream.responses.append(_chat(_question(target)))
    upstream.resume.clear()
    url = f"{root}/candidates"
    before = client.get(url)
    assert before.status_code == 200
    with ThreadPoolExecutor() as pool:
        generation = pool.submit(
            client.post, f"{url}/generate", json={**REMOTE, "target_id": target.target_id}
        )
        try:
            assert upstream.handling.wait(5)
            archive = client.post(f"{root}/archive")
            assert archive.status_code == 200, archive.text
        finally:
            upstream.resume.set()
        reply = generation.result(timeout=5)
    assert reply.status_code in {400, 409} and "editable" in reply.text
    assert client.get(url).json() == before.json()
    assert client.get(root).json()["state"] == "archived"
