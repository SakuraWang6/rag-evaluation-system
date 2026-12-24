"""Late contact, witness adjudication and incomplete custody restores (#18)."""

import shutil

import pytest

from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.run import ComparisonTier
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.managed.admission import resolve
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_managed_planning
from tests.rag_eval_platform.test_comparison_eligibility import (
    _completed_pair,
    _query_spec,
)
from tests.rag_eval_platform.test_family_conflicts import _decision, _review, _source
from tests.rag_eval_platform.test_managed_planning import SECRET, config, plans
from tests.rag_eval_platform.test_suite_history import _admissions, _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table

custodian = test_managed_planning.custodian


def _reviewed(cli, tmp, key, *papers):
    args = [*_source(tmp, key, *papers), "--managed"]
    preview = cli(*args, "--review-output", tmp / f"{key}.review")
    return [*args, "--review-digest", preview["import_digest"]]


def _managed_pair(cli, service, tmp):
    args = _reviewed(cli, tmp, "c", _paper("two", "Dunes."))
    (sealed,) = cli(*args, "--split", "sealed_test")["suites"]
    deployment = cli("managed-deploy", config(tmp, "/variant/bin/python"))
    request = plans(sealed, deployment)
    ids = [row["experiment_id"] for row in cli(*request)["plans"]]
    assert len(ids) == 2
    for key in ids:
        assert resolve(service, key).split == "sealed_test"
    return args, sealed, request, ids


def _assert_plans_blocked(cli, service, request, ids):
    restarted = PlatformService(service.paths, managed_secret=SECRET)
    before = restarted.resolved_run_plans.list()
    for key in ids:
        with pytest.raises(ValueError):
            resolve(restarted, key)
    cli(*request, status=2)
    cli(*request[:-1], 18, status=2)
    assert restarted.resolved_run_plans.list() == before
    assert not restarted.jobs.list() and not restarted.run_records.list()


@pytest.mark.parametrize("alias", [False, True])
def test_explicit_contact_quarantines_sealed_source_and_plans_across_restart(
    tmp_path, custodian, alias
):
    cli, service = custodian
    source, sealed, request, ids = _managed_pair(cli, service, tmp_path)
    store = curation_store(service)
    before = _admissions(store)
    other = _reviewed(cli, tmp_path, "d", _paper("two", "Dunes."))
    if alias:
        source = _reviewed(cli, tmp_path, "missing", _bridge("obsolete", ("two",)))

    # Neither an ordinary failed publication nor an unverified report is contact.
    cli(*other, "--split", "dev", status=2)
    cli(*source[:-1], "0" * 64, "--record-development-contact", status=2)
    assert cli("suite-conflicts", "--managed") == []
    verify = ["verify-suite", "c", 1, "--managed"]
    assert cli(*verify) == sealed

    for _ in range(2):
        cli(*source, "--record-development-contact", status=2)
    (contact,) = cli("suite-conflicts", "--managed")
    assert contact["kind"] == "development_contact"
    assert contact["status"] == "pending"
    assert contact["family_count"] == 1
    assert contact["import_digests"] == [source[-1]]
    cli(*verify, status=2)
    cli(*other, "--split", "sealed_test", status=2)
    history = cli(*verify, "--history-only")
    assert history["manifest_digest"] == sealed["manifest_digest"]
    assert history["conflicts"][0]["conflict_digest"] == contact["conflict_digest"]
    _assert_plans_blocked(cli, service, request, ids)

    review = _review(contact["conflict_digest"], "confirmed")
    assert cli(*review, "--managed")["status"] == "confirmed"
    cli(*verify, status=2)
    _assert_plans_blocked(cli, service, request, ids)
    assert _admissions(store) == before


