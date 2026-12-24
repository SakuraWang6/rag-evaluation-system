"""Exercise provenance across custodian sessions and independent imports."""

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from rag_eval.api import create_app
from rag_eval.cli import main
from rag_eval.contracts.canonical import canonical_json
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.families import FamilyEvidence
from rag_eval.datasets.public_import import import_public_dataset
from rag_eval.datasets.suites import BenchmarkSuiteStore, _digest
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths

from tests.rag_eval_platform.test_managed_execution import SECRET, _headers
from tests.rag_eval_platform.test_public_import import _metadata
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table


def _open(home, *, formal=None):
    return BenchmarkSuiteStore(PlatformService(PlatformPaths(home)), formal=formal)


def _registry(store):
    with closing(sqlite3.connect(store.path)) as db:
        return tuple(db.iterdump())


def _publication_state(store, *, observing=None):
    """Only the verified identity evidence may survive a failed admission."""
    with closing(sqlite3.connect(store.path)) as db:
        rows = set(db.execute("SELECT * FROM observed_links"))
    if observing is not None:
        rows.update(
            (
                FamilyEvidence.from_document(observing.metadata, doc).grouping_digest,
                observing.digest,
            )
            for doc in (*observing.documents, *observing.excluded_sources)
        )
    return _admissions(store), rows, store.family_conflicts()


def _admissions(store):
    with closing(sqlite3.connect(store.path)) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in _ADMISSION_TABLES
        }


def _bridge(name="bridge", aliases=("one", "two")):
    return dict(_paper(name, f"Excluded {name}."), qas=[], family_aliases=list(aliases))


def test_cli_reopens_and_reimports_a_bridge_without_losing_its_aliases(
    tmp_path, capsys
):
    home = tmp_path / "home"

    def run(*args, expected=0):
        code = main(["--home", str(home), *map(str, args)])
        streams = capsys.readouterr()
        assert code == expected, streams.err
        if expected:
            assert streams.err and not streams.out
        else:
            return json.loads(streams.out)

    def review(key, split, *papers):
        data, meta = tmp_path / f"{key}.json", tmp_path / f"{key}.meta"
        data.write_bytes(json.dumps(papers).encode())
        meta.write_text(_metadata(data.read_bytes()).model_dump_json())
        args = ["import-public", data, "--metadata", meta, "--suite-key", key]
        preview = run(*args, "--review-output", tmp_path / f"{key}.review")
        if key == "second":
            assert preview["exclusion_counts"] == {"missing_questions": 1}
        return [*args, "--review-digest", preview["import_digest"], "--split", split]

    first = run(*review("first", "dev", _paper("one", "Tides.")))
    second_args = review("second", "dev", _paper("three", "Ferns."), _bridge())
    second = run(*second_args)
    assert run(*second_args) == second

    service = PlatformService(PlatformPaths(home))
    store = curation_store(service)
    before = _admissions(store)
    run(*review("third", "sealed_test", _paper("two", "Dunes.")), expected=2)
    assert _admissions(store) == before
    assert not store.family_conflicts()
    run("verify-suite", "third", 1, expected=2)
    for receipt in (first, second):
        (suite,) = receipt["suites"]
        assert run("verify-suite", suite["suite_key"], 1) == suite

    clean = run(*review("clean", "sealed_test", _paper("four", "Coral.")))
    assert run("verify-suite", "clean", 1) == clean["suites"][0]
    assert len(service.formal_datasets.releases.list()) == 2


