"""An observed document and the sources quoted in it have distinct histories."""

import pytest

from rag_eval.managed.admission import resolve
from rag_eval.service import PlatformService
from tests.rag_eval_platform import test_managed_planning
from tests.rag_eval_platform.test_family_conflicts import _decision, _review, _source
from tests.rag_eval_platform.test_family_isolation import (
    _assert_plans_blocked,
    _reviewed,
)
from tests.rag_eval_platform.test_managed_planning import SECRET, config, plans
from tests.rag_eval_platform.test_public_import import _metadata
from tests.rag_eval_platform.test_suite_history import _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table

custodian = test_managed_planning.custodian

TIDES = "Measured tidal water levels and rainfall totals were recorded for every month."
WIND = "Global wind and cloud observations were available for the full calendar year."
COAST = (
    TIDES
    + " The weather station near the docks gathered additional observations from fishermen. "
    "Some of the original entries mention unusually low temperatures around the end of the year. "
    "A second data logger will be installed by the municipal administration next summer, "
    "after the old wind meter is replaced. Another outpost is now under construction."
)


def _finance(cli, tmp, excerpt):
    args = _source(tmp, "finance", _table("city", "report", "Qingdao", excerpt))
    source, metadata = args[1], args[3]
    metadata.write_text(_metadata(source.read_bytes(), "tatqa").model_dump_json())
    preview = cli(*args, "--managed", "--review-output", tmp / "finance.review")
    return [*args, "--managed", "--review-digest", preview["import_digest"]]


def _pending(cli):
    return {
        row["conflict_digest"]: row
        for row in cli("suite-conflicts", "--managed")
        if row["status"] == "pending"
    }


@pytest.mark.parametrize("source", ["finance", "two-papers", "one-paper", "unrelated"])
def test_removing_a_quoted_appendix_cannot_reseal_the_exposed_paper(
    tmp_path, custodian, source
):
    cli, service = custodian
    if source == "two-papers":
        (dev,) = cli(*_reviewed(cli, tmp_path, "a", _paper("a", TIDES)))["suites"]
        prior = _reviewed(cli, tmp_path, "b", _paper("b", WIND))
        paragraphs = [TIDES, WIND]
    elif source == "one-paper":
        prior = _reviewed(cli, tmp_path, "a", _paper("a", TIDES))
        paragraphs = [TIDES]
    else:
        prior = _finance(
            cli, tmp_path, TIDES if source == "finance" else "Other notes."
        )
        paragraphs = [TIDES]
    (sealed,) = cli(*prior, "--split", "sealed_test")["suites"]
    request = plans(
        sealed, cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    )
    ids = [row["experiment_id"] for row in cli(*request)["plans"]]
    assert len(ids) == 2
    assert all(resolve(service, key).split == "sealed_test" for key in ids)

    paper = _paper("c", "Forests.")
    quoted = dict(
        paper, full_text=[{"section_name": "Appendix", "paragraphs": paragraphs}]
    )
    report = _reviewed(cli, tmp_path, "contact", quoted)
    cli(
        *report,
        "--record-development-contact",
        status=0 if source == "unrelated" else 2,
    )
    findings = _pending(cli)
    if source == "two-papers":
        (link,) = [key for key, row in findings.items() if row["kind"] == "family_link"]
        cli(*_review(link, "false_link"), "--managed")
        assert cli("verify-suite", "a", 1, "--managed") == dev

    verify = ["verify-suite", sealed["suite_key"], 1, "--managed"]
    if source == "unrelated":
        assert not findings
    else:
        (contact,) = _pending(cli).values()
        assert contact["kind"] == "development_contact"
        assert contact["import_digests"] == [report[-1]]
        cli(*verify, status=2)
        _assert_plans_blocked(cli, service, request, ids)

    clean = _reviewed(cli, tmp_path, "new", paper)
    cli(*clean, "--split", "sealed_test", status=2)
    cli("verify-suite", "new", 1, "--managed", "--history-only", status=2)

    # Dismissing the link restores the cited work's original plans.
    # The reporting paper remains exposed.
    if source != "unrelated":
        cli(*_review(contact["conflict_digest"], "false_link"), "--managed")
        cli(*clean, "--split", "sealed_test", status=2)
    assert cli(*verify) == sealed
    assert [row["experiment_id"] for row in cli(*request)["plans"]] == ids
    reopened = PlatformService(service.paths, managed_secret=SECRET)
    assert all(resolve(reopened, key).split == "sealed_test" for key in ids)
    (exposed,) = cli(*clean, "--split", "dev")["suites"]
    assert cli("verify-suite", "new", 1, "--managed") == exposed