@pytest.mark.parametrize("contact_first", [False, True])
def test_dismissing_a_bridge_does_not_remove_an_independent_contact(
    tmp_path, custodian, contact_first
):
    cli, service = custodian
    source, sealed, request, ids = _managed_pair(cli, service, tmp_path)
    (dev,) = cli(*_reviewed(cli, tmp_path, "a", _paper("one", "Tides.")))["suites"]
    bridge = _reviewed(cli, tmp_path, "b", _bridge())
    report = [*source, "--record-development-contact"]
    for args in [report, bridge] if contact_first else [bridge, report]:
        cli(*args, status=2)
    issues = cli("suite-conflicts", "--managed")
    assert len(issues) == 2
    (link,) = [i for i in issues if i["import_digests"] == [bridge[-1]]]
    (contact,) = [i for i in issues if i["kind"] == "development_contact"]
    cli(*_review(link["conflict_digest"], "false_link"), "--managed")
    assert cli("verify-suite", "a", 1, "--managed") == dev
    cli("verify-suite", "c", 1, "--managed", status=2)
    _assert_plans_blocked(cli, service, request, ids)
    cli(*_review(contact["conflict_digest"], "false_link"), "--managed")
    assert cli("verify-suite", "c", 1, "--managed") == sealed
    assert [row["experiment_id"] for row in cli(*request)["plans"]] == ids


def test_mixed_contact_report_retains_each_independent_exposure(tmp_path):
    store = _open(tmp_path)
    (sealed,) = store.freeze(_request(_import(store, _paper("two", "Dunes.")), "c"))
    before = _admissions(store)["holdout_pools"]
    report = _import(store, _paper("two", "Dunes."), _paper("three", "Ferns."))
    with pytest.raises(ValueError):
        store.record_development_contact(report)

    reopened = _open(tmp_path)
    three = _import(reopened, _paper("three", "Ferns."))
    with pytest.raises(ValueError):
        reopened.freeze(_request(three, "leak"))
    history = reopened.history("c", 1)
    (pending,) = history["conflicts"]
    reopened.review_conflict(_decision(pending["conflict_digest"], "false_link"))
    assert reopened.verify("c", 1) == sealed
    with pytest.raises(ValueError):
        _open(tmp_path).freeze(_request(three, "still-protected"))
    assert _admissions(reopened)["holdout_pools"] == before


