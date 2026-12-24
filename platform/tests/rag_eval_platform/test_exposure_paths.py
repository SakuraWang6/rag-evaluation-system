"""Review identity links independently of explicitly reported exposure (#18)."""

from itertools import permutations

import pytest

from tests.rag_eval_platform.test_family_conflicts import _decision
from tests.rag_eval_platform.test_suite_history import _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request


def _report(store, *docs):
    report = _import(store, *docs, excluded=sum(not d["qas"] for d in docs))
    with pytest.raises(
        ValueError, match="overlap|development contact|dismissed family link"
    ):
        store.record_development_contact(report)


def _review_groups(store, names):
    """Group decisions by affected source, independent of ledger order."""
    groups = {"link": [], "one": [], "two": []}
    for item in store.family_conflicts(audit=True):
        key = "link"
        if item["kind"] == "development_contact":
            (family,) = item["finding"]["families"]
            key = names[family]
        groups[key].append(item["conflict_digest"])
    return groups


def _decide(store, digests, verdict="false_link"):
    assert digests
    for digest in digests:
        store.review_conflict(_decision(digest, verdict))


@pytest.mark.parametrize(
    "order", list(permutations(("one", "two", "link"))), ids="-".join
)
@pytest.mark.parametrize("probe", ["renamed", "four"])
def test_cross_family_exposure_survives_each_review_step(tmp_path, order, probe):
    store = _open(tmp_path)
    one = _paper("one", "Tides.")
    two = dict(_paper("two", "Dunes."), family_aliases=["three"])
    (prior,) = store.freeze(_request(_import(store, one, two), "prior"))
    three = _paper("three", "Ferns.")
    _report(store, dict(three, family_aliases=["one", "four"]))

    names = {member.family_key: member.source_id for member in prior.members}
    decisions = _review_groups(store, names)

    # A failed import can itself leave evidence. Use separate homes for the
    # content match and the fourth, valid alias so neither can hide a leak.
    doc = _paper(probe, "Ferns." if probe == "renamed" else "Rocks.")
    attempt = _request(_import(store, doc), "new")
    for key in order:
        with pytest.raises(ValueError, match="overlap|development contact"):
            store.freeze(attempt)
        _decide(store, decisions[key])
        store = _open(tmp_path)
    assert store.verify("prior", 1) == prior
    with pytest.raises(ValueError, match="development contact"):
        store.freeze(attempt)
    # The clean original and its surviving alias are one development family.
    (dev,) = store.freeze(_request(_import(store, three, doc), "dev", split="dev"))
    assert dev.exclusion_counts["duplicate_family"] == 1
    assert dev.members[0].family_key not in names


@pytest.mark.parametrize("path", ["observed", "bridge", "same-batch", "outgoing"])
def test_false_links_release_the_prior_suite_but_not_the_exposure(tmp_path, path):
    store = _open(tmp_path)
    one = _paper("one", "Tides.")
    two = _paper("two", "Dunes.")
    (prior,) = store.freeze(_request(_import(store, one, two), "prior"))
    three = _paper("three", "Ferns.")
    via = _bridge("via", ("two", "three"))
    if path == "observed":
        store.observe_rejected(_import(store, dict(two, family_aliases=["three"])))
    elif path == "bridge":
        store.observe_rejected(_import(store, via, excluded=1))
    aliases = ["one", "two"] if path == "outgoing" else ["one"]
    docs = [dict(three, family_aliases=aliases)]
    if path == "same-batch":
        docs.append(via)
    _report(store, *docs)
    with pytest.raises(ValueError, match="pending"):
        store.verify("prior", 1)
    for item in store.family_conflicts():
        store.review_conflict(_decision(item["conflict_digest"]))

    reopened = _open(tmp_path)
    assert reopened.verify("prior", 1) == prior
    for doc in (three, _paper("renamed", "Ferns.")):
        with pytest.raises(ValueError, match="development contact"):
            reopened.freeze(_request(_import(reopened, doc), "new"))
    unrelated = _import(reopened, _paper("unrelated", "Rainfall."))
    reopened.freeze(_request(unrelated, "new"))


