"""A contended workspace writer must not block independent HTTP requests."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.rag_eval_platform.test_publication_recovery import _propose, _start


@pytest.mark.parametrize("operation", ["approve", "admit"])
def test_health_remains_available_while_an_editor_waits_for_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    if operation == "approve":
        url, request = _propose(platform, client, dataset_id, target)
    else:
        root = f"/api/v1/authoring/datasets/{dataset_id}/targets"
        revised = client.post(
            f"{root}/{target.target_id}/revisions",
            json={"reviewer": "editor", "reason": "revise coverage"},
        )
        url = f"{root}/{revised.json()['successor']['target_id']}/admission-reviews"
        request = {"reviewer": "curator", "decision": "PASS", "reason": "verified"}

    # Observe the real SQLite lock request. Release the reservation on timeout
    # so a failure never needs to wait for the database's busy timeout.
    waiting = threading.Event()
    connect = sqlite3.connect

    def observed(path, *args, **kwargs):
        connection = connect(path, *args, **kwargs)
        if Path(path).name == f"{dataset_id}.sqlite":
            connection.set_trace_callback(
                lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None
            )
        return connection

    with client, ThreadPoolExecutor(max_workers=2) as workers:
        with platform.authoring.store.mutation(dataset_id):
            monkeypatch.setattr(sqlite3, "connect", observed)
            pending = workers.submit(client.post, url, json=request)
            assert waiting.wait(3)
            health = workers.submit(client.get, "/api/v1/health")
            assert health.result(timeout=2).status_code == 200
            assert not pending.done()
        saved = pending.result(timeout=5)
        assert saved.status_code == 200, saved.text
