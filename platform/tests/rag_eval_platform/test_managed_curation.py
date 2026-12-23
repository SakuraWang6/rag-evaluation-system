"""The private suite registry and pre-existing plans use the same release pins."""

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
from rag_eval.runtime_admission import admit_new_public_experiment
from rag_eval.storage.home_access import ManagedHomeError
from tests.rag_eval_platform.managed_fixture import fixture, pin_synthetic
from tests.rag_eval_platform.test_managed_execution import SECRET, Job, _reply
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
    # The custodian prepares the fixture offline. The engine only resolves it.
    benchmark = store.formal.resolve_native_benchmark(release_id, seed=17)
    experiment = service.experiments.get("one").model_copy(
        update={
            "experiment_id": "curated",
            "dataset_release_id": release_id,
            "case_ids": None,
            "case_selection_id": benchmark.case_selection_id,
        }
    )
    system = service.system_resolver.plan_identity(
        "fake-rag", expected_adapter_id="fake"
    )
    plan = admit_new_public_experiment(experiment, benchmark, system_identity=system)
    service.resolved_run_plans.create(plan)
    pin_synthetic(service, plan)
    service.experiments.create(experiment)
    with pytest.raises(ManagedHomeError):
        resolve(service, "curated")
    app = create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=SECRET
    )
    return service, store, release_id, app


def test_sealed_catalog_requires_grant_and_live_admission_before_exposure(
    tmp_path, monkeypatch, capsys
):
    service, _, release_id, app = _prepared(tmp_path, monkeypatch)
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
        job = Job(service, client, name="curated")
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
    service, store, release_id, app = _prepared(tmp_path, monkeypatch)
    with TestClient(app) as client:
        job = Job(service, client, name="curated")
        if conflict == "public-copy":
            service.formal_datasets.releases.put(store.formal.releases.get(release_id))
        else:
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute("UPDATE suite_members SET source_digest=?", ("a" * 64,))
        assert job.dispatch().status_code == 409
        assert not service.run_records.list()


def test_matching_published_development_release_remains_public(tmp_path, monkeypatch):
    service, _, _, _ = _prepared(tmp_path, monkeypatch, split="dev")
    admitted = resolve(service, "curated")
    assert admitted.split == "dev" and admitted.catalog is service.formal_datasets
