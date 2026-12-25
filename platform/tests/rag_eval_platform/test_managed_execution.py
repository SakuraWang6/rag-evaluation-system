"""Private handoff tests at the Python boundary with a real isolated Worker."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Lock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.datasets.curation import curation_store
from rag_eval.managed.admission import resolve
from rag_eval.managed.coordination import Execution
from rag_eval.worker.client import WorkerClient, WorkerRemoteError
from tests.rag_eval_platform.managed_fixture import fixture
from tests.rag_eval_platform.test_suites import _import, _paper, _request

SECRET = "test-standalone-engine-" * 2


def _reply():
    return httpx.Response(
        200,
        json={
            "lease_until": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            "attempt_id": str(uuid4()),
            "permitted": True,
        },
    )


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _headers(purpose, body=b"", *, job=None, plan=None, epoch=0, expires=60):
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    claims = {
        "iss": "control-plane",
        "aud": "engine",
        "purpose": purpose,
        "job_id": job,
        "plan_digest": plan or digest,
        "lease_epoch": epoch,
        "body_digest": digest,
        "exp": int(time.time()) + expires,
    }
    encoded = _encode(json.dumps(claims).encode())
    signature = _encode(hmac.digest(SECRET.encode(), encoded, "sha256"))
    return {"Authorization": f"Bearer {encoded.decode()}.{signature.decode()}"}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    platform = Path(__file__).parents[2]
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(map(str, [platform, platform / "src"]))
    )
    service = fixture(tmp_path)
    monkeypatch.setattr(
        service.supervisor, "start", lambda: pytest.fail("second dispatcher")
    )
    app = create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=SECRET
    )
    with TestClient(app) as client:
        yield service, client


class Job:
    def __init__(self, service, client, name="one", **policy):
        job = uuid4()
        self.run_id = job.hex
        self.path = f"/internal/v1/executions/{job}"
        self.client = client
        meta = resolve(service, name).metadata()
        self.payload = {
            "expected": meta,
            "plan_digest": meta["plan_digest"],
            "plan_ref": meta["plan_ref"],
            "experiment_id": name,
            "grant_id": str(uuid4()),
            "registration_id": str(uuid4()),
            "execution_policy": {
                "concurrency": 1,
                "formal_latency": meta["formal_latency"],
                "warmup_queries": meta["warmup_queries"],
                "index_snapshot": {
                    "group_id": str(uuid4()),
                    "experiment_ids": [name],
                    "source_job_id": str(job),
                },
                **policy,
            },
            "recovery": [],
        }
        self.identity = {"job": str(job), "plan": meta["plan_digest"]}

    def dispatch(self, epoch=1, **overrides):
        body = json.dumps(dict(self.payload, lease_epoch=epoch, **overrides)).encode()
        return self.client.put(
            self.path,
            content=body,
            headers=_headers("dispatch", body, epoch=epoch, **self.identity),
        )

    def stop(self, action="cancel"):
        body = json.dumps({action: True}).encode()
        return self.client.post(
            self.path + "/stop",
            content=body,
            headers=_headers("stop", body, epoch=1, **self.identity),
        )

    def publication(self):
        return self.client.get(
            self.path + "/publication-receipt",
            headers=_headers("publication-receipt", epoch=1, **self.identity),
        )


def test_suite_resolution_is_pinned_scoped_and_metadata_only(engine):
    service, client = engine
    store = curation_store(service)
    private = "Sealed synthetic material on sediment depth."
    imported = _import(store, _paper("private-id", private), split="test")
    (suite,) = store.freeze(_request(imported, "papers"))
    route = "/internal/v1/suites/resolve"
    reference = {
        "suite_key": suite.suite_key,
        "revision": suite.revision,
        "manifest_digest": suite.manifest_digest,
    }
    body = json.dumps(reference).encode()
    assert client.post(route, content=body).status_code == 401
    for headers in (
        _headers("resolve", body),
        _headers("resolve-suite", body, job=str(uuid4()), epoch=1),
        _headers("resolve-suite", body + b" "),
    ):
        assert client.post(route, content=body, headers=headers).status_code == 403

    def lookup(**changes):
        payload = json.dumps({**reference, **changes}).encode()
        return client.post(
            route, content=payload, headers=_headers("resolve-suite", payload)
        )

    assert lookup(revision=True).status_code == 422
    assert lookup(manifest_digest="0" * 64).status_code == 409
    response = lookup()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert (
        lookup(manifest_digest="sha256:" + suite.manifest_digest).json()
        == response.json()
    )
    assert private not in response.text and "private-id" not in response.text
    member = suite.members[0]
    assert response.json() == {
        **reference,
        "domain": suite.domain,
        "source_dataset": "qasper",
        "synthetic_source": True,
        "split": "sealed_test",
        "pool_key": suite.pool_key,
        "policy_digest": suite.policy_digest,
        "members": [
            {
                "family_key": member.family_key,
                "grouping_digest": member.grouping_digest,
                "release_id": member.release_id,
                "release_digest": member.release_digest,
                "source_digest": member.source_digest,
                "mapping_digest": member.mapping_digest,
            }
        ],
    }
    assert not service.run_records.list() and not service.jobs.list()


def test_only_internal_authenticated_metadata_before_grant(engine, monkeypatch):
    service, client = engine
    route = "/internal/v1/plans/resolve"
    body = b'{"experiment_id":"one"}'
    health = client.get("/internal/v1/health")
    assert health.json() == {"status": "ready"}
    assert health.headers["cache-control"] == "no-store"
    assert client.get("/api/v1/jobs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    assert client.post(route, content=body).status_code == 401
    for headers, code in [
        (_headers("resolve", body, expires=-1), 401),
        (_headers("status", body), 403),
        (_headers("resolve", b"other"), 403),
    ]:
        assert client.post(route, headers=headers, content=body).status_code == code
    monkeypatch.setattr(
        service.formal_datasets,
        "resolve_native_benchmark",
        lambda *_a, **_k: pytest.fail(),
    )
    response = client.post(route, headers=_headers("resolve", body), content=body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["case_ids"]
    assert not service.run_records.list() and not service.jobs.list()
    drift = Job(*engine, name="scale", concurrency=2)
    assert drift.dispatch().status_code == 409
    assert not service.run_records.list()


@pytest.mark.parametrize(("reply", "expected"), [(403, 403), (409, 409), (None, 503)])
def test_live_admission_required_before_creating_run(
    engine, monkeypatch, reply, expected
):
    service, _ = engine
    job = Job(*engine)
    calls = []

    def respond(_transport, request):
        calls.append(request.url.path)
        assert request.method == "POST"
        assert json.loads(request.content) == {
            "run_id": job.run_id,
            "lease_epoch": 1,
            "registration_id": job.payload["registration_id"],
            "grant_id": job.payload["grant_id"],
        }
        encoded, signature = (
            request.headers["authorization"].removeprefix("Bearer ").split(".")
        )
        assert (
            _encode(hmac.digest(SECRET.encode(), encoded.encode(), "sha256"))
            == signature.encode()
        )
        claims = json.loads(base64.urlsafe_b64decode(encoded + "==="))
        assert claims["purpose"] == "admit"
        assert claims["job_id"] == job.identity["job"]
        assert claims["plan_digest"] == job.identity["plan"]
        assert claims["lease_epoch"] == 1
        if reply is None:
            raise httpx.ReadTimeout("unavailable")
        return httpx.Response(reply, json={"detail": "private reason"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    response = job.dispatch()
    assert response.status_code == expected
    assert "private reason" not in response.text
    assert calls == [f"/internal/v1/jobs/{job.identity['job']}/admit"]
    assert not service.run_records.list()
    assert not (service.paths.home / "managed" / job.run_id / "dispatch.json").exists()


@pytest.mark.parametrize(
    ("action", "terminal"), [("cancel", "cancelled"), ("terminate", "failed")]
)
def test_parallel_accept_and_terminal_control(engine, monkeypatch, action, terminal):
    service, _ = engine
    requested = Event()
    calls = []

    def denied(_self, purpose, **body):
        calls.append((purpose, body))
        if purpose == "admit":
            return httpx.Response(200, json={})
        requested.set()
        raise httpx.ReadError("lease unavailable")

    monkeypatch.setattr(Execution, "call", denied)
    job = Job(*engine)
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: job.dispatch(), range(6)))
    assert {item.status_code for item in responses} == {202}
    assert {item.json()["run_id"] for item in responses} == {job.run_id}
    assert len(service.run_records.list()) == 1
    assert requested.wait(5)
    assert calls == [
        ("admit", {key: job.payload[key] for key in ("registration_id", "grant_id")}),
        ("heartbeat", {"phase": "PREPARING"}),
    ]
    assert not (service.paths.runs / job.run_id / "source").exists()
    assert job.dispatch(2, grant_id=str(uuid4())).status_code == 409
    assert job.publication().status_code == 409
    assert job.stop(action).status_code == 204
    assert job.stop(action).status_code == 204
    assert service.run_records.get(job.run_id).state == terminal
    assert job.dispatch(2).status_code == 409


def test_bounded_batches_and_read_only_publication_verification(engine, monkeypatch):
    service, _ = engine
    job = Job(*engine, name="A", concurrency=2)
    done = Event()
    gate = Barrier(2, timeout=5)
    active = set()
    calls = []
    lock = Lock()
    metrics = []

    def callback(_self, purpose, **body):
        if purpose == "attempts":
            with lock:
                active.add(body["case_id"])
                calls.append(len(active))
                index = len(calls)
            if index <= 4:
                gate.wait()
            return _reply()
        if purpose == "receipt":
            with lock:
                active.remove(body["attempt"].case_id)
            assert body["status"] == "VERIFIED"
        if purpose == "artifact":
            metrics.extend(body["metrics"])
            done.set()
        return _reply()

    monkeypatch.setattr(Execution, "call", callback)
    assert job.dispatch().status_code == 202
    assert done.wait(15)
    assert calls == [1, 2, 1, 2, 1]
    assert metrics and job.publication().json()["metrics"] == metrics
    assert job.stop().status_code == 409
    summary = service.paths.runs / job.run_id / "artifact-v2" / "summary.json"
    summary.write_text("{}")
    assert job.publication().status_code == 409
    assert summary.read_text() == "{}"


@pytest.mark.parametrize("policy", ["fail", "unavailable"])
def test_proven_gateway_rejection_uses_failure_policy(engine, monkeypatch, policy):
    job = Job(*engine, failure_policy=policy)
    done = Event()
    statuses = []

    def reject(*_args):
        raise WorkerRemoteError("gateway_rejected", "retry exhausted", retryable=False)

    def callback(_self, purpose, **body):
        if purpose == "receipt":
            statuses.append(body["status"])
            if body["status"] == "FAILED":
                done.set()
        if purpose == "artifact":
            assert all(metric["status"] == "unavailable" for metric in body["metrics"])
            done.set()
        return _reply()

    monkeypatch.setattr(Execution, "call", callback)
    monkeypatch.setattr(WorkerClient, "query", reject)
    assert job.dispatch().status_code == 202
    assert done.wait(15)
    assert statuses == ["FAILED" if policy == "fail" else "VERIFIED"]


def test_changed_persisted_receipt_never_reaches_recovery_inference(
    engine, monkeypatch
):
    service, _ = engine
    job = Job(*engine)
    lost = Event()
    reviewed = Event()
    recovery = []
    counts = []

    def callback(_self, purpose, **body):
        if purpose == "attempts":
            counts.append(body["case_id"])
        if purpose == "receipt":
            if body["status"] == "VERIFIED":
                recovery.append(body["attempt"].model_dump(mode="json"))
                lost.set()
                raise httpx.ReadError("lost ACK")
            assert body["status"] == "UNKNOWN"
            reviewed.set()
        return _reply()

    monkeypatch.setattr(Execution, "call", callback)
    assert job.dispatch().status_code == 202
    assert lost.wait(15)
    receipt = next(
        (service.paths.home / "managed" / job.run_id / "receipts").glob("*.json")
    )
    receipt.write_bytes(receipt.read_bytes() + b" ")
    assert job.dispatch(2, recovery=recovery).status_code == 202
    assert reviewed.wait(5)
    assert len(counts) == 1
    assert job.dispatch().status_code == 409
    assert job.stop().status_code == 409
    assert service.run_records.get(job.run_id).state == "running"