@pytest.mark.parametrize(
    "split,opposite", [("dev", "sealed_test"), ("sealed_test", "dev")]
)
@pytest.mark.parametrize("bridge_first", [False, True])
def test_alias_chain_survives_import_order_and_reopening(
    tmp_path, split, opposite, bridge_first
):
    store = _open(tmp_path)
    start = _request(_import(store, _paper("one", "Tides.")), "start", split=split)
    link = _request(
        _import(store, _paper("three", "Ferns."), _bridge(), excluded=1),
        "link",
        split=split,
    )
    for request in (link, start) if bridge_first else (start, link):
        _open(tmp_path).freeze(request)

    middle = _import(
        store,
        _bridge("another", ("two", "final")),
        _paper("four", "Air."),
        excluded=1,
    )
    _open(tmp_path).freeze(_request(middle, "middle", split=split))
    final = _import(store, _paper("final", "Dunes."))
    expected = _publication_state(store, observing=final)
    with pytest.raises(ValueError):
        _open(tmp_path).freeze(_request(final, "leak", split=opposite))
    assert _publication_state(store) == expected
    (same,) = _open(tmp_path).freeze(_request(final, "same", split=split))
    original = store.verify("start", 1)
    assert same.members[0].family_key == original.members[0].family_key
    assert same.pool_key == original.pool_key
    for key in ("link", "middle", "same"):
        assert store.verify(key, 1).split == split


@pytest.mark.parametrize("damaged", [True, False])
def test_ambiguous_or_incomplete_bridge_cannot_register_other_members(
    tmp_path, damaged
):
    store = _open(tmp_path)
    first = _import(store, _paper("one", "Tides."))
    other = _import(store, _paper("two", "Dunes."))
    dev, sealed = store.freeze(
        _request(first, "dev", split="dev"), _request(other, "sealed")
    )
    bridge = _bridge()
    if damaged:
        bridge["full_text"] = None
    conflict = _import(store, bridge, _paper("three", "Ferns."), excluded=1)
    clean = _import(store, _paper("four", "Coral."))
    before = _admissions(store)
    with pytest.raises(ValueError, match="ambiguous"):
        store.freeze(_request(clean, "clean"), _request(conflict, "conflict"))
    assert _admissions(store) == before
    (incident,) = _open(tmp_path).family_conflicts()
    assert incident["status"] == "pending"
    assert incident["family_count"] == 2 and incident["witness_count"] == 1
    assert incident["import_digests"] == [conflict.digest]
    for suite in (dev, sealed):
        with pytest.raises(ValueError, match="overlap pending"):
            _open(tmp_path).verify(suite.suite_key, 1)
        with pytest.raises(ValueError, match="overlap pending"):
            _membership(_open(tmp_path), suite.members[0])
    with pytest.raises(ValueError):
        _open(tmp_path).freeze(_request(other, "renamed"))
    assert _admissions(store) == before
    assert _open(tmp_path).family_conflicts() == [incident]
    (independent,) = _open(tmp_path).freeze(_request(clean, "clean"))
    assert _open(tmp_path).verify("clean", 1) == independent


def test_partition_only_counts_untouched_families_after_an_excluded_bridge(tmp_path):
    store = _open(tmp_path)
    first = _import(store, _paper("one", "Tides."))
    middle = _import(store, _paper("three", "Ferns."), _bridge(), excluded=1)
    store.freeze(_request(first, "a", split="dev"))
    store.freeze(_request(middle, "b", split="dev"))
    linked = [_paper("two", "Dunes."), _paper("three", "Ferns.")]
    options = {
        "suite_key": "study",
        "revision": 1,
        "domain": "qasper",
        "holdout_families": 1,
    }
    with pytest.raises(ValueError):
        _open(tmp_path).partition(_import(store, *linked), **options)

    mixed = _import(store, *linked, _paper("four", "Coral."))
    dev, sealed = store.freeze(*_open(tmp_path).partition(mixed, **options))
    assert {m.source_id for m in dev.members} == {"two", "three"}
    assert [m.source_id for m in sealed.members] == ["four"]


def _membership(store, member):
    return store.release_split(
        member.release_id, member.release_digest, member.source_digest
    )


