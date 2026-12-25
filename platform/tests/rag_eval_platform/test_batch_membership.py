"""A single membership pass may serve a batch, never the next admission."""

import json
import shutil
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from rag_eval.datasets import family_reviews, suites
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.family_reviews import FamilyReview
from rag_eval.datasets.suites import BenchmarkSuiteStore, SuitePosition
from rag_eval.managed import api, engine, reports
from rag_eval.managed.admission import BatchChecks, resolve
from rag_eval.managed.bindings import Publication
from rag_eval.managed.research import WorkerPin
from tests.rag_eval_platform import test_managed_execution as handoff
from tests.rag_eval_platform import test_managed_planning as planning
from tests.rag_eval_platform.test_curation_cli import _papers
from tests.rag_eval_platform.test_managed_reports import _paired_study
from tests.rag_eval_platform.test_suite_history import _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table

ROUTE = "/internal/v1/plans/resolve-batch"
custodian = planning.custodian


def _position(suite, member):
    return SuitePosition(
        suite.suite_key,
        suite.revision,
        suite.manifest_digest,
        suite.members.index(member),
        len(suite.members),
    )


def _lookup(index, member, expected=None):
    return index.release_split(
        member.release_id,
        member.release_digest,
        member.source_digest,
        expected=expected,
    )


def _history(store):
    dev = _import(store, _paper("one", "Tides."))
    sealed = _import(store, _paper("two", "Dunes."), _paper("three", "Clouds."))
    _, suite = store.freeze(
        _request(dev, "dev", split="dev"), _request(sealed, "sealed")
    )
    return suite, _import(store, _bridge(), excluded=1)


def test_new_pending_link_invalidates_live_and_future_batch_memberships(tmp_path):
    store = _open(tmp_path)
    suite, bridge = _history(store)
    clean = next(m for m in suite.members if m.source_id == "three")
    implicated = next(m for m in suite.members if m.source_id == "two")
    expected = _position(suite, clean)
    with store.release_index() as index:
        assert _lookup(index, clean, expected) == "sealed_test"
        for wrong in (
            replace(expected, ordinal=1 - expected.ordinal),
            replace(expected, member_count=1),
            replace(expected, manifest_digest="0" * 64),
            replace(expected, revision=2),
            replace(expected, suite_key="another"),
        ):
            with pytest.raises(ValueError, match="position"):
                _lookup(index, clean, wrong)
        with pytest.raises(ValueError, match="membership drift"):
            index.release_split(clean.release_id, "d" * 64, clean.source_digest)
        with pytest.raises(ValueError, match="membership drift"):
            index.release_split(clean.release_id, clean.release_digest, "d" * 64)
        # A second connection can record an incident during a long inference.
        with pytest.raises(ValueError, match="ambiguous"):
            _open(tmp_path).observe_rejected(bridge)
        with pytest.raises(ValueError, match="registry changed"):
            _lookup(index, clean, expected)
        with (
            pytest.raises(ValueError, match="registry changed"),
            index.publication_guard(),
        ):
            pytest.fail("changed registry admitted to publication")

    with store.release_index() as index:
        assert _lookup(index, clean) == "sealed_test"
        with pytest.raises(ValueError, match="overlap pending"):
            _lookup(index, implicated)
        # The unrelated member cannot be used to qualify the *complete* suite.
        with pytest.raises(ValueError, match="overlap pending"):
            _lookup(index, clean, expected)
    (incident,) = store.family_conflicts()
    store.review_conflict(
        FamilyReview(
            conflict_digest=incident["conflict_digest"],
            decision="false_link",
            reason="Reviewed independent sources",
            reviewer="custodian",
        )
    )
    with store.release_index() as index:
        assert _lookup(index, clean, expected) == "sealed_test"


@pytest.mark.parametrize("replace_registry", [True, False])
def test_publication_rejects_changed_import_and_replaced_registry(
    tmp_path, replace_registry
):
    store = _open(tmp_path)
    suite, _ = _history(store)
    with store.release_index() as index:
        if replace_registry:
            alternate = store.path.with_suffix(".copy")
            shutil.copyfile(store.path, alternate)
            alternate.replace(store.path)
        else:
            path = (
                store.formal.releases.root
                / "public-imports"
                / f"{suite.import_digests[0]}.json"
            )
            path.write_bytes(path.read_bytes() + b" ")
        with pytest.raises(ValueError, match="changed"), index.publication_guard():
            pytest.fail("changed input admitted to publication")


