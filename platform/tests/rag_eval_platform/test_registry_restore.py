"""Published plans and development copies constrain a custody restore."""

import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest

from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.run import ComparisonTier
from rag_eval.datasets.curation import _publish_development, curation_store
from rag_eval.managed.bindings import Publication
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_managed_planning
from tests.rag_eval_platform.test_comparison_eligibility import (
    _completed_pair,
    _query_spec,
)
from tests.rag_eval_platform.test_family_conflicts import _decision, _review
from tests.rag_eval_platform.test_family_isolation import (
    _assert_plans_blocked,
    _managed_pair,
    _reviewed,
)
from tests.rag_eval_platform.test_suite_history import _admissions, _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request

custodian = test_managed_planning.custodian


def _backup(store, tmp_path):
    backup = tmp_path / "before"
    backup.mkdir()
    for path in (store.path, store.checkpoint):
        shutil.copy2(path, backup / path.name)
    return backup


@contextmanager
def _replace_registry(store, backup):
    for path in (store.path, store.checkpoint):
        path.rename(backup.parent / path.name)
        shutil.copy2(backup / path.name, path)
    try:
        yield
    finally:
        for path in (store.path, store.checkpoint):
            assert path.read_bytes() == (backup / path.name).read_bytes()
            (backup.parent / path.name).replace(path)


@pytest.mark.parametrize("replacement", ["empty", "older", "wrong-manifest"])
def test_matched_registry_pair_must_cover_existing_plan_batches(
    custodian, tmp_path, replacement
):
    cli, service = custodian
    if replacement == "older":
        cli(
            *_reviewed(cli, tmp_path, "other", _paper("one", "Tides.")),
            "--split",
            "sealed_test",
        )
    earlier = curation_store(service)
    if replacement == "wrong-manifest":
        earlier = _open(tmp_path / "foreign")
        earlier.freeze(_request(_import(earlier, _paper("other", "Ferns.")), "c"))
    backup = _backup(earlier, tmp_path)

    args, sealed, request, ids = _managed_pair(cli, service, tmp_path)
    store = curation_store(service)
    cli(*args, "--record-development-contact", status=2)
    (contact,) = cli("suite-conflicts", "--managed")
    decision = cli(*_review(contact["conflict_digest"], "confirmed"), "--managed")
    original = _admissions(store)
    _assert_plans_blocked(cli, service, request, ids)

    # Both restored SQLite files agree. The retained plan marker still
    # proves the home had another suite when those plans were published.
    with _replace_registry(store, backup):
        with pytest.raises(ValueError, match="registry"):
            store.family_conflicts()
        cli("suite-conflicts", "--managed", status=2)
        cli(*args, "--split", "sealed_test", status=2)
        _assert_plans_blocked(cli, service, request, ids)

    assert cli("suite-conflicts", "--managed") == [decision]
    assert store.history("c", 1)["manifest_digest"] == sealed["manifest_digest"]
    _assert_plans_blocked(cli, service, request, ids)
    assert _admissions(store) == original


