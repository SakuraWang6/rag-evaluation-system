"""Late source links quarantine eligibility without altering historical evidence."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.cli import main
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.family_reviews import FamilyReview
from rag_eval.jobs import JobStatus
from rag_eval.managed.admission import resolve
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.runtime_admission import NewRunAdmissionError
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_managed_execution, test_managed_planning
from tests.rag_eval_platform.test_managed_planning import SECRET, config, plans
from tests.rag_eval_platform.test_public_import import _metadata
from tests.rag_eval_platform.test_suite_history import (
    _admissions,
    _bridge,
    _membership,
    _open,
    _repack,
)
from tests.rag_eval_platform.test_suites import _import, _paper, _request

custodian = test_managed_planning.custodian


def _source(tmp, key, *papers):
    data, meta = tmp / f"{key}.json", tmp / f"{key}.meta"
    data.write_bytes(json.dumps(papers).encode())
    meta.write_text(_metadata(data.read_bytes()).model_dump_json())
    return ["import-public", data, "--metadata", meta, "--suite-key", key]


def _review(key, decision):
    return [
        "review-conflict",
        key,
        "--decision",
        decision,
        "--reviewer",
        "custodian-7",
        "--reason",
        "Checked original publications.",
    ]


@pytest.mark.parametrize("damaged", [True, False])
@pytest.mark.parametrize("alone", [True, False])
def test_custodian_dismisses_only_the_disputed_link_and_preserves_original_pools(
    tmp_path, capsys, damaged, alone
):
    home = tmp_path / "home"

    def cli(*args, error=None):
        result = main(["--home", str(home), *map(str, args)])
        capture = capsys.readouterr()
        if error:
            assert result == 2 and not capture.out and error in capture.err, capture
        else:
            assert result == 0, capture.err
            return json.loads(capture.out)

    def reviewed(key, split, *papers):
        args = _source(tmp_path, key, *papers)
        preview = cli(*args, "--review-output", tmp_path / f"{key}.review")
        return [*args, "--split", split, "--review-digest", preview["import_digest"]]

    a = cli(*reviewed("a", "dev", _paper("one", "Tides.")))["suites"][0]
    c = cli(*reviewed("c", "sealed_test", _paper("two", "Dunes.")))["suites"][0]
    bridge = _bridge()
    if damaged:
        bridge["full_text"] = None
    three = _paper("three", "Ferns.")
    b = reviewed("b", "dev", *([bridge] if alone else [three, bridge]))
    d = reviewed("d", "sealed_test", _paper("two", "Dunes."))
    service = PlatformService(PlatformPaths(home))
    store = curation_store(service)
    before = _admissions(store)
    cli(*b[:-1], "0" * 64, error="review digest mismatch")
    assert cli("suite-conflicts") == []
    cli(*b, error="ambiguous overlap")
    (pending,) = cli("suite-conflicts")
    key = pending["conflict_digest"]
    assert pending["status"] == "pending"
    assert pending["import_digests"] == [b[-1]]
    for args in (b, d):
        cli(*args, error="overlap")
    for name in ("b", "d"):
        cli("verify-suite", name, 1, "--history-only", error="not found")
    for suite in (a, c):
        args = ["verify-suite", suite["suite_key"], 1]
        cli(*args, error="overlap pending")
        cli(*args, "--history-only", "--digest", "0" * 64, error="digest")
        assert cli(*args, "--history-only") == {
            "history_only": True,
            "suite_key": suite["suite_key"],
            "revision": 1,
            "manifest_digest": suite["manifest_digest"],
            "conflicts": [{"conflict_digest": key, "status": "pending"}],
        }
    assert _admissions(store) == before
    assert len(service.formal_datasets.releases.list()) == 1
    assert cli("suite-conflicts") == [pending]

    clean = cli(*reviewed("safe", "dev", three))["suites"][0]
    assert cli("verify-suite", "safe", 1) == clean
    review = _review(key, "false_link")
    cli(*review[:-1], " ", error="reason")
    assert cli("suite-conflicts") == [pending]
    receipt = cli(*review)
    assert receipt["status"] == "false_link" and receipt["decision_digest"]
    assert cli(*review) == receipt
    cli(*_review(key, "confirmed"), error="immutable")
    output = tmp_path / "private-audit.json"
    assert cli("suite-conflicts", "--audit-output", output) == [receipt]
    cli("suite-conflicts", "--audit-output", output, error="File exists")
    assert output.stat().st_mode & 0o077 == 0
    (entry,) = json.loads(output.read_bytes())
    assert entry["review"]["reviewer"] == "custodian-7"
    assert entry["review"]["reason"] == review[-1]
    assert "custodian-7" not in json.dumps(receipt) and review[-1] not in json.dumps(
        receipt
    )
    assert len(entry["finding"]["families"]) == 2

    cli(*b, error="dismissed")
    assert cli("suite-conflicts") == [receipt]
    assert cli("verify-suite", "a", 1) == a
    assert cli("verify-suite", "c", 1) == c
    assert cli(*d)["suites"][0]["pool_key"] == c["pool_key"]
    assert _admissions(store)["holdout_pools"] == before["holdout_pools"]


def test_managed_revalidation_and_new_plans_fail_closed_until_review(
    tmp_path, custodian, monkeypatch
):
    cli, service = custodian
    cli(*_source(tmp_path, "a", _paper("one", "Tides.")), "--managed")
    (sealed,) = cli(
        *_source(tmp_path, "c", _paper("two", "Dunes.")),
        "--split",
        "sealed_test",
        "--managed",
    )["suites"]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    args = plans(sealed, deploy)
    result = cli(*args)
    plan = result["plans"][0]["experiment_id"]
    assert resolve(service, plan).split == "sealed_test"
    before = _admissions(curation_store(service))
    cli(*_source(tmp_path, "b", _bridge()), "--managed", status=2)
    (incident,) = cli("suite-conflicts", "--managed")
    review = _review(incident["conflict_digest"], "confirmed")
    cli("suite-conflicts", status=2)
    cli("verify-suite", "c", 1, "--history-only", status=2)
    cli(*review, status=2)
    with monkeypatch.context() as context:
        context.setenv("RAG_EVAL_SERVICE_SECRET", "untrusted" * 6)
        cli(*review, "--managed", status=2)
    assert cli("suite-conflicts", "--managed") == [incident]
    cli(*args, status=2)
    with pytest.raises(ValueError, match="overlap pending"):
        resolve(service, plan)

    monkeypatch.setattr(test_managed_execution, "SECRET", SECRET)
    app = create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=SECRET
    )
    with TestClient(app) as client:
        for route, purpose, data in (
            (
                "suites",
                "resolve-suite",
                {k: sealed[k] for k in ("suite_key", "revision", "manifest_digest")},
            ),
            ("plans", "resolve", {"experiment_id": plan}),
        ):
            payload = json.dumps(data).encode()
            response = client.post(
                f"/internal/v1/{route}/resolve",
                content=payload,
                headers=test_managed_execution._headers(purpose, payload),
            )
            assert response.status_code == 409
            assert response.json() == {"code": "IDENTITY_OR_CONTENT_INVALID"}
    approved = cli(*review, "--managed")
    assert approved["status"] == "confirmed"
    cli(*_review(incident["conflict_digest"], "false_link"), "--managed", status=2)
    assert cli("suite-conflicts", "--managed") == [approved]
    assert (
        cli("verify-suite", "c", 1, "--history-only", "--managed")["conflicts"][0][
            "status"
        ]
        == "confirmed"
    )
    cli(*args, status=2)
    with pytest.raises(ValueError, match="overlap confirmed"):
        resolve(service, plan)
    assert _admissions(curation_store(service)) == before
    assert not service.run_records.list() and not service.jobs.list()


def _late_link(store):
    one = _import(store, _paper("one", "Tides."))
    two = _import(store, _paper("two", "Dunes."))
    store.freeze(_request(one, "a", split="dev"), _request(two, "c"))
    return _import(store, _bridge(), excluded=1)


def _decision(digest, decision="false_link"):
    return FamilyReview(
        conflict_digest=digest,
        decision=decision,
        reviewer="reviewer",
        reason="Verified document identity.",
    )


def test_concurrent_duplicate_incidents_and_conflicting_reviews_are_serialized(
    tmp_path,
):
    store = _open(tmp_path)
    link = _late_link(store)
    before = _admissions(store)

    def submit(_):
        with pytest.raises(ValueError, match="overlap"):
            _open(tmp_path).observe_rejected(link)

    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(submit, range(3)))
        (incident,) = store.family_conflicts()

        def decide(decision):
            try:
                return _open(tmp_path).review_conflict(
                    _decision(incident["conflict_digest"], decision)
                )
            except ValueError as error:
                assert "immutable" in str(error)
                return None

        (receipt,) = filter(None, workers.map(decide, ("confirmed", "false_link")))
    assert _open(tmp_path).family_conflicts() == [receipt]
    assert _admissions(store) == before
    with closing(store._connect()) as db:
        for table in ("family_reviews", "family_conflicts"):
            for query in (f"DELETE FROM {table}", f"UPDATE {table} SET payload='{{}}'"):
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    db.execute(query)


def test_distinct_witnesses_need_distinct_decisions_and_intact_provenance(tmp_path):
    store = _open(tmp_path)
    first = _late_link(store)
    second = _import(store, _bridge("another"), excluded=1)
    for link in (first, second):
        with pytest.raises(ValueError, match="overlap"):
            store.observe_rejected(link)
    cases = {
        x["import_digests"][0]: x["conflict_digest"] for x in store.family_conflicts()
    }
    assert cases.keys() == {first.digest, second.digest}
    store.review_conflict(_decision(cases[first.digest]))
    with pytest.raises(ValueError, match="overlap pending"):
        store.verify("c", 1)
    witness = store.formal.releases.root / "public-imports" / f"{second.digest}.json"
    witness.write_text("{}")
    with pytest.raises(ValueError, match="invalid public import"):
        store.review_conflict(_decision(cases[second.digest]))
    with pytest.raises(ValueError, match="overlap pending"):
        store.verify("a", 1)


def test_transitive_evidence_restricts_new_aliases_and_additional_registered_families(
    tmp_path,
):
    store = _open(tmp_path)
    first = _late_link(store)
    three = _import(store, _paper("three", "Ferns."))
    store.freeze(_request(three, "third"))
    before = _admissions(store)
    # The intermediate aliases are learned across independent rejected batches.
    for link in (
        first,
        _import(store, _bridge("extension", ("bridge", "future")), excluded=1),
    ):
        with pytest.raises(ValueError, match="overlap"):
            _open(tmp_path).observe_rejected(link)
    future = _import(store, _paper("future", "Tundra."))
    with pytest.raises(ValueError, match="overlap"):
        _open(tmp_path).freeze(_request(future, "renamed"))
    link = _import(store, _bridge("new", ("extension", "three")), excluded=1)
    with pytest.raises(ValueError, match="overlap"):
        _open(tmp_path).observe_rejected(link)
    cases = {x["family_count"]: x["conflict_digest"] for x in store.family_conflicts()}
    assert cases.keys() == {2, 3}
    with pytest.raises(ValueError, match="overlap pending"):
        _open(tmp_path).verify("third", 1)
    store.review_conflict(_decision(cases[2]))
    renamed = _import(store, dict(_paper("other", "Currents."), family_aliases=["one"]))
    with pytest.raises(ValueError, match="overlap"):
        _open(tmp_path).freeze(_request(renamed, "alias", split="dev"))
    assert _admissions(store) == before
    store.review_conflict(_decision(cases[3]))
    for key in ("a", "c", "third"):
        assert _open(tmp_path).verify(key, 1)


def _separate_families(tmp_path):
    store = _open(tmp_path)
    originals = store.freeze(
        *(
            _request(
                _import(store, _paper(word, f"Text about {word}.")), word, split=split
            )
            for word, split in zip(
                ("one", "two", "three", "four"),
                ("dev", "sealed_test", "dev", "sealed_test"),
                strict=True,
            )
        )
    )
    return store, {suite.suite_key: suite for suite in originals}


def _observe_bridge(store, name, left, right):
    link = _import(store, _bridge(name, (left, right)), excluded=1)
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(link)
    found = [
        item["conflict_digest"]
        for item in store.family_conflicts()
        if link.digest in item["import_digests"]
    ]
    assert len(found) == 1
    return found[0]


def test_connecting_two_quarantined_pairs_requires_a_separate_decision(tmp_path):
    store, originals = _separate_families(tmp_path)
    before = _admissions(store)
    ab = _observe_bridge(store, "ab-link", "one", "two")
    cd = _observe_bridge(store, "cd-link", "three", "four")
    ac = _observe_bridge(store, "ac-link", "one", "cd-link")
    store.review_conflict(_decision(ab))
    # A is still linked to CD. B was connected only by the dismissed witness.
    reopened = _open(tmp_path)
    assert reopened.verify("two", 1) == originals["two"]
    assert any(
        row["conflict_digest"] == ac for row in reopened.history("one", 1)["conflicts"]
    )
    with pytest.raises(ValueError, match="overlap pending"):
        reopened.verify("one", 1)
    with pytest.raises(ValueError, match="overlap pending"):
        _membership(reopened, originals["one"].members[0])
    reopened.review_conflict(_decision(ac))
    assert reopened.verify("one", 1) == originals["one"]
    with pytest.raises(ValueError, match="overlap pending"):
        reopened.verify("three", 1)
    reopened.review_conflict(_decision(cd))
    assert _admissions(store) == before


def test_overlapping_bridges_do_not_duplicate_decisions_or_restrict_unrelated_family(
    tmp_path,
):
    store, originals = _separate_families(tmp_path)
    ab = _observe_bridge(store, "ab-link", "one", "two")
    bc = _observe_bridge(store, "bc-link", "two", "three")
    assert len(store.family_conflicts()) == 2
    store.review_conflict(_decision(ab))
    assert _open(tmp_path).verify("one", 1) == originals["one"]
    assert _open(tmp_path).verify("four", 1) == originals["four"]
    store.review_conflict(_decision(bc, "confirmed"))
    for key in ("two", "three"):
        with pytest.raises(ValueError, match="overlap confirmed"):
            _open(tmp_path).verify(key, 1)


def test_failed_material_relabel_does_not_poison_independent_suites(tmp_path):
    store = _open(tmp_path)
    original = _import(store, _paper("one", "Tides."))
    (sealed,) = store.freeze(_request(original, "sealed"))
    link = _repack(store, _bridge(), synthetic=False)
    with pytest.raises(ValueError, match="material kinds"):
        store.observe_rejected(link)
    assert _open(tmp_path).verify("sealed", 1) == sealed
    independent = _import(store, _paper("new", "Creeks."))
    _open(tmp_path).freeze(_request(independent, "unaffected"))


def test_published_development_copy_cannot_start_a_new_experiment(tmp_path, capsys):
    home = tmp_path / "home"
    base = ["--home", str(home)]
    assert main([*base, "register-fake"]) == 0
    capsys.readouterr()
    for key, split, paper in (
        ("a", "dev", _paper("one", "Tides.")),
        ("c", "sealed_test", _paper("two", "Dunes.")),
    ):
        assert (
            main([*base, *map(str, _source(tmp_path, key, paper)), "--split", split])
            == 0
        )
        capsys.readouterr()
    service = PlatformService(PlatformPaths(home))
    (release,) = service.formal_datasets.releases.list()
    benchmark = service.formal_datasets.resolve_native_benchmark(release.release_id)
    experiment = ExperimentSpec(
        experiment_id="private-test",
        display_name="Private test",
        dataset_release_id=benchmark.release_id,
        case_selection_id=benchmark.case_selection_id,
        system_id="fake-rag",
        adapter_id="fake",
        query_config={
            "generate_answer": True,
            "retrieval_candidate_k": 5,
            "final_context_k": 3,
            "max_context_tokens": 2048,
            "generation_options": {},
        },
        metric_config={"k_values": [1, 3, 5]},
    )
    queued = service.queue_new_public_experiment(experiment)
    plans_before = service.resolved_run_plans.list()
    assert main([*base, *map(str, _source(tmp_path, "b", _bridge()))]) == 2
    capsys.readouterr()
    with pytest.raises(NewRunAdmissionError):
        service.queue_new_public_experiment(experiment)
    assert service.resolved_run_plans.list() == plans_before
    assert len(service.jobs.list()) == 1
    ref = ResolvedRunPlanReferenceV2(
        path=queued.resolved_plan_path, digest=queued.resolved_plan_digest
    )
    with pytest.raises(NewRunAdmissionError, match="not eligible"):
        service.executor.execute(
            experiment,
            service.system_resolver.resolve(experiment.system_id).command,
            resolved_plan=service.resolved_run_plans.get(ref),
            resolved_plan_reference=ref,
        )
    assert service.supervisor.run_once()
    failed = service.jobs.get(queued.job_id)
    assert failed.status == JobStatus.FAILED
    assert failed.error == "development Release is not eligible for execution"
    assert not service.run_records.list()
