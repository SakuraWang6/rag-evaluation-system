"""Excluded sources can connect a known family to a later revision."""

import pytest

from tests.rag_eval_platform.test_suite_history import _admissions, _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request


@pytest.mark.parametrize("link", ["alias", "title", "content", "damaged-title"])
def test_empty_import_retains_recoverable_links_across_sessions(tmp_path, link):
    store = _open(tmp_path)
    first = _import(store, _paper("one", "Tides."))
    (original,) = store.freeze(_request(first, "original", split="dev"))
    before = _admissions(store)
    excluded = dict(_paper("two", "Rivers."), qas=[])
    if link == "alias":
        excluded["family_aliases"] = ["one"]
    elif link == "content":
        excluded["abstract"] = "Tides."
    else:
        excluded["title"] = "one"
        if link == "damaged-title":
            excluded["full_text"] = None

    result = _import(store, excluded, excluded=1)
    if link == "damaged-title":
        with pytest.raises(ValueError, match="incomplete_source_projection"):
            store.observe_rejected(result)
    else:
        store.observe_rejected(result)
    assert _admissions(store) == before
    assert not store.family_conflicts()

    reopened = _open(tmp_path)
    revision = _import(reopened, _paper("two", "Dunes.", "Revised study"))
    with pytest.raises(ValueError, match="family crosses splits"):
        reopened.freeze(_request(revision, "opposite"))
    assert _admissions(reopened) == before
    assert reopened.verify("original", 1) == original
    (same,) = reopened.freeze(_request(revision, "same", split="dev"))
    assert same.members[0].family_key == original.members[0].family_key


@pytest.mark.parametrize("rejection", ["other-conflict", "other-damage"])
def test_independent_rejection_does_not_erase_an_excluded_alias(tmp_path, rejection):
    store = _open(tmp_path)
    original, _, _ = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "original", split="dev"),
        _request(_import(store, _paper("three", "Ferns.")), "third", split="dev"),
        _request(_import(store, _paper("four", "Coral.")), "fourth"),
    )
    before = _admissions(store)
    if rejection == "other-conflict":
        problem = _bridge("conflict", ("three", "four"))
        reason = "ambiguous overlap"
    else:
        problem = dict(_bridge("damaged", ("other",)), full_text=None)
        reason = "incomplete_source_projection"
    batch = _import(
        store,
        _paper("independent", "Alpine lakes."),
        _bridge("link", ("one", "two")),
        problem,
        excluded=2,
    )
    with pytest.raises(ValueError, match=reason):
        store.freeze(_request(batch, "rejected", split="dev"))
    assert _admissions(store) == before

    reopened = _open(tmp_path)
    assert reopened.verify("original", 1) == original
    revision = _import(reopened, _paper("two", "Dunes."))
    with pytest.raises(ValueError, match="family crosses splits"):
        reopened.freeze(_request(revision, "opposite"))
    assert _admissions(reopened) == before
    clean = _import(reopened, _paper("independent", "Alpine lakes."))
    (accepted,) = reopened.freeze(_request(clean, "unrelated"))
    assert reopened.verify("unrelated", 1) == accepted
