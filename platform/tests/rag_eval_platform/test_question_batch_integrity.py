"""Verified source evidence survives a structurally unreadable annotation batch."""

import hashlib
import json

import pytest
from rag_eval.cli import main
from rag_eval.contracts.canonical import canonical_json
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.public_import import (
    import_public_dataset,
    verify_public_import,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths

from tests.rag_eval_platform.test_family_conflicts import _source
from tests.rag_eval_platform.test_public_import import _metadata
from tests.rag_eval_platform.test_suite_history import _admissions, _bridge, _open
from tests.rag_eval_platform.test_suites import _import, _paper, _request, _table


def _records(dataset, malformed):
    if dataset == "qasper":
        left, right = _paper("one", "Tides."), _paper("two", "Dunes.")
        bridge = dict(_bridge(), qas=malformed)
        return left, right, bridge, _paper("aaa", "Ferns.")
    left = _table("boats", "acme", "York", "Grain.")
    right = _table("ships", "brand", "Bristol", "Wheat.")
    left["paragraphs"][0]["uid"] = "one"
    right["paragraphs"][0]["uid"] = "two"
    bridge = _table("tokens", "third", "Exeter")
    bridge.update(
        questions=malformed,
        paragraphs=[{"uid": "one", "text": "Pine."}, {"uid": "two", "text": "Oak."}],
    )
    return left, right, bridge, _table("aaa", "fourth", "Derby")


@pytest.mark.parametrize(
    ("dataset", "malformed", "reason"),
    [
        ("qasper", None, "invalid_question_list"),
        ("qasper", [None], "invalid_question_list"),
        ("qasper", {"answers": []}, "missing_question_column"),
        (
            "qasper",
            {"question": ["What?"], "answers": []},
            "misaligned_question_fields",
        ),
        ("qasper", [{"question_id": "bad\ud800"}], "invalid_source_encoding"),
        ("tatqa", None, "invalid_question_list"),
        ("tatqa", [None], "invalid_question_list"),
        ("tatqa", {"question": ["What?"]}, "invalid_question_list"),
        ("tatqa", [{"uid": "ok", "answer": ["\udfff"]}], "invalid_source_encoding"),
    ],
)
def test_reviewed_bad_questions_quarantine_both_existing_suites_atomically(
    tmp_path, capsys, dataset, malformed, reason
):
    home = tmp_path / "home"

    def cli(*args, error=None):
        code = main(["--home", str(home), *map(str, args)])
        capture = capsys.readouterr()
        if error:
            assert code == 2 and error in capture.err and not capture.out, capture
            return None
        assert code == 0, capture.err
        return json.loads(capture.out)

    def reviewed(name, split, *records):
        args = _source(tmp_path, name, *records)
        if dataset == "tatqa":
            args[3].write_text(
                _metadata(args[1].read_bytes(), dataset).model_dump_json()
            )
        preview = cli(*args, "--review-output", tmp_path / f"{name}.review")
        return [*args, "--split", split, "--review-digest", preview["import_digest"]]

    left, right, bridge, healthy = _records(dataset, malformed)
    cli(*reviewed("a", "dev", left))
    cli(*reviewed("c", "sealed_test", right))
    service = PlatformService(PlatformPaths(home))
    store = curation_store(service)
    before = _admissions(store)
    assert len(store.formal.releases.list()) == 2
    proposed = reviewed("b", "dev", healthy, bridge)
    assert cli("suite-conflicts") == []
    cli(*proposed[:-1], "0" * 64, error="review digest mismatch")
    assert cli("suite-conflicts") == []
    cli(*proposed, error="ambiguous overlap")
    (pending,) = cli("suite-conflicts")
    assert pending["status"] == "pending" and pending["family_count"] == 2
    assert pending["import_digests"] == [proposed[-1]]
    reviewed_batch = verify_public_import(store.formal, proposed[-1])
    assert not reviewed_batch.documents
    assert len(reviewed_batch.excluded_sources) == reviewed_batch.document_count == 2
    assert {row.reason for row in reviewed_batch.needs_review} == {reason}
    assert reviewed_batch.case_count == 1
    assert len(store.formal.releases.list()) == 2
    assert len(service.formal_datasets.releases.list()) == 1
    for key in ("a", "c"):
        cli("verify-suite", key, 1, error="overlap pending")
        assert cli("verify-suite", key, 1, "--history-only")["history_only"]
    cli("verify-suite", "b", 1, "--history-only", error="not found")
    assert _admissions(store) == before


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
def test_bad_question_structure_preserves_only_verified_source_fields(
    tmp_path, dataset
):
    store = _open(tmp_path)
    left, right, bridge, healthy = _records(dataset, None)
    marker = "An early freeze destroyed most of the regional crop before the harvest."
    if dataset == "qasper":
        left = _paper("one", marker)
        bridge.update(
            full_text=None, qas=[None, {"question": marker, "answers": [marker]}]
        )
    else:
        left["paragraphs"][0]["text"] = marker
        bridge["table"]["table"] = None
        bridge.update(
            questions=[None, {"uid": "one", "question": marker, "answer": [marker]}],
            paragraphs=[{"uid": "two", "text": "Autumn."}],
        )
    bridge["family_aliases"] = ["two"]
    dev, held = store.freeze(
        _request(_import(store, left), "a", split="dev"),
        _request(_import(store, right), "c"),
    )
    before = _admissions(store)
    healthy["family_aliases"] = [
        left["id"] if dataset == "qasper" else left["report_id"]
    ]
    source = json.dumps([healthy, bridge]).encode()
    result = import_public_dataset(
        store.formal, source=source, metadata=_metadata(source, dataset)
    )
    checked = verify_public_import(store.formal, result.digest)
    assert result == checked and not checked.documents
    assert marker not in checked.model_dump_json()
    assert len(store.formal.releases.list()) == 2
    recovered = next(row for row in checked.excluded_sources if "two" in row.aliases)
    assert recovered.aliases == ("two",)
    if dataset == "tatqa":
        assert recovered.paragraph_uids == ("two",)
    with pytest.raises(ValueError, match="invalid_question_list"):
        store.freeze(_request(checked, "broken", split="dev"))
    reopened = _open(tmp_path)
    assert not reopened.family_conflicts()
    assert reopened.verify("a", 1) == dev and reopened.verify("c", 1) == held
    del healthy["family_aliases"]
    with pytest.raises(ValueError, match="family crosses splits"):
        reopened.freeze(_request(_import(reopened, healthy), "opposite"))
    assert _admissions(reopened) == before


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
@pytest.mark.parametrize("defect", ["checksum", "missing", "duplicate", "encoding"])
def test_untrusted_source_cannot_install_observations(tmp_path, dataset, defect):
    store = _open(tmp_path)
    _, _, bridge, healthy = _records(dataset, None)
    if defect == "duplicate":
        healthy = bridge
    elif defect in {"missing", "encoding"}:
        value = None if defect == "missing" else "bad\ud800"
        if dataset == "qasper":
            bridge["id"] = value
        else:
            bridge["table"]["uid"] = value
    source = json.dumps([healthy, bridge]).encode()
    metadata = _metadata(b"other" if defect == "checksum" else source, dataset)
    with pytest.raises(ValueError, match="checksum|source document ID"):
        import_public_dataset(store.formal, source=source, metadata=metadata)
    assert not (store.formal.releases.root / "public-imports").exists()
    assert not store.formal.releases.list()


def test_replay_rejects_rehashed_downgrade_to_empty_questions(tmp_path):
    store = _open(tmp_path)
    source = json.dumps([dict(_bridge(), qas=None)]).encode()
    result = import_public_dataset(
        store.formal, source=source, metadata=_metadata(source, "qasper")
    )
    payload = result.model_dump(mode="json", exclude={"digest"})
    payload["exclusions"][0]["reason"] = "missing_questions"
    payload["exclusion_counts"] = {"missing_questions": 1}
    payload["needs_review"] = []
    digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    path = store.formal.releases.root / "public-imports" / f"{digest}.json"
    path.write_text(json.dumps(payload | {"digest": digest}))
    with pytest.raises(ValueError, match="inconsistent"):
        verify_public_import(store.formal, digest)


@pytest.mark.parametrize("dataset", ["qasper", "tatqa"])
def test_bad_unicode_fields_do_not_erase_independent_source_links(tmp_path, dataset):
    store = _open(tmp_path)
    left, right, bridge, healthy = _records(dataset, None)
    store.freeze(
        _request(_import(store, left), "a", split="dev"),
        _request(_import(store, right), "c"),
    )
    bridge["title"] = "bad\udfff"
    bridge["family_aliases"] = ["one", "bad\ud800", "two"]
    if dataset == "tatqa":
        bridge["report_id"] = "bad\ud800"
        bridge["paragraphs"].append({"uid": "bad\ud800", "text": "Poplar."})
    damaged = _import(store, healthy, bridge, excluded=2)
    checked = verify_public_import(store.formal, damaged.digest)
    witness = next(row for row in checked.excluded_sources if row.aliases)
    assert not witness.title
    assert witness.aliases == ("one", "two")
    if dataset == "tatqa":
        assert witness.family_id is None
        assert witness.paragraph_uids == ("one", "two")
        assert "Poplar." in witness.observed_content
    else:
        assert bridge["abstract"] in witness.observed_content
    with pytest.raises(ValueError, match="ambiguous overlap"):
        store.observe_rejected(checked)
    assert len(store.family_conflicts()) == 1


def test_nested_annotation_cannot_be_stringified_as_report_metadata(tmp_path):
    store = _open(tmp_path)
    _, _, bridge, _ = _records("tatqa", [None])
    marker = "This answer must never become source text."
    bridge["table"]["currency"] = {"answers": [marker]}
    excluded = _import(store, bridge, excluded=1)
    (witness,) = verify_public_import(store.formal, excluded.digest).excluded_sources
    assert marker not in witness.observed_content
    assert not witness.content and "Pine." in witness.observed_content
