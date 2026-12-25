"""An admission probe needs exactly one successful readiness observation per launch."""

from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from rag_eval.adapters.fake import create_worker_definition
from rag_eval.contracts.wire import WorkerHealthV2
from rag_eval.managed.engine import probe_worker
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.worker.client import WorkerClient, WorkerProtocolError
from rag_eval.worker.process import WorkerCommand


def _client(run_id, states, calls):
    identity = create_worker_definition().identity
    replies = iter(states)

    def respond(request):
        assert (request.method, request.url.path) == ("GET", "/health")
        calls.append(run_id)
        ready = next(replies, False)
        report = WorkerHealthV2(
            identity=identity,
            ready=ready,
            status="initialized" if ready else "unavailable",
            details={"launch": run_id},
        )
        return httpx.Response(200, json=report.model_dump(mode="json"))

    client_factory = partial(httpx.Client, transport=httpx.MockTransport(respond))
    with patch.object(httpx, "Client", client_factory):
        return WorkerClient("http://worker.invalid", token="fixture", run_id=run_id)


def test_probe_reuses_only_the_current_launch_readiness(tmp_path, monkeypatch):
    service = PlatformService(PlatformPaths(tmp_path), product_enabled=False)
    command = WorkerCommand("fake", "rag_eval.adapters.fake:create_worker_definition")
    launches, calls, stopped = [], [], []

    def start(request):
        launches.append(request.run_id)
        states = [False, True] if len(launches) == 1 else [True]
        client = _client(request.run_id, states, calls)
        client.wait_until_ready()

        def stop():
            client.close()
            stopped.append(request.run_id)

        return SimpleNamespace(client=client, stop=stop)

    monkeypatch.setattr(service.providers.get("local"), "start", start)
    for _ in range(2):
        report = probe_worker(service, "local", command)
        assert stopped == launches
        assert report.ready
        assert report.details["launch"] == launches[-1]

    first, second = launches
    assert first != second
    assert calls == [first, first, second]


def test_explicit_health_refresh_does_not_overwrite_startup_observation():
    calls = []
    client = _client("worker", [True, False], calls)
    try:
        ready = client.wait_until_ready()
        assert ready.ready
        assert not client.health().ready
        assert client.startup_health == ready
        assert calls == ["worker", "worker"]
    finally:
        client.close()


def test_probe_stops_worker_after_readiness_timeout(tmp_path, monkeypatch):
    service = PlatformService(PlatformPaths(tmp_path), product_enabled=False)
    command = WorkerCommand("fake", "rag_eval.adapters.fake:create_worker_definition")
    calls = []
    client = _client("worker", [True], calls)
    client.wait_until_ready()
    with pytest.raises(WorkerProtocolError, match="timed out"):
        client.wait_until_ready(timeout=0)
    handle = SimpleNamespace(client=client, stop=Mock(side_effect=client.close))
    monkeypatch.setattr(service.providers.get("local"), "start", lambda request: handle)
    with pytest.raises(WorkerProtocolError, match="startup"):
        probe_worker(service, "local", command)
    handle.stop.assert_called_once_with()
    assert calls == ["worker"]
