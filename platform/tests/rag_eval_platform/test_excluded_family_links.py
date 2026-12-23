"""Excluded sources can connect a known family to a later revision."""

import pytest

from rag_eval.datasets.public_import import IncompleteSource, verify_public_import
from tests.rag_eval_platform.test_suite_history import _admissions, _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table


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


@pytest.mark.parametrize(
    "link", ["abstract", "paragraph", "columnar", "tatqa-uid", "tatqa-text"]
)
def test_damaged_source_preserves_independent_overlap_evidence(tmp_path, link):
    excerpt = (
        "A severe storm interrupted manufacturing in the eastern region late in March."
    )
    if link.startswith("tatqa"):
        left = _table("boats", "acme", "York", excerpt)
        right = _table("ships", "brand", "Bristol", "Wheat.")
        bridge = _table("books", "third", "Derby", "Revision one.")
        left["paragraphs"][0]["uid"] = "p-one"
        right["paragraphs"][0]["uid"] = "p-two"
        bridge.update(questions=[])
        bridge["table"]["table"] = None
        bridge["paragraphs"] = [
            {"uid": "p-one", "text": "Revision one."}
            if link == "tatqa-uid"
            else {"uid": None, "text": excerpt},
            None,
            {"uid": 123, "text": []},
            {"uid": "p-two", "text": "Revision two."},
        ]
    else:
        left = _paper("one", excerpt)
        right = _paper("two", "Dunes.")
        bridge = dict(_paper("bridge", "New study."), qas=[], family_aliases=["two"])
        if link == "abstract":
            bridge.update(abstract=excerpt, full_text=None)
        elif link == "paragraph":
            bridge["full_text"] = [None, {"paragraphs": [excerpt, None]}]
        else:
            bridge["full_text"] = {"section_name": [], "paragraphs": [[None, excerpt]]}

    store = _open(tmp_path)
    original, held = _import(store, left), _import(store, right)
    store.freeze(_request(original, "dev", split="dev"), _request(held, "held"))
    before = _admissions(store)
    broken = _import(store, bridge, excluded=1)
    assert broken.needs_review[0].reason == "incomplete_source_projection"
    assert not broken.excluded_sources[0].content
    with pytest.raises(ValueError, match="ambiguous"):
        store.observe_rejected(broken)
    reopened = _open(tmp_path)
    (incident,) = reopened.family_conflicts()
    assert incident["status"] == "pending"
    assert incident["family_count"] == 2 and incident["witness_count"] == 1
    assert incident["import_digests"] == [broken.digest]
    for key in ("dev", "held"):
        with pytest.raises(ValueError, match="overlap pending"):
            reopened.verify(key, 1)
    with pytest.raises(ValueError, match="ambiguous overlap"):
        reopened.freeze(_request(held, "renamed"))
    assert _admissions(reopened) == before


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
def test_damaged_source_does_not_recover_links_from_questions_or_gold(
    tmp_path, dataset
):
    excerpt = "An early freeze destroyed most of the regional crop before the harvest."
    if dataset == "qasper":
        left = _paper("one", excerpt)
        right = _paper("two", "Dunes.")
        damaged = dict(
            _paper("bridge", "Lakes."), family_aliases=["two"], full_text=None
        )
        damaged["qas"] = [
            {
                "question_id": "one",
                "question": excerpt,
                "answers": [
                    {"answer": {"extractive_spans": [excerpt], "evidence": [excerpt]}}
                ],
            }
        ]
    else:
        left = _table("boats", "acme", "York", excerpt)
        right = _table("ships", "brand", "Bristol", "Dunes.")
        left["paragraphs"][0]["uid"] = "p-one"
        right["paragraphs"][0]["uid"] = "p-two"
        damaged = _table("books", "third", "Derby", "Lakes.")
        damaged["paragraphs"][0]["uid"] = "p-two"
        damaged["table"]["table"] = None
        damaged["questions"][0].update(
            uid="p-one", question=excerpt, answer=[excerpt], rel_paragraphs=["p-one"]
        )

    store = _open(tmp_path)
    dev, held = store.freeze(
        _request(_import(store, left), "dev", split="dev"),
        _request(_import(store, right), "held"),
    )
    before = _admissions(store)
    result = _import(store, damaged, excluded=1)
    checked = verify_public_import(_open(tmp_path).formal, result.digest)
    (source,) = checked.excluded_sources
    assert isinstance(source, IncompleteSource) and not source.content
    assert (
        "Lakes." in source.observed_content and excerpt not in source.observed_content
    )
    assert "p-one" not in source.paragraph_uids
    with pytest.raises(ValueError, match="incomplete_source_projection"):
        store.observe_rejected(checked)
    reopened = _open(tmp_path)
    assert reopened.family_conflicts() == []
    assert reopened.verify("dev", 1) == dev
    assert reopened.verify("held", 1) == held
    assert _admissions(reopened) == before
