"""T02. Group before partition, keep quota ancestry and verify frozen bytes."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from rag_eval.datasets.public_import import (
    PublicImportResult,
    PublicSourceMetadata,
    import_public_dataset,
)
from rag_eval.datasets.suites import BenchmarkSuiteStore, SuiteRequest
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


@pytest.fixture
def store(tmp_path: Path) -> BenchmarkSuiteStore:
    return BenchmarkSuiteStore(PlatformService(PlatformPaths(tmp_path)))


def _paper(paper_id: str, text: str, title: str | None = None) -> dict:
    return {
        "id": paper_id,
        "title": title or paper_id,
        "abstract": text,
        "qas": [
            {
                "question_id": "topic",
                "question": "What did the study investigate?",
                "answers": [
                    {"answer": {"extractive_spans": [text], "evidence": [text]}}
                ],
            }
        ],
    }


def _table(
    table_id: str, report: str | None, value: str, excerpt: str | None = None
) -> dict:
    return {
        "report_id": report,
        "table": {
            "uid": table_id,
            "table": [["Product", "Location"], [table_id, value]],
        },
        "paragraphs": [{"order": 1, "text": excerpt}] if excerpt else [],
        "questions": [
            {
                "uid": "location",
                "question": "Which location produces the product?",
                "answer_type": "span",
                "answer": [value],
                "answer_from": "table",
                "scale": "",
                "table_cells": [[1, 1]],
                "rel_paragraphs": [],
            }
        ],
    }


def _import(
    store: BenchmarkSuiteStore, *docs: dict, split: str = "train", excluded: int = 0
) -> PublicImportResult:
    source = json.dumps(docs).encode()
    result = import_public_dataset(
        store.formal,
        source=source,
        metadata=PublicSourceMetadata(
            dataset="tatqa" if "table" in docs[0] else "qasper",
            revision="fixture-1",
            source_sha256=hashlib.sha256(source).hexdigest(),
            license="synthetic",
            synthetic=True,
            distribution_terms="redistributable",
            source_split=split,
            annotations_available=True,
            reviewer="fixture-custodian",
        ),
    )
    assert len(result.documents) == len(docs) - excluded, result.exclusions
    return result


def _request(
    result: PublicImportResult,
    key: str,
    *positions: int,
    split: str = "sealed_test",
    revision: int = 1,
    pool: str | None = None,
) -> SuiteRequest:
    return SuiteRequest(
        imports=(result,),
        suite_key=key,
        revision=revision,
        domain=result.metadata.dataset,
        split=split,
        pool_key=pool,
        release_ids=tuple(result.documents[i].release_id for i in positions) or None,
    )


def _assert_no_publication(
    store: BenchmarkSuiteStore, *, observed_links: int, reported: bool = False
) -> None:
    with closing(sqlite3.connect(store.path)) as db:
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            counts = {"observed_links": observed_links, "registry_checkpoint": 1}
            if reported:
                counts.update(
                    document_families=1,
                    development_contacts=1,
                    family_evidence=observed_links,
                )
            expected = counts.get(table, 0)
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (expected,)


_EXCERPT = (
    "A severe storm interrupted manufacturing in the eastern region late in March."
)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (_table("boats", "acme", "Dover"), _table("hats", "acme", "London")),
        (
            _table("boots", "north", "Paris", _EXCERPT),
            _table("tools", "south", "York", _EXCERPT),
        ),
        (
            _paper("2301.1234v1", "River gauges."),
            _paper("2301.1234v2", "River monitoring."),
        ),
        (
            _paper("one", "Tides.", "The coast"),
            _paper("two", "Dunes.", " THE   Coast! "),
        ),
        (_paper("one", "Coral ecology."), _paper("two", "CORAL ecology!")),
        (
            _paper(
                "old",
                "Radar observations in May revealed that four groups moved north over the lake at dawn.",
            ),
            _paper(
                "new",
                "Radar observations in May revealed that five groups moved north over the lake at dawn.",
            ),
        ),
        (
            _paper("p1", "Water quality."),
            dict(_paper("p2", "Air quality."), family_aliases=["p1"]),
        ),
    ],
    ids=[
        "same-report",
        "shared-excerpt",
        "revision",
        "title",
        "content",
        "near-duplicate",
        "alias",
    ],
)
def test_family_overlap_aborts_entire_batch(
    store: BenchmarkSuiteStore, left: dict, right: dict
) -> None:
    result = _import(store, left, right)
    with pytest.raises(ValueError, match="family"):
        store.freeze(
            _request(result, "private", 0), _request(result, "public", 1, split="dev")
        )
    _assert_no_publication(store, observed_links=2)


@pytest.mark.parametrize("report", [None, "unknown", "context-id"])
def test_context_only_financial_material_is_not_an_independent_report(
    store: BenchmarkSuiteStore, report: str | None
) -> None:
    result = _import(store, _table("context-id", report, "Leeds"))
    (review,) = result.needs_review
    assert review.source_id == "context-id"
    assert review.reason == "unknown_document_family"
    with pytest.raises(ValueError, match="context-level"):
        store.freeze(_request(result, "test"))
    _assert_no_publication(store, observed_links=1)


def test_partition_respects_development_history_and_counts_losses(
    store: BenchmarkSuiteStore,
) -> None:
    touched = _import(store, _table("ore", "atlas", "Durham"))
    store.record_development_contact(touched)
    result = _import(
        store,
        _table("pens", "atlas", "Boston"),
        _table("cars", "bell", "Chicago"),
        _table("beds", "bell", "Memphis"),
    )
    with pytest.raises(ValueError, match="development contact"):
        store.freeze(_request(result, "leak"))
    with pytest.raises(ValueError, match="independent"):
        store.partition(
            result, suite_key="x", revision=1, domain="finance", holdout_families=2
        )
    requests = store.partition(
        result,
        suite_key="study",
        revision=1,
        domain="finance",
        holdout_families=1,
    )
    dev, sealed = store.freeze(*requests)
    assert dev.members[0].source_id == "pens"
    assert dev.pool_key is None and dev.policy_digest is None
    assert sealed.suite_key == "study-internal-holdout"
    assert sealed.provenance == "internal_holdout"
    assert sealed.pool_key and sealed.policy_digest
    assert len(sealed.members) == 1 and sealed.members[0].source_id in {"cars", "beds"}
    assert sealed.coverage.cell_cases == 1
    assert sealed.pre_partition.documents == sealed.pre_partition.cases == 3
    assert sealed.post_partition.documents == sealed.post_partition.cases == 1
    assert sealed.exclusion_counts == {"duplicate_family": 1}
    assert sealed.exclusions[0].source_id != sealed.members[0].source_id
    assert store.freeze(*requests) == (dev, sealed)
    assert store.verify(sealed.suite_key, 1) == sealed
    with pytest.raises(ValueError, match="family"):
        store.freeze(_request(result, "demo", 0, split="dev"))


def test_sealed_family_cannot_reset_pool_by_rename_split_or_revision(
    store: BenchmarkSuiteStore, tmp_path: Path
) -> None:
    one = _paper("one", "Soil chemistry.")
    result = _import(store, one, _paper("two", "Wave heights."), split="test")
    (first,) = store.freeze(_request(result, "study"))
    assert first.provenance == "official_test"
    store = BenchmarkSuiteStore(PlatformService(PlatformPaths(tmp_path)))
    left, right = store.freeze(
        _request(result, "left", 0), _request(result, "right", 1)
    )
    assert first.pool_key == left.pool_key == right.pool_key
    assert first.policy_digest == left.policy_digest == right.policy_digest
    one["qas"][0]["question"] = "Which topic did the paper address?"
    changed = _import(store, one, split="test")
    with pytest.raises(ValueError, match="immutable"):
        store.freeze(_request(changed, "study"))
    (second,) = store.freeze(_request(changed, "study", revision=2))
    assert first.pool_key == second.pool_key
    assert first.manifest_digest != second.manifest_digest
    assert left.members[0].release_digest != second.members[0].release_digest
    assert second.coverage.paragraph_cases == 1
    assert store.verify("study", 1, first.manifest_digest) == first
    assert store.verify("study", 2, second.manifest_digest) == second
    with pytest.raises(ValueError, match="unexpected"):
        store.verify("study", 1, second.manifest_digest)
    with pytest.raises(ValueError, match="pools"):
        store.freeze(_request(changed, "new-key", pool="reset"))
    with pytest.raises(ValueError, match="development"):
        store.freeze(_request(result, "test-as-dev", split="dev"))


def test_cross_pool_mixing_and_ambiguous_aliases_are_rejected(
    store: BenchmarkSuiteStore,
) -> None:
    result = _import(store, _paper("one", "Glacier."), _paper("two", "Sand dunes."))
    a, b = store.freeze(_request(result, "a", 0), _request(result, "b", 1))
    assert a.pool_key != b.pool_key
    with pytest.raises(ValueError, match="pools"):
        store.freeze(_request(result, "both"))
    bridge = _import(
        store, dict(_paper("three", "Streams."), family_aliases=["one", "two"])
    )
    with pytest.raises(ValueError, match="ambiguous"):
        store.freeze(_request(bridge, "bridge"))
    for suite in (a, b):
        with pytest.raises(ValueError, match="overlap pending"):
            store.verify(suite.suite_key, 1)
        receipt = store.history(suite.suite_key, 1)
        assert (
            receipt["history_only"]
            and receipt["manifest_digest"] == suite.manifest_digest
        )


def test_changed_source_or_import_pin_blocks_freeze(store: BenchmarkSuiteStore) -> None:
    result = _import(store, _paper("paper", "Cookery."))
    (doc,) = result.documents
    altered = doc.model_copy(update={"source_digest": "0" * 64})
    forged = result.model_copy(update={"documents": (altered,)})
    with pytest.raises(ValueError, match="mismatch"):
        store.freeze(_request(forged, "study"))
    source = store.formal.releases.source_snapshot(doc.release_id)
    source.write_bytes(source.read_bytes() + b"!")
    with pytest.raises(ValueError, match="digest|sidecars"):
        store.freeze(_request(result, "study"))
    _assert_no_publication(store, observed_links=0)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE suite_members SET source_digest='mutated'",
        "UPDATE holdout_pools SET arm_limit=2",
        "UPDATE family_evidence SET payload='{}'",
        "UPDATE benchmark_suites SET manifest_digest='bad'",
        "DELETE FROM family_evidence",
        "DELETE FROM holdout_pools",
    ],
    ids=[
        "member-source",
        "policy",
        "grouping",
        "manifest",
        "missing-family",
        "missing-pool",
    ],
)
def test_verification_rejects_corrupted_registration(
    store: BenchmarkSuiteStore, statement: str
) -> None:
    result = _import(store, _paper("paper", "History."))
    (manifest,) = store.freeze(_request(result, "study"))
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(statement)
    with pytest.raises(ValueError):
        store.verify("study", 1, manifest.manifest_digest)


def test_concurrent_freezes_cannot_assign_opposite_partitions(
    store: BenchmarkSuiteStore,
) -> None:
    result = _import(store, _paper("paper", "Ancient languages."))

    def attempt(split: str) -> bool:
        try:
            store.freeze(_request(result, split, split=split))
        except ValueError as exc:
            assert "family" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(attempt, ("dev", "sealed_test"))) == 1


def test_clean_partition_rebuild_pins_pool_digest_and_case_exclusions(
    tmp_path: Path,
) -> None:
    paper = _paper("aurora", "Solar flares.")
    paper["qas"].append(
        {"question_id": "missing", "question": "How often?", "answers": []}
    )
    manifests = []
    for home in ("first", "second"):
        store = BenchmarkSuiteStore(PlatformService(PlatformPaths(tmp_path / home)))
        result = _import(store, paper, _paper("tidal", "Wave power."))
        dev, sealed = store.freeze(
            *store.partition(
                result,
                suite_key="papers",
                revision=1,
                domain="science",
                holdout_families=1,
            )
        )
        for suite in (dev, sealed):
            assert suite.exclusion_counts == {"missing_gold": 1}
            assert suite.pre_partition.cases == 3
            assert suite.post_partition.cases == 1
            assert suite.exclusions[0].question_id == "missing"
        manifests.append((dev.manifest_digest, sealed.manifest_digest, sealed.pool_key))
    assert manifests[0] == manifests[1]


def test_shared_fiscal_headers_alone_do_not_imply_one_financial_report(
    store: BenchmarkSuiteStore,
) -> None:
    docs = [_table("cars", "atlas", "Dover"), _table("fish", "oceana", "Plymouth")]
    for doc in docs:
        doc["table"]["table"][0][0] = (
            "Manufacturing location for the financial year ending on the last day of December 2025"
        )
    result = _import(store, *docs)
    dev, sealed = store.freeze(
        _request(result, "left", 0, split="dev"),
        _request(result, "right", 1),
    )
    assert dev.members[0].family_key != sealed.members[0].family_key


def test_revised_short_paragraph_uid_preserves_family_across_tables(
    store: BenchmarkSuiteStore,
) -> None:
    left = _table("bikes", "east", "York", "The business expanded.")
    right = _table("cars", "west", "Hull", "The company grew.")
    for doc in (left, right):
        doc["paragraphs"][0]["uid"] = "shared-report-excerpt"
    result = _import(store, left, right)
    with pytest.raises(ValueError, match="family"):
        store.freeze(
            _request(result, "dev", 0, split="dev"), _request(result, "sealed", 1)
        )
    _assert_no_publication(store, observed_links=2)


def test_excluded_source_still_links_its_family_aliases(
    store: BenchmarkSuiteStore,
) -> None:
    bridge = _paper("unlabeled", "A source with no annotated questions.")
    bridge.update(qas=[], family_aliases=["one", "two"])
    result = _import(
        store, _paper("one", "Gardens."), bridge, _paper("two", "Caves."), excluded=1
    )
    assert result.excluded_sources[0].source_id == "unlabeled"
    assert result.exclusion_counts == {"missing_questions": 1}
    with pytest.raises(ValueError, match="independent"):
        store.partition(
            result, suite_key="trial", revision=1, domain="qasper", holdout_families=1
        )
    with pytest.raises(ValueError, match="family"):
        store.freeze(
            _request(result, "public", 0, split="dev"), _request(result, "private", 1)
        )
    _assert_no_publication(store, observed_links=3)


def test_broken_source_cannot_hide_a_family_link_or_leave_pool_state(
    store, monkeypatch
):
    one, two = _paper("one", "Gardens."), _paper("two", "Caves.")
    bridge = _paper("bridge", "An unlabeled source.")
    bridge.update(qas=[], family_aliases=["one", "two"], full_text=None)
    broken = _import(store, one, bridge, two, excluded=1)
    assert _import(store, one, bridge, two, excluded=1) == broken
    assert broken.excluded_sources[0].aliases == ("one", "two")
    assert [(e.source_id, e.reason) for e in broken.needs_review] == [
        ("bridge", "incomplete_source_projection")
    ]
    options = {
        "suite_key": "trial",
        "revision": 1,
        "domain": "qasper",
        "holdout_families": 1,
    }
    with pytest.raises(ValueError, match="incomplete"):
        store.partition(broken, **options)
    with pytest.raises(ValueError, match="incomplete"):
        store.freeze(
            _request(broken, "dev", 0, split="dev"), _request(broken, "sealed", 1)
        )
    _assert_no_publication(store, observed_links=3)
    with pytest.raises(ValueError, match="incomplete"):
        store.record_development_contact(broken)
    # The explicit report is a fact even if the projection cannot be admitted.
    _assert_no_publication(store, observed_links=3, reported=True)
    bridge["full_text"] = []
    repaired = _import(store, one, bridge, two, excluded=1)
    assert not repaired.needs_review
    with pytest.raises(ValueError, match="independent"):
        store.partition(repaired, **options)
    # Omitting a known alias cannot turn the linked pair into two families.
    with pytest.raises(ValueError, match="independent"):
        store.partition(_import(store, one, two), **options)
    # Repairing just the container does not erase the reported development contact.
    _assert_no_publication(store, observed_links=3, reported=True)
    clean = _import(store, one, _paper("three", "Wetlands."))
    dev, sealed = store.freeze(*store.partition(clean, **options))
    assert dev.members[0].release_id == clean.documents[0].release_id
    for suite in (dev, sealed):
        assert store.verify(suite.suite_key, 1, suite.manifest_digest) == suite
    # Even an earlier import reader returning a partial projection is unsafe.
    monkeypatch.setattr(
        "rag_eval.datasets.suites.verify_public_import", lambda *_: broken
    )
    with pytest.raises(ValueError, match="incomplete"):
        store.verify(sealed.suite_key, 1)


def test_unreadable_alias_metadata_blocks_direct_freeze(store):
    invalid = _paper("unreadable", "Unknown relationships.")
    invalid.update(qas=[], family_aliases=[None])
    result = _import(store, _paper("one", "Caves."), invalid, excluded=1)
    assert result.needs_review[0].source_id == "unreadable"
    with pytest.raises(ValueError, match="incomplete"):
        store.freeze(_request(result, "sealed"))
    _assert_no_publication(store, observed_links=2)