@pytest.mark.parametrize(
    "revision",
    [
        _paper("forest-v2", "Rainfall.", "New title"),
        _paper("other", "Rainfall.", "Forest plots (revised)"),
        _paper("renamed", WIND),
        _paper("independent-alias", "Rainfall."),
    ],
    ids=["source-id", "title", "original-excerpt", "uncontested-alias"],
)
def test_contact_follows_independent_identity_after_review_and_restart(
    tmp_path, revision
):
    store = _open(tmp_path)
    finance = _import(store, _table("city", "report", "Qingdao", TIDES))
    (sealed,) = store.freeze(_request(finance, "finance"))
    quoted = dict(
        _paper("forest-v1", WIND, "Forest plots"),
        family_aliases=["independent-alias"],
        full_text=[{"section_name": "Appendix", "paragraphs": [TIDES]}],
    )
    with pytest.raises(ValueError):
        store.record_development_contact(_import(store, quoted))
    (contact,) = store.family_conflicts()
    assert contact["kind"] == "development_contact"
    store.review_conflict(_decision(contact["conflict_digest"]))

    # Try each identity in a fresh home so earlier failed imports contribute no links.
    reopened = _open(tmp_path)
    assert reopened.verify("finance", 1) == sealed
    revised = _import(reopened, revision)
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(revised, "new", revision=2))
    (dev,) = reopened.freeze(_request(revised, "edited", split="dev"))
    assert dev.split == "dev"
    assert reopened.verify("finance", 1) == sealed


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
@pytest.mark.parametrize(
    "paragraphs",
    [
        COAST.split(". ", 1),
        [COAST.replace("fishermen", "sailors")],
        COAST.split(),
        COAST.split(" ", 1),
        COAST.replace("fishermen", "sailors").split(),
        [COAST + " Missing value." * 24],
    ],
    ids=[
        "split",
        "edited",
        "reflowed",
        "short-first-line",
        "edited-reflow",
        "repeated",
    ],
)
def test_near_duplicate_contact_survives_an_edited_or_removed_quotation(
    tmp_path, dataset, paragraphs
):
    store = _open(tmp_path)
    prior = (
        _paper("a", COAST)
        if dataset == "qasper"
        else _table("city", "report", "Kyoto", COAST)
    )
    (original,) = store.freeze(_request(_import(store, prior), "prior"))
    # "Weather" also occurs as a one-word line in a reflowed quote.
    base = _paper("forest-v1", "Weather.", "Forest plots")
    quoted = dict(
        base, full_text=[{"section_name": "Appendix", "paragraphs": paragraphs}]
    )
    report = _import(store, quoted)
    with pytest.raises(ValueError, match="contact"):
        store.record_development_contact(report)
    (incident,) = store.family_conflicts()
    with pytest.raises(ValueError, match="pending"):
        store.verify("prior", 1)
    with pytest.raises(ValueError, match="contact"):
        _open(tmp_path).record_development_contact(report)
    assert store.family_conflicts() == [incident]

    # A failed submission can itself connect later revisions. Try the
    # abstract alone before any clean copy can reveal its ID to the registry.
    store.review_conflict(_decision(incident["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("prior", 1) == original
    clean = _import(store, base)
    renamed = _import(reopened, _paper("other", "Weather.", "New title"))
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(renamed, "copy"))
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(clean, "also-new"))
    reopened.freeze(_request(clean, "dev", split="dev"))
    reopened.freeze(_request(_import(reopened, _paper("new", "Trees.")), "unrelated"))


def test_document_overlap_keeps_its_identity_even_without_a_clear_line_cut(tmp_path):
    store = _open(tmp_path)
    lines = [f"date item number {i} was missing from the report" for i in range(16)]
    cited = _table("city", "report", "Kyoto", " ".join(lines))
    (prior,) = store.freeze(_request(_import(store, cited), "prior"))
    # Each line has a repeated footer. Distinct trigrams match across the
    # document, though no individual line reaches the threshold.
    parts = [line + " value" * 6 for line in lines]
    base = _paper("paper", "Forests.")
    quoted = dict(base, full_text=[{"paragraphs": parts}])
    with pytest.raises(ValueError, match="contact"):
        store.record_development_contact(_import(store, quoted))
    (incident,) = store.family_conflicts()
    with pytest.raises(ValueError, match="development contact"):
        _open(tmp_path).freeze(_request(_import(store, base), "new"))
    store.review_conflict(_decision(incident["conflict_digest"]))
    assert _open(tmp_path).verify("prior", 1) == prior
    with pytest.raises(ValueError, match="development contact"):
        _open(tmp_path).freeze(_request(_import(store, base), "renamed"))


@pytest.mark.parametrize("earlier", [True, False])
@pytest.mark.parametrize(
    "intro",
    [
        "A short study of sediment quality surveyed new wetlands near the docks.",
        "The weather station received a new permit to record environmental metrics.",
        "Near the docks.",
    ],
)
def test_shared_phrase_preserves_the_independent_abstract_across_quote_edits(
    tmp_path, earlier, intro
):
    store = _open(tmp_path)
    (prior,) = store.freeze(_request(_import(store, _paper("old", COAST)), "old"))
    base = _paper("new", intro)
    if earlier:
        previous = dict(base, full_text=[{"paragraphs": COAST.split(". ", 1)}])
        store.observe_rejected(_import(store, previous))
    quoted = dict(base, full_text=[{"paragraphs": [COAST]}])
    report = _import(store, quoted)
    with pytest.raises(ValueError, match="contact"):
        store.record_development_contact(report)
    (incident,) = store.family_conflicts()
    with pytest.raises(ValueError, match="pending"):
        _open(tmp_path).verify("old", 1)
    store.review_conflict(_decision(incident["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("old", 1) == prior
    revised = _import(reopened, _paper("copy", intro))
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(revised, "renamed"))
    reopened.freeze(_request(revised, "dev", split="dev"))


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
@pytest.mark.parametrize("previous", ["quoted", "dev"])
def test_later_quotation_report_retains_a_new_alias_of_the_exposed_source(
    tmp_path, dataset, previous
):
    store = _open(tmp_path)
    cited = (
        _paper("old", COAST)
        if dataset == "qasper"
        else _table("city", "report", "Kyoto", COAST)
    )
    (original,) = store.freeze(_request(_import(store, cited), "prior"))
    paper = _paper("paper", "Forests.")
    reports = [(COAST.split(". ", 1), ["later"])]
    if previous == "dev":
        (dev,) = store.freeze(_request(_import(store, paper), "dev0", split="dev"))
    else:
        reports.insert(0, ([COAST], []))
    for quote, aliases in reports:
        source = dict(paper, family_aliases=aliases, full_text=[{"paragraphs": quote}])
        report = _import(store, source)
        with pytest.raises(ValueError, match="contact|overlap"):
            store.record_development_contact(report)
        pending = store.family_conflicts()
        with pytest.raises(ValueError):
            _open(tmp_path).record_development_contact(report)
        assert store.family_conflicts() == pending
        with pytest.raises(ValueError, match="pending"):
            store.verify("prior", 1)
        for item in pending:
            if item["status"] == "pending":
                store.review_conflict(_decision(item["conflict_digest"]))
        assert _open(tmp_path).verify("prior", 1) == original
    if previous == "dev":
        assert store.verify("dev0", 1) == dev
    revised = _import(store, _paper("later", "Ferns."))
    with pytest.raises(ValueError, match="development contact"):
        _open(tmp_path).freeze(_request(revised, "renamed"))
    store.freeze(_request(revised, "dev", split="dev"))


@pytest.mark.parametrize("attempts", [1, 3])
def test_replaying_a_pending_batch_keeps_the_original_review_set(
    tmp_path, custodian, attempts
):
    cli, _ = custodian
    papers = [dict(_paper("a", "Tides."), family_aliases=["c"]), _paper("b", "Dunes.")]
    originals = []
    for paper in papers:
        args = _reviewed(cli, tmp_path, paper["id"], paper)
        (sealed,) = cli(*args, "--split", "sealed_test")["suites"]
        originals.append(sealed)
    report = _reviewed(
        cli,
        tmp_path,
        "batch",
        _paper("c", "Ferns."),
        dict(_paper("d", "Rocks."), family_aliases=["b", "c"]),
    )
    cli(*report, "--record-development-contact", status=2)
    first = _pending(cli)
    assert sorted(row["kind"] for row in first.values()) == [
        "development_contact",
        "development_contact",
        "development_contact",
        "family_link",
    ]
    for suite in originals:
        cli("verify-suite", suite["suite_key"], 1, "--managed", status=2)
    for _ in range(attempts - 1):
        cli(*report, "--record-development-contact", status=2)
        assert _pending(cli) == first
    for key in first:
        cli(*_review(key, "false_link"), "--managed")
    assert not _pending(cli)
    for suite in originals:
        assert cli("verify-suite", suite["suite_key"], 1, "--managed") == suite

    # A later direct exposure and a new report after dismissal still get decisions.
    direct = _reviewed(cli, tmp_path, "direct", papers[1])
    cli(*direct, "--record-development-contact", status=2)
    (key,) = _pending(cli)
    cli(*_review(key, "false_link"), "--managed")
    assert cli("verify-suite", "b", 1, "--managed") == originals[1]
    cli(*direct, "--record-development-contact", status=2)
    (new_key,) = _pending(cli)
    assert new_key != key and new_key not in first
    cli("verify-suite", "b", 1, "--managed", status=2)
    assert cli("verify-suite", "a", 1, "--managed") == originals[0]


@pytest.mark.parametrize(
    "variant", ["incoming", "both", "earlier", "columnar", "excluded"]
)
def test_short_abstract_survives_a_quotation_and_alias_review(tmp_path, variant):
    store = _open(tmp_path)
    cited = _paper("old", TIDES)
    if variant in {"incoming", "both"}:
        cited["family_aliases"] = ["paper"]
    (prior,) = store.freeze(_request(_import(store, cited), "old"))
    abstract = _paper("paper", "Ferns.")
    quoted = dict(
        abstract, full_text=[{"section_name": "Review", "paragraphs": [TIDES]}]
    )
    if variant == "columnar":
        quoted["full_text"] = {"section_name": ["Review"], "paragraphs": [[TIDES]]}
    if variant == "earlier":
        previous = dict(abstract, full_text=[{"paragraphs": [WIND, TIDES]}])
        store.observe_rejected(_import(store, previous))
        quoted["family_aliases"] = ["new"]
    if variant == "both":
        quoted["family_aliases"] = ["old"]
    if variant == "excluded":
        quoted["qas"] = []
    report = _import(store, quoted, excluded=int(variant == "excluded"))
    for _ in range(2):
        with pytest.raises(ValueError, match="contact"):
            _open(tmp_path).record_development_contact(report)
    (item,) = store.family_conflicts()
    assert item["kind"] == "development_contact"
    store.review_conflict(_decision(item["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("old", 1) == prior
    revision = _paper("renamed", "Ferns.") if variant != "earlier" else abstract
    with pytest.raises(ValueError, match="development contact"):
        reopened.freeze(_request(_import(reopened, revision), "leak"))
    reopened.freeze(_request(_import(reopened, revision), "clean", split="dev"))


@pytest.mark.parametrize("shared", ["abstract", "table"])
def test_contact_with_the_source_and_a_second_original_is_atomic(tmp_path, shared):
    store = _open(tmp_path)
    if shared == "table":
        prior = _table("city", "report", "Kyoto")
        quoted = _table("city", "different", "Boston", TIDES)
    else:
        prior = _paper("older", "Ferns.")
        quoted = dict(_paper("c", "Ferns."), full_text=[{"paragraphs": [TIDES]}])
    originals = store.freeze(
        _request(_import(store, prior), "prior"),
        _request(_import(store, _paper("old", TIDES)), "cited"),
    )
    report = _import(store, quoted)
    with pytest.raises(ValueError, match="contact|overlap"):
        store.record_development_contact(report)
    cases = store.family_conflicts(audit=True)
    assert {
        row["finding"]["families"][0]
        for row in cases
        if row["kind"] == "development_contact"
    } == {suite.members[0].family_key for suite in originals}
    for suite in originals:
        with pytest.raises(ValueError, match="pending"):
            store.verify(suite.suite_key, 1)
    for item in cases:
        store.review_conflict(_decision(item["conflict_digest"]))
    for suite in originals:
        assert _open(tmp_path).verify(suite.suite_key, 1) == suite


def test_dismissed_alias_does_not_reappear_under_a_projected_digest(tmp_path):
    store = _open(tmp_path)
    a = dict(_paper("a", TIDES), family_aliases=["d"])
    b = dict(_paper("b", WIND), family_aliases=["x"])
    (originals,) = store.freeze(_request(_import(store, a, b), "old"))
    c = dict(
        _paper("c", "Ferns."),
        family_aliases=["b"],
        full_text=[{"section_name": "Appendix", "paragraphs": [TIDES]}],
    )
    d = dict(_paper("d", "Rocks."), family_aliases=["c", "x"])
    report = _import(store, c, d)
    with pytest.raises(ValueError, match="overlap"):
        store.record_development_contact(report)
    pending = store.family_conflicts()
    with pytest.raises(ValueError):
        _open(tmp_path).record_development_contact(report)
    assert store.family_conflicts() == pending
    for item in pending:
        store.review_conflict(_decision(item["conflict_digest"]))
    reopened = _open(tmp_path)
    assert reopened.verify("old", 1) == originals
    for doc in c, d:
        renamed = _import(reopened, _paper(doc["id"] + "-copy", doc["abstract"]))
        with pytest.raises(ValueError, match="development contact"):
            reopened.freeze(_request(renamed, "leak"))
