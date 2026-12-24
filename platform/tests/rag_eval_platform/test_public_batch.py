"""A public Release needs a verifiable import even when a later document fails."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from rag_eval.cli import main
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.formal import FormalDatasetError, FormalDatasetReleaseService
from rag_eval.datasets.public_import import (
    import_public_dataset,
    verify_public_import,
)
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths

from tests.rag_eval_platform.test_curation_cli import _papers
from tests.rag_eval_platform.test_public_import import _metadata
from tests.rag_eval_platform.test_suites import _paper


def _curator(home):
    return curation_store(PlatformService(PlatformPaths(home))).formal


def _files(store):
    return {
        path: path.read_bytes()
        for root in (store.releases.root, store.authoring_store.root)
        for path in root.rglob("*")
        if path.is_file() and not path.name.endswith(".lock")
    }


def _verify_all(store, count):
    releases = store.releases.list(include_removed=True)
    assert len(releases) == count
    ledgers = [
        verify_public_import(store, path.stem)
        for path in (store.releases.root / "public-imports").glob("*.json")
    ]
    assert {
        (d.release_id, d.release_digest)
        for receipt in ledgers
        for d in receipt.documents
    } == {(r.release_id, r.release_digest) for r in releases}
    assert all(store.resolve_native_benchmark(r.release_id).cases for r in releases)
    return ledgers


@pytest.mark.parametrize("failure", [1, 2])
@pytest.mark.parametrize("existing", [False, True])
def test_formal_error_does_not_publish_a_prefix_or_touch_prior_imports(
    tmp_path, monkeypatch, capsys, failure, existing
):
    home = tmp_path / "home"
    command = ["--home", str(home), *_papers(tmp_path)]
    store = _curator(home)
    if existing:
        data = json.dumps([_paper("old", "Meadows.")]).encode()
        import_public_dataset(store, source=data, metadata=_metadata(data))
    before = _files(store)
    freeze = FormalDatasetReleaseService.freeze
    calls = []

    def fail_on_document(self, dataset_id, **kwargs):
        calls.append(dataset_id)
        if len(calls) == failure:
            raise FormalDatasetError("formal validation failed at requested document")
        return freeze(self, dataset_id, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(FormalDatasetReleaseService, "freeze", fail_on_document)
        for args in (["--review-output", str(tmp_path / "review")], ["--split", "dev"]):
            calls.clear()
            assert main(command + args) == 2
            assert "formal validation failed" in capsys.readouterr().err
            assert len(calls) == failure
            reopened = _curator(home)
            _verify_all(reopened, int(existing))
            assert _files(reopened) == before
    assert not (tmp_path / "review").exists()
    assert not PlatformService(PlatformPaths(home)).formal_datasets.releases.list()

    for _ in range(2):
        assert main([*command, "--split", "dev"]) == 0
        receipt = json.loads(capsys.readouterr().out)
        ledgers = _verify_all(_curator(home), 2 + existing)
        assert len(ledgers) == 1 + existing
        assert receipt["import_digest"] in {ledger.digest for ledger in ledgers}
        assert all(path.read_bytes() == data for path, data in before.items())


def test_rejected_preview_digest_leaves_no_private_artifacts(tmp_path, capsys):
    home = tmp_path / "home"
    store = _curator(home)
    command = ["--home", str(home), *_papers(tmp_path)]
    before = _files(store)
    assert main([*command, "--review-digest", "0" * 64, "--split", "dev"]) == 2
    assert "review digest mismatch" in capsys.readouterr().err
    assert _files(store) == before
    assert not store.releases.list()


def test_concurrent_reimports_share_one_complete_receipt(tmp_path):
    home = tmp_path / "home"
    store = _curator(home)
    payload = json.dumps([_paper("a", "Grass."), _paper("b", "Leaf.")]).encode()
    metadata = _metadata(payload)
    ready = Barrier(3)

    def attempt(_):
        curator = _curator(home)
        ready.wait(timeout=30)
        return import_public_dataset(curator, source=payload, metadata=metadata)

    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(attempt, range(3)))
    (receipt,) = _verify_all(store, 2)
    assert results == [receipt] * 3


def test_failed_install_preserves_existing_versions_and_no_unreceipted_entries(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    store = _curator(home)
    root = store.releases.root
    old = json.dumps([_paper("old", "Rain.")]).encode()
    import_public_dataset(store, source=old, metadata=_metadata(old))
    before = _files(store)
    payload = json.dumps([_paper("x", "Moss."), _paper("y", "Ferns.")]).encode()
    installed = []
    rename = Path.rename

    def fail_at_second_marker(self, target):
        if target.parent == root and target.name.startswith("dataset-release-"):
            if installed:
                # Even the transient first entry already has its pinned receipt.
                receipts = list((root / "public-imports").glob("*.json"))
                pins = {
                    doc["release_id"]
                    for path in receipts
                    for doc in json.loads(path.read_bytes())["documents"]
                }
                assert {item.release_id for item in store.releases.list()} <= pins
                raise OSError("simulated catalog write failure")
            installed.append(target)
        return rename(self, target)

    with monkeypatch.context() as context:
        context.setattr(Path, "rename", fail_at_second_marker)
        with pytest.raises(OSError, match="catalog write failure"):
            import_public_dataset(store, source=payload, metadata=_metadata(payload))
    assert len(installed) == 1
    reopened = _curator(home)
    assert _files(reopened) == before
    _verify_all(reopened, 1)
    import_public_dataset(reopened, source=payload, metadata=_metadata(payload))
    _verify_all(reopened, 3)
    assert all(
        (root / "read-models" / release.release_id / "index.json").is_file()
        for release in reopened.releases.list()
    )


def test_reimport_never_republishes_a_removed_version(tmp_path):
    store = _curator(tmp_path)
    payload = json.dumps([_paper("x", "Moss."), _paper("y", "Ferns.")]).encode()
    result = import_public_dataset(store, source=payload, metadata=_metadata(payload))
    store.remove_from_catalog(result.documents[-1].release_id, actor="fixture")
    before = _files(store)
    with pytest.raises(FormalDatasetError, match="removed"):
        import_public_dataset(store, source=payload, metadata=_metadata(payload))
    assert _files(store) == before
    assert len(store.releases.list()) == 1