@pytest.mark.parametrize("order", ["separate", "bridge-first", "alias-first"])
def test_false_bridge_review_preserves_the_valid_alias_in_any_order(tmp_path, order):
    store = _open(tmp_path)
    dev, sealed = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "a", split="dev"),
        _request(_import(store, _paper("two", "Dunes.")), "c"),
    )
    before = _admissions(store)
    bridge = _bridge()
    valid = _bridge("third", ("one", "three"))
    if order == "separate":
        store.observe_rejected(_import(store, valid, excluded=1))
        docs = [bridge]
    elif order == "bridge-first":
        docs = [bridge, valid]
    else:
        docs = [valid, bridge]
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(_import(store, *docs, excluded=len(docs)))
    (incident,) = store.family_conflicts()
    store.review_conflict(_decision(incident["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("a", 1) == dev
    assert reopened.verify("c", 1) == sealed
    three = _import(reopened, _paper("three", "Ferns."))
    with pytest.raises(ValueError):
        reopened.freeze(_request(three, "leak"))
    assert _admissions(reopened) == before
    (related,) = reopened.freeze(_request(three, "related", split="dev"))
    assert related.members[0].family_key == dev.members[0].family_key


def _initial_splits(tmp_path):
    store = _open(tmp_path)
    store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "one", split="dev"),
        _request(_import(store, _paper("two", "Dunes.")), "two"),
    )
    return store


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("independent", [1, 2])
def test_only_connecting_witnesses_are_disputed(tmp_path, reverse, independent):
    store = _initial_splits(tmp_path)
    bridges = [
        _bridge("begin", ("one", "middle")),
        _bridge("end", ("middle", "two")),
        _bridge("branch", ("one", "third")),
        _bridge("leaf", ("third", "fourth")),
    ]
    if independent == 2:
        bridges.extend(
            [
                _bridge("other", ("one", "via")),
                _bridge("other-end", ("via", "two")),
            ]
        )
    if reverse:
        bridges.reverse()
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(_import(store, *bridges, excluded=len(bridges)))
    conflicts = store.family_conflicts()
    assert [issue["witness_count"] for issue in conflicts] == [2] * independent
    for item in conflicts:
        with pytest.raises(ValueError, match="overlap"):
            _open(tmp_path).verify("two", 1)
        store.review_conflict(_decision(item["conflict_digest"]))
    reopened = _open(tmp_path)
    dev = reopened.verify("one", 1)
    reopened.verify("two", 1)
    last = _import(reopened, _paper("fourth", "Ferns."))
    with pytest.raises(ValueError, match="family"):
        reopened.freeze(_request(last, "leak"))
    (related,) = reopened.freeze(_request(last, "allowed", split="dev"))
    assert related.members[0].family_key == dev.members[0].family_key


@pytest.mark.parametrize("scenario", ["same-batch", "already-disputed", "damaged"])
def test_rejected_reports_still_record_independent_development_exposure(
    tmp_path, scenario
):
    store = _initial_splits(tmp_path)
    three = _paper("three", "Ferns.")
    if scenario == "already-disputed":
        with pytest.raises(ValueError):
            store.observe_rejected(
                _import(store, _bridge("bridge", ("one", "two", "three")), excluded=1)
            )
        report = _import(store, three)
    else:
        bad = (
            _bridge()
            if scenario == "same-batch"
            else dict(_bridge("bad", ("unknown",)), full_text=None)
        )
        report = _import(store, bad, three, excluded=1)
    with pytest.raises(ValueError):
        store.record_development_contact(report)
    for item in store.family_conflicts():
        if item["kind"] == "family_link":
            store.review_conflict(_decision(item["conflict_digest"]))
    reopened = _open(tmp_path)
    clean = _import(reopened, three)
    with pytest.raises(ValueError, match="family"):
        reopened.freeze(_request(clean, "leak"))
    (dev,) = reopened.freeze(_request(clean, "related", split="dev"))
    assert dev.split == "dev"


@pytest.mark.parametrize("contact_status", ["pending", "confirmed", "false_link"])
@pytest.mark.parametrize("timing", ["initial", "pending", "dismissed"])
def test_reported_bridge_keeps_its_own_exposure_without_its_aliases(
    tmp_path, contact_status, timing
):
    store = _initial_splits(tmp_path)
    original = _paper("three", "Ferns.")
    bridge = _import(store, dict(original, family_aliases=["one", "two"]))
    if timing != "initial":
        with pytest.raises(ValueError):
            store.observe_rejected(bridge)
    if timing == "dismissed":
        (incident,) = store.family_conflicts()
        store.review_conflict(_decision(incident["conflict_digest"]))
    with pytest.raises(ValueError):
        store.record_development_contact(bridge)
    for item in store.family_conflicts():
        key = item["conflict_digest"]
        if item["kind"] == "family_link" and timing != "dismissed":
            store.review_conflict(_decision(key))
        if item["kind"] == "development_contact" and contact_status != "pending":
            store.review_conflict(_decision(key, contact_status))
    reopened = _open(tmp_path)
    clean = _import(reopened, original)
    assert clean.documents[0].source_digest == bridge.documents[0].source_digest
    reopened.verify("one", 1)
    if contact_status == "false_link":
        reopened.verify("two", 1)
    else:
        with pytest.raises(ValueError, match=contact_status):
            reopened.verify("two", 1)
    for doc in (clean, _import(reopened, _paper("renamed", "Ferns."))):
        with pytest.raises(ValueError, match="development contact"):
            reopened.freeze(_request(doc, "leak"))
    (dev,) = reopened.freeze(_request(clean, "three", split="dev"))
    assert dev.members[0].family_key != reopened.verify("one", 1).members[0].family_key


@pytest.mark.parametrize(
    "case",
    [
        "new-alias",
        "frozen-alias",
        "observed",
        "indirect",
        "prior-indirect",
        "chain",
        "reverse",
    ],
)
def test_dismissing_contact_with_one_sealed_family_keeps_the_exposed_document(
    tmp_path, case
):
    store = _open(tmp_path)
    two = _paper("two", "Dunes.")
    three = _paper("three", "Ferns.")
    alias = dict(three, family_aliases=["two"])
    bridge = _bridge("via", ("two", "three"))
    sealed = dict(two, family_aliases=["three"]) if case == "frozen-alias" else two
    (original,) = store.freeze(_request(_import(store, sealed), "sealed"))
    before = _admissions(store)["holdout_pools"]
    if case == "observed":
        store.observe_rejected(_import(store, alias))
    if case == "prior-indirect":
        store.observe_rejected(_import(store, bridge, excluded=1))
    docs = {
        "new-alias": [alias],
        "indirect": [three, bridge, _bridge("branch", ("three", "four"))],
        "reverse": [three, dict(two, family_aliases=["three"])],
        "chain": [
            three,
            _bridge("via", ("two", "mid")),
            _bridge("end", ("three", "mid")),
        ],
    }.get(case, [three])
    report = _import(store, *docs, excluded=sum(not d["qas"] for d in docs))
    with pytest.raises(ValueError):
        store.record_development_contact(report)
    with pytest.raises(ValueError, match="pending"):
        store.verify("sealed", 1)
    for issue in store.family_conflicts():
        assert issue["kind"] == "development_contact"
        store.review_conflict(_decision(issue["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("sealed", 1) == original
    assert _admissions(reopened)["holdout_pools"] == before
    exposures = [three, _paper("renamed", "Ferns.")]
    if case == "indirect":
        exposures.append(_paper("four", "Rocks."))
    for doc in exposures:
        with pytest.raises(ValueError, match="development contact"):
            reopened.freeze(_request(_import(reopened, doc), "leak"))
    (dev,) = reopened.freeze(_request(_import(reopened, three), "dev", split="dev"))
    assert dev.members[0].family_key != original.members[0].family_key


@pytest.mark.parametrize("split", ["dev", "sealed_test"])
@pytest.mark.parametrize("reverse", [False, True])
def test_cross_dataset_overlap_does_not_swallow_a_sibling_contact(
    tmp_path, split, reverse
):
    store = _open(tmp_path)
    shared = (
        "Measured tidal water levels and rainfall totals were recorded for every month."
    )
    table = _table("city", "report", "Qingdao", excerpt=shared)
    store.freeze(_request(_import(store, table), "finance", split=split))
    three = _paper("three", "Ferns.")
    docs = [_paper("one", shared), three]
    if reverse:
        docs.reverse()
    with pytest.raises(ValueError):
        store.record_development_contact(_import(store, *docs))
    reopened = _open(tmp_path)
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(_import(reopened, three), "leak"))
    reopened.freeze(_request(_import(reopened, three), "dev", split="dev"))


def test_independent_contact_in_a_batch_with_another_registered_bridge(tmp_path):
    store = _initial_splits(tmp_path)
    three = _paper("three", "Ferns.")
    alias = dict(three, family_aliases=["two"])
    with pytest.raises(ValueError):
        store.record_development_contact(_import(store, _bridge(), alias, excluded=1))
    for issue in store.family_conflicts():
        store.review_conflict(_decision(issue["conflict_digest"]))
    reopened = _open(tmp_path)
    reopened.verify("one", 1)
    reopened.verify("two", 1)
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(_import(reopened, three), "leak"))


def test_separate_link_observed_while_contact_is_pending_needs_its_own_review(tmp_path):
    store = _open(tmp_path)
    two = _paper("two", "Dunes.")
    three = _paper("three", "Ferns.")
    store.freeze(_request(_import(store, two), "sealed"))
    with pytest.raises(ValueError):
        store.record_development_contact(
            _import(store, dict(three, family_aliases=["two"]))
        )
    (first,) = store.family_conflicts()
    with pytest.raises(ValueError):
        store.observe_rejected(
            _import(store, _bridge("another", ("three", "two")), excluded=1)
        )
    store.review_conflict(_decision(first["conflict_digest"]))
    reopened = _open(tmp_path)
    with pytest.raises(ValueError, match="pending"):
        reopened.verify("sealed", 1)
    with pytest.raises(ValueError):
        reopened.freeze(_request(_import(reopened, three), "early"))
    (pending,) = [
        item for item in reopened.family_conflicts() if item["status"] == "pending"
    ]
    reopened.review_conflict(_decision(pending["conflict_digest"]))
    reopened.verify("sealed", 1)
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(_import(reopened, three), "leak"))


def test_unreported_bridge_does_not_automatically_imply_exposure(tmp_path):
    store = _initial_splits(tmp_path)
    original = _paper("three", "Ferns.")
    bridge = _import(store, dict(original, family_aliases=["one", "two"]))
    with pytest.raises(ValueError):
        store.observe_rejected(bridge)
    (incident,) = store.family_conflicts()
    store.review_conflict(_decision(incident["conflict_digest"]))
    (sealed,) = store.freeze(_request(_import(store, original), "three"))
    assert sealed.split == "sealed_test"


def test_reporting_a_new_exposure_after_a_dismissal_requires_a_new_decision(tmp_path):
    store = _initial_splits(tmp_path)
    report = _import(store, _paper("two", "Dunes."))
    with pytest.raises(ValueError):
        store.record_development_contact(report)
    (first,) = store.family_conflicts()
    store.review_conflict(_decision(first["conflict_digest"]))
    store.verify("two", 1)
    for _ in range(2):
        with pytest.raises(ValueError):
            store.record_development_contact(report)
    assert sorted(item["status"] for item in store.family_conflicts()) == [
        "false_link",
        "pending",
    ]
    with pytest.raises(ValueError, match="overlap pending"):
        _open(tmp_path).verify("two", 1)


def test_same_batch_direct_disputes_are_adjudicated_independently(tmp_path):
    store = _open(tmp_path)
    for key, text, split in (
        ("one", "Tides.", "dev"),
        ("two", "Dunes.", "sealed_test"),
        ("three", "Ferns.", "sealed_test"),
    ):
        store.freeze(_request(_import(store, _paper(key, text)), key, split=split))
    links = _import(
        store,
        _bridge("ab", ("one", "two")),
        _bridge("ac", ("one", "three")),
        _bridge("extension", ("one", "four")),
        excluded=3,
    )
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(links)
    ab, ac = store.family_conflicts()
    assert ab["witness_count"] == ac["witness_count"] == 1
    store.review_conflict(_decision(ab["conflict_digest"]))
    with pytest.raises(ValueError, match="overlap pending"):
        store.verify("one", 1)
    store.review_conflict(_decision(ac["conflict_digest"]))
    for key in ("one", "two", "three"):
        assert store.verify(key, 1).suite_key == key
    with pytest.raises(ValueError, match="development contact"):
        store.freeze(_request(_import(store, _paper("four", "Flora.")), "four"))


def test_custody_history_and_checkpoint_must_be_restored_together(tmp_path):
    paths = PlatformPaths(tmp_path / "source")
    service = PlatformService(paths)
    store = curation_store(service)
    (suite,) = store.freeze(_request(_import(store, _paper("one", "Tides.")), "one"))
    clone = PlatformPaths(tmp_path / "clone")
    shutil.copytree(paths.home, clone.home)
    assert curation_store(PlatformService(clone)).verify("one", 1) == suite
    marker = store.checkpoint.rename(tmp_path / "checkpoint")
    with pytest.raises(ValueError, match="registry"):
        curation_store(service)
    registry = store.path.rename(tmp_path / "registry")
    with pytest.raises(ValueError, match="registry"):
        curation_store(service)
    assert not store.path.exists() and not store.checkpoint.exists()
    registry.replace(store.path)
    marker.replace(store.checkpoint)
    assert curation_store(service).verify("one", 1) == suite


def _interrupt_restore(store, tmp, replacement):
    # Only the isolated synthetic fixture is modified. Retain the complete original.
    backup = store.path.rename(tmp / "original.sqlite3")
    if replacement == "empty":
        shutil.copy2(_open(tmp / "unrelated").path, store.path)
    elif replacement == "stale":
        shutil.copy2(tmp / "older.sqlite3", store.path)
    return backup


@pytest.mark.parametrize("replacement", ["missing", "empty", "stale"])
def test_partial_managed_restore_never_reauthorizes_an_old_plan(
    tmp_path, custodian, replacement
):
    cli, service = custodian
    source, sealed, request, ids = _managed_pair(cli, service, tmp_path)
    cli(*_reviewed(cli, tmp_path, "a", _paper("one", "Tides.")))
    store = curation_store(service)
    shutil.copy2(store.path, tmp_path / "older.sqlite3")
    cli(*_reviewed(cli, tmp_path, "b", _bridge()), status=2)
    (incident,) = cli("suite-conflicts", "--managed")
    review = _review(incident["conflict_digest"], "confirmed")
    decision = cli(*review, "--managed")
    before = _admissions(store)
    _assert_plans_blocked(cli, service, request, ids)

    backup = _interrupt_restore(store, tmp_path, replacement)
    with pytest.raises(ValueError, match="registry"):
        store.family_conflicts()
    if replacement == "missing":
        assert not store.path.exists()
    cli("suite-conflicts", "--managed", status=2)
    cli(*source, "--split", "sealed_test", status=2)
    cli("verify-suite", "c", 1, "--managed", status=2)
    _assert_plans_blocked(cli, service, request, ids)

    backup.replace(store.path)
    assert cli("suite-conflicts", "--managed") == [decision]
    history = cli("verify-suite", "c", 1, "--managed", "--history-only")
    assert history["manifest_digest"] == sealed["manifest_digest"]
    _assert_plans_blocked(cli, service, request, ids)
    assert _admissions(curation_store(service)) == before


@pytest.mark.parametrize("replacement", ["missing", "empty", "stale"])
def test_partial_restore_blocks_new_strict_conclusions_but_keeps_history(
    tmp_path, replacement
):
    paths = PlatformPaths(tmp_path / "home")
    service = PlatformService(paths, automatic_semantic_reviews=False)
    store = curation_store(service)
    shutil.copy2(store.path, tmp_path / "older.sqlite3")
    dev, sealed = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "a", split="dev"),
        _request(_import(store, _paper("two", "Dunes.")), "c"),
    )
    _publish_development(dev, store.formal, service.formal_datasets)
    release = dev.members[0].release_id
    benchmark = service.formal_datasets.resolve_native_benchmark(release)
    spec = _query_spec()
    ids = spec.experiment_ids
    _completed_pair(service, benchmark, spec)
    original = [service.run_history.artifact_reader(key).manifest() for key in ids]

    def check(*, eligible):
        fresh = PlatformService(paths, automatic_semantic_reviews=False)
        strict = compare_persisted_runs_v2(
            fresh, ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
        )
        assert strict.compatible is eligible
        assert strict.may_declare_winner is eligible
        if not eligible:
            assert all(not metric.winner_eligible for metric in strict.metric_decisions)
        history = compare_persisted_runs_v2(fresh, ids, ComparisonTier.TASK_COMPARABLE)
        assert history.compatible and not history.may_declare_winner
        assert [
            fresh.run_history.artifact_reader(key).manifest() for key in ids
        ] == original

    check(eligible=True)
    backup = _interrupt_restore(store, tmp_path, replacement)
    check(eligible=False)
    with pytest.raises(ValueError, match="registry"):
        curation_store(service).family_conflicts()
    check(eligible=False)
    backup.replace(store.path)
    assert curation_store(service).verify("c", 1) == sealed
    check(eligible=True)

    # This backup even contains the correct suite and pool, but predates the decision.
    shutil.copy2(store.path, tmp_path / "older.sqlite3")
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(_import(store, _bridge(), excluded=1))
    (pending,) = store.family_conflicts()
    store.review_conflict(_decision(pending["conflict_digest"], "confirmed"))
    check(eligible=False)
    backup = _interrupt_restore(store, tmp_path, replacement)
    check(eligible=False)
    backup.replace(store.path)
    check(eligible=False)