def test_development_source_checked_once_and_rechecked_before_publication(
    tmp_path, monkeypatch
):
    store = _open(tmp_path)
    imported = _import(store, _paper("one", "Reefs."), _paper("two", "Kelp."))
    (suite,) = store.freeze(_request(imported, "dev", split="dev"))
    checksum = Mock(wraps=suites.verify_source_checksum)
    monkeypatch.setattr(suites, "verify_source_checksum", checksum)
    with store.release_index() as index:
        for member in suite.members:
            assert _lookup(index, member, _position(suite, member)) == "dev"
        checksum.assert_called_once_with(store.formal, imported.metadata.source_sha256)
        source = (
            store.formal.releases.root
            / "public-imports"
            / "sources"
            / f"{imported.metadata.source_sha256}.json"
        )
        source.write_bytes(source.read_bytes() + b" ")
        with pytest.raises(ValueError, match="changed"), index.publication_guard():
            pytest.fail("changed source admitted to publication")
    with pytest.raises(ValueError, match="source checksum mismatch"):
        _lookup(store, member, _position(suite, member))


@pytest.fixture
def controlled(custodian, tmp_path, monkeypatch):
    cli, service = custodian
    (suite,) = cli(*_papers(tmp_path), "--managed", "--split", "sealed_test")["suites"]
    deploy = cli("managed-deploy", planning.config(tmp_path, "/variant/bin/python"))
    batch = cli(*planning.plans(suite, deploy))
    ids = [row["experiment_id"] for row in reversed(batch["plans"])]
    monkeypatch.setattr(handoff, "SECRET", planning.SECRET)
    app = api.create_managed_app(
        service, control_url="http://127.0.0.1:1", hmac_secret=planning.SECRET
    )
    with TestClient(app) as client:
        yield service, client, ids, [suite["manifest_digest"]]


def _post(client, ids, manifests):
    body = json.dumps({"experiment_ids": ids, "manifest_digests": manifests}).encode()
    return client.post(
        ROUTE, content=body, headers=handoff._headers("resolve-batch", body)
    )