def _registered_pair(store, split="sealed_test"):
    one, two = store.freeze(
        _request(_import(store, _paper("one", "Tides.")), "one", split=split),
        _request(_import(store, _paper("two", "Dunes.")), "two"),
    )
    return one, two, {s.members[0].family_key: s.suite_key for s in (one, two)}


@pytest.mark.parametrize(
    ("split", "source", "prior", "confirmed"),
    [
        ("dev", "one", "fresh", None),
        ("dev", "renamed", "pending", "two"),
        ("sealed_test", "one", "pending", None),
        ("sealed_test", "one", "fresh", "two"),
        ("sealed_test", "renamed", "fresh", "one"),
        ("sealed_test", "renamed", "dismissed", None),
    ],
)
def test_registered_source_reports_a_second_family(
    tmp_path, split, source, prior, confirmed
):
    store = _open(tmp_path)
    one, two, names = _registered_pair(store, split)
    doc = dict(_paper(source, "Tides."), family_aliases=["two"])
    if prior != "fresh":
        with pytest.raises(ValueError, match="overlap"):
            store.observe_rejected(_import(store, doc))
        assert {i["kind"] for i in store.family_conflicts()} == {"family_link"}
    if prior == "dismissed":
        _decide(store, _review_groups(store, names)["link"])
        assert store.verify("two", 1) == two
    _report(store, doc)
    decisions = _review_groups(store, names)
    if prior != "dismissed":
        _decide(store, decisions["link"])

    # Dismissing the disputed identity cannot clear either sealed contact.
    reopened = _open(tmp_path)
    with pytest.raises(ValueError, match="pending"):
        reopened.verify("two", 1)
    if split == "dev":
        assert reopened.verify("one", 1) == one
        last = two
    else:
        with pytest.raises(ValueError, match="pending"):
            reopened.verify("one", 1)
        first, last = (two, one) if confirmed == "one" else (one, two)
        _decide(reopened, decisions[first.suite_key])
        assert reopened.verify(first.suite_key, 1) == first
        with pytest.raises(ValueError, match="pending"):
            reopened.verify(last.suite_key, 1)
    _decide(
        reopened,
        decisions[last.suite_key],
        "confirmed" if confirmed else "false_link",
    )
    final = _open(tmp_path)
    for suite in (one, two):
        if suite.suite_key == confirmed:
            with pytest.raises(ValueError, match="confirmed"):
                final.verify(suite.suite_key, 1)
        else:
            assert final.verify(suite.suite_key, 1) == suite


@pytest.mark.parametrize("contact", ["observed", "confirmed", "false_link"])
def test_registered_source_keeps_its_uncontested_alias(tmp_path, contact):
    store = _open(tmp_path)
    one, two, names = _registered_pair(store)
    doc = dict(_paper("one", "Tides."), family_aliases=["two", "four"])
    if contact == "observed":
        with pytest.raises(ValueError, match="overlap"):
            store.observe_rejected(_import(store, doc))
    else:
        _report(store, doc)

    decisions = _review_groups(store, names)
    _decide(store, decisions["link"])
    if contact != "observed":
        _decide(store, decisions["two"])
        _decide(store, decisions["one"], contact)

    reopened = _open(tmp_path)
    assert reopened.verify("two", 1) == two
    four = _import(reopened, _paper("four", "Rocks."))
    with pytest.raises(ValueError, match="overlap|family crosses splits"):
        reopened.freeze(_request(four, "dev", split="dev"))
    if contact == "confirmed":
        with pytest.raises(ValueError, match="overlap"):
            reopened.freeze(_request(four, "new"))
    else:
        (related,) = reopened.freeze(_request(four, "new"))
        assert related.members[0].family_key == one.members[0].family_key
        assert related.pool_key == one.pool_key
