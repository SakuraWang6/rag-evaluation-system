"""Managed plans must be bound to the private curator's current suite."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.cli import main
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.managed.admission import resolve
from rag_eval.managed.coordination import Execution
from rag_eval.storage.home_access import ManagedHomeError
from tests.rag_eval_platform.managed_fixture import fixture, publish_fixture_plans
from tests.rag_eval_platform.test_managed_execution import SECRET, Job, _reply
from tests.rag_eval_platform.test_managed_inference import study_analysis
from tests.rag_eval_platform.test_suites import _import, _paper, _request


def _prepared(tmp_path, monkeypatch, *, split="sealed_test"):
    platform = Path(__file__).parents[2]
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(map(str, [platform, platform / "src"]))
    )
    service = fixture(tmp_path)
    store = curation_store(service)
    imported = _import(store, _paper("synthetic", "An experiment in water filtration."))
    (suite,) = store.freeze(_request(imported, "papers", split=split))
    if split == "dev":
        _publish_development(suite, store.formal, service.formal_datasets)
    release_id = suite.members[0].release_id
    prepared = publish_fixture_plans(
        service, suite, service.experiments.get("one"),
        {"A": {"query_mode": "mix", "context_policy": "native"}},
    )
    name = prepared["plans"][0]["experiment_id"]
    with pytest.raises(ManagedHomeError):
        resolve(service, name)
    app = create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=SECRET
    )
    return service, store, release_id, app, name


def test_sealed_catalog_requires_grant_and_live_admission_before_exposure(
    tmp_path, monkeypatch, capsys
):
    service, _, release_id, app, name = _prepared(tmp_path, monkeypatch)
    with pytest.raises(FileNotFoundError):
        service.formal_datasets.releases.get(release_id)
    published = Event()
    calls = []

    def callback(_self, purpose, **body):
        calls.append(purpose)
        if purpose == "admit" and len(calls) == 1:
            raise httpx.HTTPStatusError(
                "denied",
                request=httpx.Request("POST", "https://control"),
                response=httpx.Response(403),
            )
        if purpose == "artifact":
            published.set()
        return _reply()

    monkeypatch.setattr(Execution, "call", callback)
    with TestClient(app) as client:
        job = Job(service, client, name=name, analysis=study_analysis(("qasper",)))
        assert job.payload["expected"]["split"] == "sealed_test"
        assert job.dispatch(grant_id=None).status_code == 403
        assert not calls
        assert job.dispatch().status_code == 403
        assert calls == ["admit"]
        assert not service.run_records.list()
        assert job.dispatch().status_code == 202
        assert published.wait(15)
        assert calls.count("attempts") == 1
        assert job.publication().status_code == 200
    monkeypatch.setenv("RAG_EVAL_SERVICE_SECRET", SECRET)
    assert main(["--home", str(tmp_path), "verify-run", job.run_id]) == 0
    assert "filtration" not in capsys.readouterr().out


@pytest.mark.parametrize("conflict", ["public-copy", "membership"])
def test_conflicting_sealed_membership_fails_before_admission(
    tmp_path, monkeypatch, conflict
):
    service, store, release_id, app, name = _prepared(tmp_path, monkeypatch)
    with TestClient(app) as client:
        job = Job(service, client, name=name, analysis=study_analysis(("qasper",)))
        if conflict == "public-copy":
            service.formal_datasets.releases.put(store.formal.releases.get(release_id))
        else:
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute("UPDATE suite_members SET source_digest=?", ("a" * 64,))
        assert job.dispatch().status_code == 409
        assert not service.run_records.list()


def test_matching_published_development_release_remains_public(tmp_path, monkeypatch):
    service, _, _, _, name = _prepared(tmp_path, monkeypatch, split="dev")
    admitted = resolve(service, name)
    assert admitted.split == "dev" and admitted.catalog is service.formal_datasets