def test_every_chunk_rechecks_the_complete_study_across_domains(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    store = curation_store(service)
    papers, bridge = _history(store)
    (finance,) = store.freeze(
        _request(_import(store, _table("boats", "acme", "York", "Wheat.")), "finance")
    )
    deploy = cli("managed-deploy", planning.config(tmp_path, "/variant/bin/python"))
    chunks = []
    for suite in (papers, finance):
        matrix = cli(*planning.plans(suite.model_dump(mode="json"), deploy))
        chunks.append([plan["experiment_id"] for plan in matrix["plans"]])
    left, right = chunks
    manifests = [papers.manifest_digest, finance.manifest_digest]
    monkeypatch.setattr(handoff, "SECRET", planning.SECRET)
    app = api.create_managed_app(
        service, control_url="http://127.0.0.1:1", hmac_secret=planning.SECRET
    )
    with TestClient(app) as client:
        combined = right + left
        history = Mock(wraps=BenchmarkSuiteStore._history)
        monkeypatch.setattr(BenchmarkSuiteStore, "_history", lambda *a: history(*a))
        matrices = Mock(wraps=Publication.model_validate_json)
        monkeypatch.setattr(Publication, "model_validate_json", matrices)
        reply = _post(client, combined, manifests)
        assert reply.status_code == 200
        assert [item["experiment_id"] for item in reply.json()["plans"]] == combined
        assert history.call_count == 1 and matrices.call_count == 2
        # The referenced suite exists, but does not cover the requested plans.
        assert _post(client, left, [finance.manifest_digest]).status_code == 409
        assert _post(client, right, [papers.manifest_digest]).status_code == 409
        assert _post(client, left, manifests).status_code == 200
        with pytest.raises(ValueError, match="ambiguous"):
            store.observe_rejected(bridge)
        # A late first-domain conflict must block the second page before
        # any of its workers are probed, without blocking an unrelated study.
        with monkeypatch.context() as guard:
            guard.setattr(engine, "probe_worker", lambda *_: pytest.fail("late probe"))
            assert _post(client, right, manifests).status_code == 409
        assert _post(client, right, [finance.manifest_digest]).status_code == 200
        (incident,) = store.family_conflicts()
        store.review_conflict(
            FamilyReview(
                conflict_digest=incident["conflict_digest"],
                decision="false_link",
                reason="Sources independently verified",
                reviewer="custodian",
            )
        )
        assert _post(client, right, manifests).status_code == 200
    assert not service.jobs.list() and not service.run_records.list()


def test_batch_requires_distinct_known_manifests_and_a_bound_plan(
    controlled, monkeypatch
):
    _service, client, ids, manifests = controlled
    for invalid in (
        [],
        None,
        manifests * 2,
        manifests[0],
        [True],
        ["F" * 64],
        ["f" * 63],
        ["sha256:" + manifests[0]],
        [f"{i:064x}" for i in range(12_001)],
    ):
        assert _post(client, ids, invalid).status_code == 422
    valid = json.dumps({"experiment_ids": ids, "manifest_digests": manifests})
    for raw in (
        json.dumps({"experiment_ids": ids}),
        valid[:-1] + ', "extra": true}',
        '{"manifest_digests": [], ' + valid[1:],
    ):
        body = raw.encode()
        response = client.post(
            ROUTE, content=body, headers=handoff._headers("resolve-batch", body)
        )
        assert response.status_code == 422
    assert _post(client, ids, [*manifests, "0" * 64]).status_code == 409

    original = BatchChecks.resolve

    def unbound(*args):
        return replace(original(*args), suite_binding=None)

    monkeypatch.setattr(BatchChecks, "resolve", unbound)
    monkeypatch.setattr(engine, "probe_worker", lambda *_: pytest.fail("unbound plan"))
    response = _post(client, ids, manifests)
    assert response.status_code == 409 and ids[0] not in response.text


def test_one_history_one_matrix_two_worker_probes_and_every_pin(
    controlled, monkeypatch
):
    service, client, ids, manifests = controlled
    expected = [resolve(service, key).metadata() for key in ids]
    assert len(expected) == 4
    probes = Mock(wraps=engine.probe_worker)
    monkeypatch.setattr(engine, "probe_worker", probes)
    matrices = Mock(wraps=Publication.model_validate_json)
    monkeypatch.setattr(Publication, "model_validate_json", matrices)
    history = Mock(wraps=BenchmarkSuiteStore._history)
    monkeypatch.setattr(BenchmarkSuiteStore, "_history", lambda *a: history(*a))
    load = Mock(wraps=suites.load_pinned_import)
    monkeypatch.setattr(suites, "load_pinned_import", load)
    monkeypatch.setattr(family_reviews, "load_pinned_import", load)
    checks = Mock(wraps=WorkerPin.check_health)
    monkeypatch.setattr(WorkerPin, "check_health", lambda *a: checks(*a))

    for request in (1, 2):
        response = _post(client, ids, manifests)
        assert response.status_code == 200 and response.json() == {"plans": expected}
        assert response.headers["cache-control"] == "no-store"
        assert history.call_count == load.call_count == matrices.call_count == request
        assert probes.call_count == 2 * request
        assert checks.call_count == 4 * request
    assert not service.run_records.list() and not service.jobs.list()

    probes.side_effect = ValueError("worker drift")
    rejected = _post(client, ids, manifests)
    assert rejected.status_code == 409 and ids[0] not in rejected.text


def test_resolve_batch_requires_scoped_signature_and_complete_response(
    controlled, monkeypatch
):
    service, client, ids, manifests = controlled
    body = json.dumps({"experiment_ids": ids, "manifest_digests": manifests}).encode()
    assert client.post(ROUTE, content=body).status_code == 401
    for headers in (
        handoff._headers("resolve", body),
        handoff._headers("resolve-batch", body, job=str(uuid4()), epoch=1),
        handoff._headers("resolve-batch", body + b" "),
    ):
        assert client.post(ROUTE, content=body, headers=headers).status_code == 403

    for invalid in (
        [],
        ids * 2,
        ["../bad"],
        [False],
        ["x" * 129],
        ["trial"] * 2049,
        [f"p{i}" for i in range(2049)],
    ):
        assert _post(client, invalid, manifests).status_code == 422
    rejected = _post(client, [ids[0], "missing"], manifests)
    assert rejected.status_code == 409 and ids[0] not in rejected.text

    payload = body.ljust(2 * 1024 * 1024)
    for data, status in ((payload, 200), (payload + b" ", 413)):
        response = client.post(
            ROUTE, content=data, headers=handoff._headers("resolve-batch", data)
        )
        assert response.status_code == status

    # Include the envelope and comma bytes in the cap. Reject even one
    # oversized plan without truncation or issuance of a partial response.
    response = _post(client, ids[:1], manifests)
    assert response.status_code == 200
    monkeypatch.setattr(api, "MAX_RESOLVED_BYTES", len(response.content))
    assert _post(client, ids[:1], manifests).status_code == 200
    assert _post(client, ids[:2], manifests).status_code == 413
    monkeypatch.setattr(api, "MAX_RESOLVED_BYTES", len(response.content) - 1)
    assert _post(client, ids[:1], manifests).status_code == 413

    with BatchChecks(service) as checks:
        with pytest.raises(ValueError, match="another request"):
            checks.resolve(object(), ids[0])
        assert checks.resolve(service, ids[0]).split == "sealed_test"
    with pytest.raises(ValueError, match="another request"):
        checks.resolve(service, ids[0])


def test_publication_mutation_rejects_late_and_next_resolutions(controlled):
    service, client, ids, manifests = controlled
    with BatchChecks(service) as checks:
        admitted = checks.resolve(service, ids[0])
        key = ids[0].split("-")[1]
        path = service.paths.home / "managed" / "plan-batches" / f"{key}.json"
        content = json.loads(path.read_bytes())
        assert content["plans"][ids[0]] == admitted.reference.digest
        del content["plans"][ids[-1]]
        path.write_text(json.dumps(content))
        with (
            pytest.raises(ValueError, match="publication changed"),
            checks.publication_guard(),
        ):
            pytest.fail("replaced marker admitted to publication")
    assert _post(client, ids[:1], manifests).status_code == 409


def test_maximum_batch_keeps_every_plan_and_input_order(monkeypatch):
    keys = [f"exp-{i:0124}" for i in reversed(range(2048))]
    manifests = [f"{i:064x}" for i in range(12_000)]
    registry = Mock()
    binding = {"manifest_digest": manifests[-1]}

    def generate(_checks, _service, key):
        return SimpleNamespace(
            plan=SimpleNamespace(experiment_id=key),
            metadata=lambda: {"experiment_id": key, "suite_binding": binding},
        )

    monkeypatch.setattr(BatchChecks, "membership", lambda _: registry)
    monkeypatch.setattr(BatchChecks, "resolve", generate)
    monkeypatch.setattr(api, "preflight", lambda *_args, **_kwargs: None)
    body = json.dumps({"experiment_ids": keys, "manifest_digests": manifests}).encode()
    assert len(body) <= api.MAX_RESOLVE_BYTES
    response = api._resolve_batch(None, body)
    registry.require_manifests.assert_called_once_with(set(manifests))
    assert json.loads(response.body) == {
        "plans": [{"experiment_id": k, "suite_binding": binding} for k in keys]
    }


def test_freeze_rechecks_registry_after_inference_before_publishing(
    custodian, monkeypatch
):
    _cli, service = custodian
    store = curation_store(service)
    suite, bridge = _history(store)
    batch, rows = _paired_study("AB")
    member = suite.members[0]
    expected = _position(suite, member)
    pins = {pin.run_id: pin for pin in batch.runs}
    monkeypatch.setattr(
        reports, "_verified_cases", lambda *_: ((pins[row.run_id], row) for row in rows)
    )
    monkeypatch.setattr(reports, "_decision", lambda _, pin, row: row)

    def pair(_, *_args, checks, **_kwargs):
        return _lookup(checks.membership(), member, expected) == "sealed_test"

    monkeypatch.setattr(reports, "strict_pair", pair)
    infer = reports.infer

    def drift(*args, **kwargs):
        result = infer(*args, **kwargs)
        with pytest.raises(ValueError, match="ambiguous"):
            store.observe_rejected(bridge)
        return result

    monkeypatch.setattr(reports, "infer", drift)
    with pytest.raises(ValueError, match="registry changed"):
        reports.freeze_report(service, batch)
    root = service.paths.home / "managed" / "reports" / str(batch.study_id)
    assert not list(root.glob("*.json"))