@pytest.mark.parametrize("excluded", [True, False])
def test_unselected_source_can_bridge_future_imports(tmp_path, excluded):
    store = _open(tmp_path)
    bridge = (
        _bridge()
        if excluded
        else dict(_paper("bridge", "Air."), family_aliases=["one", "two"])
    )
    result = _import(store, _paper("three", "Ferns."), bridge, excluded=int(excluded))
    selected = next(
        i for i, doc in enumerate(result.documents) if doc.source_id == "three"
    )
    (pinned,) = store.freeze(_request(result, "bridge", selected, split="dev"))
    assert [m.source_id for m in pinned.members] == ["three"]
    reopened = _open(tmp_path)
    assert reopened.verify("bridge", 1, pinned.manifest_digest) == pinned
    assert _membership(reopened, pinned.members[0]) == "dev"
    one = _import(reopened, _paper("one", "Tides."))
    two = _import(reopened, _paper("two", "Dunes."))
    reopened.freeze(_request(one, "first", split="dev"))
    expected = _publication_state(reopened, observing=two)
    with pytest.raises(ValueError):
        _open(tmp_path).freeze(_request(two, "last"))
    assert _publication_state(reopened) == expected


_ADMISSION_TABLES = (
    "holdout_pools",
    "document_families",
    "family_evidence",
    "development_contacts",
    "benchmark_suites",
    "suite_members",
)
_REGISTRY_TABLES = (
    *_ADMISSION_TABLES,
    "family_conflicts",
    "family_reviews",
    "observed_links",
    "quoted_contacts",
)


@pytest.mark.parametrize(
    "corruption",
    [
        "PRAGMA user_version=0",
        "PRAGMA user_version=1",
        "PRAGMA user_version=2",
        "PRAGMA user_version=3",
        "PRAGMA user_version=4",
        "DROP TABLE registry_checkpoint",
        "PRAGMA user_version=99",
        *(f"DROP TABLE {table}" for table in _REGISTRY_TABLES),
    ],
)
def test_incompatible_registry_is_neither_opened_nor_modified(tmp_path, corruption):
    store = _open(tmp_path)
    one = _import(store, _paper("one", "Tides."))
    store.freeze(_request(one, "first"))
    with closing(sqlite3.connect(store.path)) as db, db:
        assert db.execute("PRAGMA user_version").fetchone() == (5,)
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='suite_links'"
        ).fetchone()
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(corruption)
    before = store.path.read_bytes()
    with pytest.raises(ValueError):
        _open(tmp_path)
    assert store.path.read_bytes() == before


def _merge_registry(store, other):
    """Combine authentic rows to simulate registrations made in isolation."""
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("ATTACH DATABASE ? AS isolated", (str(other.path),))
        for table in _REGISTRY_TABLES:
            db.execute(f"INSERT INTO main.{table} SELECT * FROM isolated.{table}")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_independent_registrations_conflicting_via_a_bridge_block_both_ends(tmp_path):
    home = tmp_path / "left"
    store = _open(home)
    link = _open(tmp_path / "link", formal=store.formal)
    isolated = _open(tmp_path / "right", formal=store.formal)
    first = _import(store, _paper("one", "Tides."))
    middle = _import(store, _paper("three", "Ferns."), _bridge(), excluded=1)
    last = _import(store, _paper("two", "Dunes."))
    (left,) = store.freeze(_request(first, "a", split="dev"))
    (bridge,) = link.freeze(_request(middle, "b", split="dev"))
    (right,) = isolated.freeze(_request(last, "c"))
    _merge_registry(store, isolated)
    assert _open(home).verify("a", 1) == left
    assert _open(home).verify("c", 1) == right
    assert link.verify("b", 1) == bridge
    _merge_registry(store, link)
    before = _registry(store)
    for endpoint in (left, right):
        with pytest.raises(ValueError):
            _open(home).verify(endpoint.suite_key, 1)
        with pytest.raises(ValueError):
            _membership(_open(home), endpoint.members[0])
    assert _registry(store) == before