def test_only_complete_publications_pin_history_and_no_matrix_is_cached(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    _, sealed, _, _ = _managed_pair(cli, service, tmp_path)
    store = curation_store(service)
    directory = service.paths.home / "managed" / "plan-batches"
    (marker,) = directory.glob("*.json")
    temporary = directory / f".{marker.name}.unpublished.tmp"
    temporary.write_bytes(marker.read_bytes())
    temporary.replace(marker)
    temporary.write_bytes(b'{"batch":')
    reads = []
    read = Path.read_bytes

    def record(path):
        if path.parent == directory:
            reads.append(path)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", record)
    monkeypatch.setattr(
        Publication,
        "model_validate_json",
        lambda *_: pytest.fail("registry check must not rebuild plan matrices"),
    )
    for _ in range(3):
        assert store.history("c", 1)["manifest_digest"] == sealed["manifest_digest"]
    assert reads == [marker]

    # A live store sees both a newly published marker and replacement
    # under the same name. Neither case can reuse the positive answer.
    replacement = directory / ("a" * 64 + ".json")
    temporary.replace(replacement)
    with pytest.raises(ValueError, match="registry"):
        store.family_conflicts()
    replacement.replace(temporary)
    assert store.family_conflicts() == []
    temporary.replace(marker)
    with pytest.raises(ValueError, match="registry"):
        store.family_conflicts()


@pytest.mark.parametrize("replacement", ["empty", "older", "wrong-split"])
def test_matched_registry_pair_must_cover_published_development(tmp_path, replacement):
    paths = PlatformPaths(tmp_path / "home")
    service = PlatformService(paths, automatic_semantic_reviews=False)
    store = curation_store(service)
    paper = _paper("one", "Tides.")
    earlier = store
    if replacement == "older":
        other = _import(store, _paper("other", "Ferns."))
        (first,) = store.freeze(_request(other, "first", split="dev"))
        _publish_development(first, store.formal, service.formal_datasets)
    elif replacement == "wrong-split":
        earlier = _open(tmp_path / "foreign")
        (wrong,) = earlier.freeze(_request(_import(earlier, paper), "a"))
    backup = _backup(earlier, tmp_path)

    request = _request(_import(store, paper), "a", split="dev")
    dev, sealed = store.freeze(
        request, _request(_import(store, _paper("two", "Dunes.")), "c")
    )
    _publish_development(dev, store.formal, service.formal_datasets)
    if replacement == "wrong-split":
        assert wrong.members[0].release_digest == dev.members[0].release_digest
    benchmark = service.formal_datasets.resolve_native_benchmark(
        dev.members[0].release_id
    )
    spec = _query_spec()
    ids = spec.experiment_ids
    _completed_pair(service, benchmark, spec)

    def check(eligible):
        fresh = PlatformService(paths, automatic_semantic_reviews=False)
        result = compare_persisted_runs_v2(
            fresh, ids, ComparisonTier.STRICT_CONTROLLED, spec=spec
        )
        assert result.compatible is result.may_declare_winner is eligible
        historical = compare_persisted_runs_v2(
            fresh, ids, ComparisonTier.TASK_COMPARABLE
        )
        assert historical.compatible and not historical.may_declare_winner

    check(True)
    with pytest.raises(ValueError, match="overlap"):
        store.observe_rejected(_import(store, _bridge(), excluded=1))
    (pending,) = store.family_conflicts()
    decision = store.review_conflict(_decision(pending["conflict_digest"], "confirmed"))
    original = _admissions(store)
    check(False)
    with _replace_registry(store, backup):
        check(False)
        with pytest.raises(ValueError, match="registry"):
            curation_store(service)
        with pytest.raises(ValueError, match="registry"):
            store.freeze(request)
        check(False)
    assert store.family_conflicts() == [decision]
    assert store.history("c", 1)["manifest_digest"] == sealed.manifest_digest
    assert _admissions(store) == original
    check(False)


def test_development_pin_requires_matching_content_in_both_catalogs(tmp_path):
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    store = curation_store(service)
    draft = _import(store, _paper("one", "Tides."))
    other = _import(store, _paper("two", "Dunes."))
    key = draft.documents[0].release_id
    unrelated = store.formal.releases.get(other.documents[0].release_id)
    # Simulate a same-name entry with a different, independently valid digest.
    catalog = service.formal_datasets.releases
    catalog.put(unrelated.model_copy(update={"release_id": key}))
    assert catalog.get(key).release_digest != draft.documents[0].release_digest
    assert store.family_conflicts() == []
    actual = store.formal.releases.root / f"{key}.json"
    replacement = catalog.root / ".publishing.tmp"
    shutil.copy2(actual, replacement)
    assert store.family_conflicts() == []
    replacement.replace(catalog.root / actual.name)
    with pytest.raises(ValueError, match="registry"):
        store.family_conflicts()
