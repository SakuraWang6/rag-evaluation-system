"""Check configured authoring transports with a loopback-only HTTP origin."""

from __future__ import annotations

import io
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

from rag_eval.authoring.quality import REQUIRED_QUALITY_DIMENSIONS
from tests.rag_eval_platform.test_authoring import verified_quality_decision
from tests.rag_eval_platform.test_configuration_and_submission_safety import (
    RecordingSecrets,
)
from tests.rag_eval_platform.test_publication_recovery import _confirmed, _open, _start

REMOTE = {"provider": "remote", "remote_consent": True}
KEY = "synthetic-authoring-token"


class Origin:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None, dict]] = []
        self.status = 200
        self.responses: list[dict] = []
        self.answer_quality = False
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
            if origin.answer_quality:
                self.reply(200, _quality_response(_quality_source(body)))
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
            json={"editor": "writer", "target_id": target.target_id, "question": "表中延迟是多少？"},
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
        json={"editor": "writer", "target_id": target.target_id, "question": "表中延迟是多少？"},
    )
    url = f"{root}/candidates/{saved.json()['candidate_id']}"
    resolved = client.post(
        f"{url}/resolve",
        json={"editor": "writer", "resolution": _answer(target), "expected_candidate_version": 1},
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
        json={"editor": "writer", "target_id": target.target_id, "question": "表中延迟是多少？"},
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
                json={"editor": "writer", "resolution": _answer(target), "expected_candidate_version": 1},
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
            client.post,
            f"{url}/generate",
            json={**REMOTE, "target_id": target.target_id},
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


def _resolved(client, root, target, question, answer="42 ms"):
    created = client.post(
        f"{root}/candidates", json={"editor": "writer", "target_id": target.target_id, "question": question}
    )
    url = f"{root}/candidates/{created.json()['candidate_id']}"
    response = client.post(
        f"{url}/resolve",
        json={
            "editor": "writer",
            "resolution": {**_answer(target), "canonical_answer": answer},
            "expected_candidate_version": 1,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "review_required", response.text
    return response.json()


def _quality_source(request):
    content = request["messages"][-1]["content"]
    return json.loads(content.split("\n\nSOURCE JSON:\n")[1])[0]


def _quality_response(source):
    finding = {
        "judgment": "PASS",
        "reason": "Synthetic review",
        "confidence": "MEDIUM",
        "needs_human_review": True,
    }
    return _chat(
        {
            "overall_reason": "Synthetic proposal for human review",
            "gold_completeness": "HUMAN_REVIEW_REQUIRED",
            "findings": {
                dimension.value: finding for dimension in REQUIRED_QUALITY_DIMENSIONS
            },
            "alternative_screenings": {
                row["alternative_id"]: {**finding, "judgment": "UNCERTAIN"}
                for row in source["alternative_candidates"]
            },
        }
    )


@pytest.mark.parametrize("changed", [None, "subject", "peer"])
def test_quality_result_requires_the_same_subject_and_peer_revisions(
    tmp_path, upstream, changed
):
    client, root, target, _ = _compatible(tmp_path, upstream)
    subject = _resolved(client, root, target, "延迟指标对应的数值是多少？")
    peer = _resolved(client, root, target, "表中标明的延迟为多少毫秒？")
    assessments_url = f"{root}/candidates/{subject['candidate_id']}/quality-assessments"
    before = client.get(assessments_url).json()
    upstream.resume.clear()
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(
            client.post,
            f"{root}/quality-jobs",
            json={**REMOTE, "candidate_ids": [subject["candidate_id"]]},
        )
        try:
            assert upstream.handling.wait(5), pending.result(timeout=2).text
            source = _quality_source(upstream.requests[-1][2])
            assert [row["candidate_id"] for row in source["duplicate_candidates"]] == [
                peer["candidate_id"]
            ]
            upstream.responses.append(_quality_response(source))
            if changed:
                edited = subject if changed == "subject" else peer
                update = client.post(
                    f"{root}/candidates/{edited['candidate_id']}/resolve",
                    json={
                        "editor": "writer",
                        "resolution": _answer(target),
                        "expected_candidate_version": edited["version"],
                    },
                )
                assert update.status_code == 200, update.text
                assert update.json()["version"] > edited["version"]
        finally:
            upstream.resume.set()
        assert pending.result(timeout=5).status_code == 202
    job = client.get(f"{root}/quality-jobs").json()[0]
    after = client.get(assessments_url).json()
    assert len(upstream.requests) == 1
    if changed:
        assert job["state"] == "failed", job
        assert job["items"][0]["error_code"] == "quality_inputs_changed"
        assert not job["items"][0]["assessment_id"]
        assert not any(row["audit_method"] == "LLM_ASSISTED_SEMANTIC" for row in after)
    else:
        assert job["state"] == "completed", job
        assert len(after) == len(before) + 1
        assert job["items"][0]["assessment_id"] in {
            row["assessment_id"] for row in after
        }


def test_quality_batch_reads_gold_and_targets_once_for_the_cohort(
    tmp_path, upstream, monkeypatch
):
    client, root, target, _ = _compatible(tmp_path, upstream)
    rows = [
        _resolved(client, root, target, question)
        for question in (
            "延迟指标对应的数值是多少？",
            "表中标明的延迟为多少毫秒？",
            "能在表中查到怎样的响应时长？",
        )
    ]
    ids = [row["candidate_id"] for row in rows]
    upstream.answer_quality = True
    reads = Counter()
    io_open = io.open

    def counted(file, mode="r", *args, **kwargs):
        if "r" in mode and isinstance(file, (str, Path)):
            path = Path(file)
            if "gold" in path.parts or path.name == "targets.json":
                reads[path] += 1
        return io_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as observation:
        observation.setattr(io, "open", counted)
        response = client.post(
            f"{root}/quality-jobs", json={**REMOTE, "candidate_ids": ids}
        )
    assert response.status_code == 202, response.text
    job = client.get(f"{root}/quality-jobs").json()[0]
    assert job["state"] == "completed", job
    sources = [_quality_source(body) for _, _, body in upstream.requests]
    assert [row["current_candidate"]["candidate_id"] for row in sources] == ids
    for subject, source in zip(ids, sources, strict=True):
        peers = source["duplicate_candidates"]
        assert [p["candidate_id"] for p in peers] == sorted(set(ids) - {subject})
        assert all(p["expected_answer"]["canonical"] == "42 ms" for p in peers)
        assert all(
            p["required_evidence_capability"] == target.capability for p in peers
        )
    assert sum(n for path, n in reads.items() if path.name == "targets.json") == 1
    assert len([path for path in reads if "gold" in path.parts]) >= len(rows)
    assert max(reads.values()) == 1


def test_quality_job_excludes_candidates_of_superseded_targets(tmp_path, upstream):
    client, root, table, _ = _compatible(tmp_path, upstream)
    targets = client.get(f"{root}/targets?generation_eligible=true").json()
    row = next(
        item for item in targets if item["capability"] == "single_document_retrieval"
    )
    prose = type(table).model_validate(
        {key: row[key] for key in type(table).model_fields}
    )
    old = _resolved(client, root, table, "延迟指标对应的数值是多少？")
    active = _resolved(
        client, root, prose, "概述中关于受控延迟的原句是什么？", "受控延迟为 42 ms。"
    )
    revision = client.post(
        f"{root}/targets/{table.target_id}/revisions",
        json={"reviewer": "editor", "reason": "correct the target scope"},
    )
    assert revision.status_code == 201, revision.text
    upstream.answer_quality = True
    response = client.post(
        f"{root}/quality-jobs",
        json={**REMOTE, "candidate_ids": [old["candidate_id"], active["candidate_id"]]},
    )
    assert response.status_code == 202, response.text
    sources = [_quality_source(body) for _, _, body in upstream.requests]
    assert [row["current_candidate"]["candidate_id"] for row in sources] == [
        active["candidate_id"]
    ]
    assert sources[0]["duplicate_candidates"] == []
    job = client.get(f"{root}/quality-jobs").json()[0]
    assert job["state"] == "partial"
    assert job["items"][0]["error_code"] == "target_not_generation_eligible"
    assert job["items"][1]["state"] == "succeeded"


def test_terminal_quality_receipts_load_once_and_mark_only_the_edited_item_stale(
    tmp_path, upstream, monkeypatch
):
    client, root, target, _ = _compatible(tmp_path, upstream)
    rows = [
        _resolved(client, root, target, question)
        for question in ("表中延迟是多少毫秒？", "延迟指标对应的数值是多少？", "响应时长是多少？")
    ]
    upstream.answer_quality = True
    response = client.post(
        f"{root}/quality-jobs",
        json={**REMOTE, "candidate_ids": [row["candidate_id"] for row in rows]},
    )
    assert response.status_code == 202, response.text
    job = client.get(f"{root}/quality-jobs").json()[0]
    assert job["state"] == "completed", job
    subject = rows[1]
    edit = client.post(
        f"{root}/candidates/{subject['candidate_id']}/review",
        json={
            "expected_candidate_version": subject["version"],
            "decision": "edit",
            "reviewer": "editor",
            "edited_question": "延迟指标值在表格中是多少？",
        },
    )
    assert edit.status_code == 200, edit.text

    reads = Counter()
    io_open = io.open

    def counted(file, mode="r", *args, **kwargs):
        if "r" in mode and isinstance(file, Path) and file.suffix == ".json":
            reads[file] += 1
        return io_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as probe:
        probe.setattr(io, "open", counted)
        results = client.get(f"{root}/quality-jobs/{job['job_id']}/assessments")
    assert results.status_code == 200, results.text
    assert [item["assessment_id"] for item in results.json()] == [
        item["assessment_id"] for item in job["items"]
    ]
    assert {item["candidate_id"]: item["stale"] for item in results.json()} == {
        row["candidate_id"]: row == subject for row in rows
    }
    assessments = {path.stem for path in reads if path.parent.name == "quality-assessments"}
    assert assessments == {item["assessment_id"] for item in job["items"]}
    shared = [
        count for path, count in reads.items()
        if path.name == "targets.json" or "gold" in path.parts or path.stem in assessments
    ]
    assert max(shared) == 1


def test_regenerating_changed_gold_binds_the_actual_proposal_origin(
    tmp_path: Path, upstream: Origin
) -> None:
    client, root, target, _ = _compatible(tmp_path, upstream)
    dataset_id = root.rsplit("/", 1)[1]
    initial = _resolved(client, root, target, "表中延迟是多少毫秒？")
    candidate = initial["candidate_id"]
    path = f"{root}/candidates/{candidate}"
    answer = {**_answer(target), "accepted_values": ["42 milliseconds"]}
    upstream.responses.append(_chat(answer))
    generated = client.post(
        f"{path}/resolve/generate",
        json={**REMOTE, "expected_candidate_version": initial["version"]},
    )
    assert generated.status_code == 200, generated.text
    # Resubmitting the unchanged proposal manually cannot erase the model origin.
    same = client.post(
        f"{path}/resolve",
        json={
            "editor": "another",
            "resolution": answer,
            "expected_candidate_version": generated.json()["version"],
        },
    )
    assert same.status_code == 200, same.text
    assert same.json()["answer_evidence"] == generated.json()["answer_evidence"]
    platform, after = _open(tmp_path)
    authoring = platform.authoring
    decision = verified_quality_decision(authoring, authoring.get(dataset_id), candidate)
    approved = after.post(
        f"{path}/review",
        json={
            "decision": "accept",
            "reviewer": "curator",
            "quality_decision": decision.model_dump(mode="json"),
            "expected_candidate_version": same.json()["version"],
        },
    )
    assert approved.status_code == 200, approved.text
    url, request = _confirmed(after, dataset_id)
    published = after.post(url, json=request)
    assert published.status_code == 201, published.text
    release = platform.formal_datasets.releases.get(published.json()["release_id"])
    assert release.gold[0].origin_kind == "semi-synthetic"
    history = authoring.workflow.ledger.gold_history(dataset_id, release.gold[0].gold_id)
    assert history[0].origin.kind == "human"
    assert history[-1].actor == "generator:remote"
    assert history[-1].origin.generator_identity == "upstream"
    metadata = generated.json()["answer_evidence"]["provider_metadata"]
    assert history[-1].origin.configuration_digest == metadata["configuration_digest"]
    assert release.gold[0].origin_configuration_digest == metadata["configuration_digest"]
    assert KEY not in generated.text and upstream.url not in generated.text


def test_superseded_target_invalidates_the_same_single_and_batch_receipt(tmp_path, upstream):
    client, root, target, _ = _compatible(tmp_path, upstream)
    candidate = _resolved(client, root, target, "延迟指标对应的数值是多少？")
    candidate_id = candidate["candidate_id"]
    upstream.answer_quality = True
    created = client.post(
        f"{root}/quality-jobs", json={**REMOTE, "candidate_ids": [candidate_id]}
    )
    assert created.status_code == 202, created.text
    job = client.get(f"{root}/quality-jobs").json()[0]
    assert job["state"] == "completed", job
    batch = f"{root}/quality-jobs/{job['job_id']}/assessments"
    single = f"{root}/candidates/{candidate_id}/quality-assessments"
    (receipt,) = client.get(batch).json()
    assert receipt["stale"] is False
    assert receipt in client.get(single).json()

    revision = client.post(
        f"{root}/targets/{target.target_id}/revisions",
        json={"reviewer": "editor", "reason": "correct the target scope"},
    )
    assert revision.status_code == 201, revision.text
    stale = {**receipt, "stale": True}
    assert client.get(batch).json() == [stale]
    assert stale in client.get(single).json()