@pytest.mark.parametrize(
    "source, wrong, valid",
    [
        ("qasper", "tatqa", "qasper"),
        ("tatqa", "qasper", "tatqa"),
        ("qasper", "finance", "papers"),
        ("tatqa", "science", "finance"),
        ("qasper", "unmapped", "science"),
    ],
)
def test_reserved_domain_requires_the_corresponding_source(
    tmp_path, source, wrong, valid
):
    store = _open(tmp_path)
    if source == "qasper":
        record = _paper("one", "Tides.")
    else:
        record = _table("boats", "acme", "Dover")
    imported = _import(store, record)
    request = _request(imported, "sample")
    expected = _publication_state(store, observing=imported)
    with pytest.raises(ValueError):
        store.freeze(request.model_copy(update={"domain": wrong}))
    assert _publication_state(store) == expected
    (admitted,) = store.freeze(request.model_copy(update={"domain": valid}))
    assert _open(tmp_path).verify("sample", 1, admitted.manifest_digest).domain == valid


@pytest.mark.parametrize(
    "source, domain", [("qasper", "science"), ("tatqa", "finance")]
)
def test_suite_resolution_proves_source_and_counts_only_independent_families(
    tmp_path, source, domain
):
    service = PlatformService(PlatformPaths(tmp_path))
    store = curation_store(service)
    if source == "qasper":
        records = [
            _paper("one", "Tides."),
            dict(_paper("two", "Dunes."), family_aliases=["one"]),
            _paper("three", "Ferns."),
        ]
    else:
        records = [
            _table("boats", "acme", "Derby"),
            _table("trains", "acme", "London"),
            _table("buses", "delta", "Bath"),
        ]
    imported = _import(store, *records)
    request = _request(imported, "sample").model_copy(update={"domain": domain})
    (suite,) = store.freeze(request)
    assert suite.schema_version == "benchmark-suite/2"
    assert suite.source_dataset == source
    assert suite.synthetic_source is True
    body = json.dumps(
        {
            "suite_key": suite.suite_key,
            "revision": suite.revision,
            "manifest_digest": suite.manifest_digest,
        }
    ).encode()
    app = create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=SECRET
    )
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/suites/resolve",
            content=body,
            headers=_headers("resolve-suite", body),
        )
    assert response.status_code == 200
    resolved = response.json()
    assert resolved["domain"] == domain
    assert resolved.get("source_dataset") == imported.metadata.dataset
    assert resolved.get("synthetic_source") is True
    assert len(resolved["members"]) == 2
    assert len({member["family_key"] for member in resolved["members"]}) == 2
    assert all("source_id" not in member for member in resolved["members"])
    assert not service.run_records.list() and not service.jobs.list()


@pytest.mark.parametrize(
    "damage", ["missing-binding", "missing-ledger", "changed-alias", "rehashed-ledger"]
)
def test_indirect_history_must_match_the_pinned_ledgers(tmp_path, damage):
    store = _open(tmp_path)
    first = _import(store, _paper("one", "Tides."))
    (endpoint,) = store.freeze(_request(first, "a", split="dev"))
    mid = dict(_paper("mid", "Sunflowers."), family_aliases=["one", "two"])
    if damage == "missing-binding":
        imported = _import(store, mid)
    else:
        imported = _import(
            store, _paper("three", "Ferns."), dict(mid, qas=[]), excluded=1
        )
    (middle,) = store.freeze(_request(imported, "b", split="dev"))
    assert store.verify("a", 1) == endpoint
    assert _membership(store, endpoint.members[0]) == "dev"
    last = _import(store, _paper("two", "Dunes."))
    if damage == "missing-binding":
        evidence = FamilyEvidence.from_document(
            imported.metadata, imported.documents[0]
        )
        assert evidence.grouping_digest == middle.members[0].grouping_digest
        assert middle.members[0].family_key == endpoint.members[0].family_key
        with closing(sqlite3.connect(store.path)) as db, db:
            # Keep the original family row and its first binding intact.
            assert db.execute(
                "SELECT grouping_digest FROM document_families"
            ).fetchone() == (endpoint.members[0].grouping_digest,)
            deleted = db.execute(
                "DELETE FROM family_evidence WHERE grouping_digest=?",
                (evidence.grouping_digest,),
            )
            assert deleted.rowcount == 1
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    else:
        ledger = (
            store.formal.releases.root / "public-imports" / f"{imported.digest}.json"
        )
        if damage == "missing-ledger":
            ledger.unlink()
        else:
            payload = json.loads(ledger.read_bytes())
            payload["excluded_sources"][0]["aliases"] = []
            if damage == "rehashed-ledger":
                del payload["digest"]
                payload["digest"] = _digest(payload)
                assert payload["digest"] != imported.digest
            ledger.write_text(json.dumps(payload))
    before = _registry(store)
    failure = (
        (ValueError, FileNotFoundError) if damage == "missing-ledger" else ValueError
    )
    with pytest.raises(failure):
        _open(tmp_path).verify("a", 1)
    with pytest.raises(failure):
        _membership(_open(tmp_path), endpoint.members[0])
    with pytest.raises(failure):
        _open(tmp_path).freeze(_request(last, "c"))
    assert _registry(store) == before


@pytest.mark.parametrize("relabel_member", [False, True])
def test_substituting_an_authentic_ledger_cannot_drop_a_pinned_bridge(
    tmp_path, relabel_member
):
    store = _open(tmp_path)
    first = _import(store, _paper("one", "Tides."))
    (left,) = store.freeze(_request(first, "a", split="dev"))
    selected = _paper("three", "Ferns.")
    original = _import(store, selected, _bridge(), excluded=1)
    (bridge,) = store.freeze(_request(original, "b", split="dev"))
    replacement = _import(store, selected)
    last = _import(store, _paper("two", "Dunes."))

    # Retain the original Release and valid SQL keys, but substitute a complete,
    # separately approved import that happens to omit the excluded source.
    payload = bridge.payload()
    payload["import_digests"] = [replacement.digest]
    payload["source_checksums"] = [replacement.metadata.source_sha256]
    if relabel_member:
        payload["members"][0]["import_digest"] = replacement.digest
    altered = _digest(payload)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute(
            "UPDATE benchmark_suites SET manifest=?,manifest_digest=? "
            "WHERE manifest_digest=?",
            (canonical_json(payload).encode(), altered, bridge.manifest_digest),
        )
        db.execute(
            "UPDATE suite_members SET manifest_digest=? WHERE manifest_digest=?",
            (altered, bridge.manifest_digest),
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    before = _registry(store)
    with pytest.raises(ValueError):
        _open(tmp_path).verify("a", 1)
    with pytest.raises(ValueError):
        _membership(_open(tmp_path), left.members[0])
    with pytest.raises(ValueError):
        _open(tmp_path).freeze(_request(last, "c"))
    assert _registry(store) == before


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
def test_single_record_cannot_be_published_as_both_sources(tmp_path, dataset):
    store = _open(tmp_path)
    table = _table("tableA", "Report1", "Odessa")
    dual = {**_paper("one", "Tides."), **table}
    source = json.dumps([dual]).encode()
    with pytest.raises(ValueError, match="ambiguous public dataset identity"):
        import_public_dataset(
            store.formal, source=source, metadata=_metadata(source, dataset)
        )


def test_material_kind_is_pinned_and_cannot_change_between_batches(tmp_path):
    store = _open(tmp_path)
    paper = _paper("one", "Tides.")
    source = json.dumps([paper]).encode()
    metadata = _metadata(source, synthetic=False)
    assert metadata.model_dump()["synthetic"] is False
    original = import_public_dataset(store.formal, source=source, metadata=metadata)
    relabeled = import_public_dataset(
        store.formal,
        source=source,
        metadata=metadata.model_copy(update={"synthetic": True}),
    )
    assert original.digest != relabeled.digest
    (frozen,) = store.freeze(_request(original, "real"))
    assert frozen.synthetic_source is False
    assert frozen.source_dataset == "qasper"
    before = _registry(store)
    with pytest.raises(ValueError):
        store.freeze(_request(relabeled, "rehearsal"))
    assert _registry(store) == before
    other = _import(store, _paper("two", "Dunes."))
    expected = _publication_state(store, observing=other)
    with pytest.raises(ValueError):
        store.freeze(
            _request(other, "mixed").model_copy(update={"imports": (original, other)})
        )
    assert _publication_state(store) == expected
    assert store.verify("real", 1) == frozen


def _repack(store, *records, synthetic):
    source = json.dumps(records, sort_keys=True, indent=2).encode()
    return import_public_dataset(
        store.formal,
        source=source,
        metadata=_metadata(source, synthetic=synthetic),
    )


@pytest.mark.parametrize("layout", ["indent", "reorder", "partial"])
def test_repacked_families_keep_the_original_material_kind_and_pool(tmp_path, layout):
    store = _open(tmp_path)
    paper = _paper("one", "Tides.")
    other = _paper("two", "Dunes.")
    original = _import(store, paper, other)
    (sealed,) = store.freeze(_request(original, "sealed"))
    records = {
        "indent": (paper, other),
        "reorder": (other, paper),
        "partial": (_paper("new", "Lilies."), paper),
    }[layout]
    reopened = _open(tmp_path)
    relabeled = _repack(reopened, *records, synthetic=False)
    assert relabeled.metadata.source_sha256 != original.metadata.source_sha256
    before = _registry(reopened)
    with pytest.raises(ValueError):
        reopened.freeze(_request(relabeled, "relabeled"))
    assert _registry(reopened) == before
    assert reopened.verify("sealed", 1) == sealed

    same = _repack(reopened, *records, synthetic=True)
    assert same.metadata.source_sha256 == relabeled.metadata.source_sha256
    (accepted,) = reopened.freeze(_request(same, "repacked"))
    assert accepted.pool_key == sealed.pool_key
    assert accepted.synthetic_source is True
    prior = {member.source_id: member.family_key for member in sealed.members}
    for member in accepted.members:
        if member.source_id in prior:
            assert member.family_key == prior[member.source_id]
    assert _open(tmp_path).verify("repacked", 1) == accepted


@pytest.mark.parametrize("excluded", [False, True])
def test_contact_without_a_suite_pins_material_kind_before_repack(tmp_path, excluded):
    store = _open(tmp_path)
    paper = _paper("one", "Tides.")
    original = _import(
        store, dict(paper, qas=[]) if excluded else paper, excluded=int(excluded)
    )
    store.record_development_contact(original)
    reopened = _open(tmp_path)
    relabeled = _repack(reopened, paper, synthetic=False)
    before = _registry(reopened)
    with pytest.raises(ValueError):
        reopened.record_development_contact(relabeled)
    with pytest.raises(ValueError):
        reopened.freeze(_request(relabeled, "relabeled", split="dev"))
    assert _registry(reopened) == before

    same = _repack(reopened, paper, synthetic=True)
    with pytest.raises(ValueError):
        reopened.freeze(_request(same, "sealed"))
    assert _registry(reopened) == before
    (accepted,) = reopened.freeze(_request(same, "dev", split="dev"))
    assert accepted.synthetic_source is True
    assert _open(tmp_path).verify("dev", 1) == accepted


def test_unselected_sources_pin_material_kind_without_reserving_a_pool(tmp_path):
    store = _open(tmp_path)
    original = _import(store, _paper("three", "Ferns."), _bridge(), excluded=1)
    (first,) = store.freeze(_request(original, "dev", split="dev"))
    reopened = _open(tmp_path)
    paper = _paper("two", "Dunes.")
    before = _registry(reopened)
    with pytest.raises(ValueError):
        reopened.freeze(_request(_repack(reopened, paper, synthetic=False), "wrong"))
    assert _registry(reopened) == before
    (accepted,) = reopened.freeze(
        _request(_repack(reopened, paper, synthetic=True), "held")
    )
    assert accepted.pool_key and accepted.synthetic_source is True
    assert accepted.members[0].family_key != first.members[0].family_key
    assert _open(tmp_path).verify("dev", 1) == first
