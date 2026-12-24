"""Retry real review and publication requests across durable file boundaries."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.models import DiscoveryMethod
from rag_eval.datasets.formal import FormalDatasetError
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx, verified_quality_decision


def _open(home: Path):
    platform = PlatformService(PlatformPaths(home), product_enabled=True)
    client = TestClient(create_app(platform, start_supervisor=False))
    return platform, client


def _start(home: Path):
    platform, client = _open(home)
    authoring = platform.authoring
    assert authoring is not None
    dataset_id = authoring.upload_docx(
        filename="latency.docx", payload=mini_docx()
    ).authoring_dataset_id
    targets = authoring.workflow.discover_targets(
        authoring.analyze(dataset_id), provider=DiscoveryMethod.RULE
    )
    target = next(
        t for t in targets if t.capability == "table_lookup" and t.generation_eligible
    )
    return platform, client, dataset_id, target


def _propose(
    platform, client, dataset_id, target, question="延迟指标对应的数值是多少？"
):
    root = f"/api/v1/authoring/datasets/{dataset_id}/candidates"
    created = client.post(
        root, json={"editor": "writer", "target_id": target.target_id, "question": question}
    )
    assert created.status_code == 201, created.text
    candidate = created.json()["candidate_id"]
    url = f"{root}/{candidate}"
    resolved = client.post(
        f"{url}/resolve",
        json={
            "editor": "writer",
            "expected_candidate_version": 1,
            "resolution": {
                "answer_kind": "text",
                "canonical_answer": "42 ms",
                "evidence": [{"source_object_id": target.primary_object_ids[0]}],
            },
        },
    )
    assert resolved.json()["state"] == "review_required", resolved.text
    authoring = platform.authoring
    decision = verified_quality_decision(
        authoring, authoring.get(dataset_id), candidate
    )
    return f"{url}/review", {
        "expected_candidate_version": resolved.json()["version"],
        "decision": "accept",
        "reviewer": "curator",
        "quality_decision": decision.model_dump(mode="json"),
    }


def _interrupt_rename(monkeypatch, matches) -> None:
    replace = os.replace

    def interrupted(source, dest):
        if matches(Path(dest)):
            raise OSError("simulated interrupted publication")
        replace(source, dest)

    monkeypatch.setattr(os, "replace", interrupted)


@pytest.mark.parametrize(
    "boundary", ["approved", "approvals", "reviews", "events", "candidates"]
)
def test_approval_replay_restores_review_and_membership_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    review, request = _propose(platform, client, dataset_id, target)
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda p: p.parent.name == boundary)
        with pytest.raises(OSError, match="interrupted"):
            client.post(review, json=request)

    restored, after = _open(tmp_path)
    before = after.get(review.removesuffix("/review"))
    assert before.json()["state"] == "approved", before.text
    response = after.post(review, json=request)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "approved"
    root = f"/api/v1/authoring/datasets/{dataset_id}"
    members = after.get(f"{root}/approved").json()
    assert [m["candidate_id"] for m in members] == [response.json()["candidate_id"]]
    assert len(after.get(f"{root}/reviews").json()) == 1
    ledger = restored.authoring.workflow.ledger
    assert len(ledger.list_reviews(dataset_id)) == 4
    assert len(ledger.list_approvals(dataset_id)) == 2
    assert (
        after.post(review, json={**request, "reviewer": "another"}).status_code == 409
    )


def _approve(platform, client, dataset_id, target, **kwargs):
    url, request = _propose(platform, client, dataset_id, target, **kwargs)
    approved = client.post(url, json=request)
    assert approved.status_code == 200, approved.text
    return "case-" + approved.json()["candidate_id"].removeprefix("candidate-")


def _publication(dataset_id):
    return f"/api/v1/authoring/datasets/{dataset_id}/formal-releases", {
        "display_name": "Latency",
        "release_version": "1.0",
        "actor": "publisher",
    }


def _confirmed(client, dataset_id):
    url, request = _publication(dataset_id)
    plan = client.get(f"/api/v1/authoring/datasets/{dataset_id}/publication-plan")
    assert plan.status_code == 200, plan.text
    return url, {
        **request,
        "case_ids": plan.json()["eligible_case_ids"],
        "selection_digest": plan.json()["selection_digest"],
    }


def test_publish_replay_has_one_release_and_no_self_parent(tmp_path: Path) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    case_id = _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    first = client.post(url, json=request)
    assert first.status_code == 201, first.text
    restored, after = _open(tmp_path)
    replay = after.post(url, json={**request, "release_version": " 1.0 "})
    assert replay.status_code == 201, replay.text
    assert first.json() == replay.json()
    formal = restored.formal_datasets
    (release,) = formal.releases.list(include_removed=True)
    assert release.release_id == first.json()["release_id"]
    assert release.parent_release_id is None
    assert [case.case_id for case in release.cases] == [case_id]
    assert len(list((formal.releases.root / "source-snapshots").glob("*.docx"))) == 1
    assert len(formal.resolve_native_benchmark(release.release_id).cases) == 1


def test_publication_rejects_a_changed_selection_after_snapshot_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    first_case = _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda p: p.parent.name == "source-snapshots")
        with pytest.raises(OSError, match="interrupted"):
            client.post(url, json=request)

    restored, after = _open(tmp_path)
    second_case = _approve(
        restored, after, dataset_id, target, question="表中的响应延迟为多少毫秒？"
    )
    conflict = after.post(url, json=request)
    assert conflict.status_code == 409, conflict.text
    assert restored.formal_datasets.releases.list(include_removed=True) == []
    assert restored.authoring.get(dataset_id).state.value == "approved"
    _, refreshed = _confirmed(after, dataset_id)
    assert after.post(url, json=refreshed).status_code == 409
    published = after.post(url, json={**refreshed, "release_version": "2.0"})
    assert published.status_code == 201, published.text
    formal = restored.formal_datasets
    (release,) = formal.releases.list()
    assert {case.case_id for case in release.cases} == {first_case, second_case}
    assert len(formal.resolve_native_benchmark(release.release_id).cases) == 2
    for name in ("canonical-snapshots", "source-snapshots", "payload-snapshots"):
        assert len(list((formal.releases.root / name).iterdir())) == 1


@pytest.mark.parametrize(
    "changed",
    [
        {"display_name": "Other"},
        {"actor": "different"},
        {"quality_profile": "successor_pilot"},
        {"known_p0_regressions": ["late"]},
    ],
)
def test_frozen_version_rejects_changed_inputs_before_another_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda p: p.parent.name == "releases")
        with pytest.raises(OSError, match="interrupted"):
            client.post(url, json=request)
    restored, after = _open(tmp_path)
    conflict = after.post(url, json={**request, **changed})
    assert conflict.status_code == 409, conflict.text
    assert not restored.formal_datasets.releases.list()
    assert not (restored.formal_datasets.releases.root / "source-snapshots").exists()
    original = after.post(url, json=request)
    assert original.status_code == 201, original.text
    assert len(restored.formal_datasets.releases.list()) == 1


@pytest.mark.parametrize(
    "boundary",
    [
        "canonical-snapshots",
        "source-snapshots",
        "payload-snapshots",
        "catalog",
        "catalog_committed",
        "workspace",
        "response",
    ],
)
def test_retry_after_freeze_snapshot_catalog_or_response_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    case_id = _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    releases = platform.formal_datasets.releases
    workspace = platform.authoring.store.workspace(dataset_id)
    replace = os.replace

    def interrupt(source, destination):
        path = Path(destination)
        catalog = path.parent == releases.root and path.name.startswith(
            "dataset-release-"
        )
        closing = path == workspace / "authoring.json"
        if (
            boundary == "catalog"
            and catalog
            or boundary == "workspace"
            and closing
            or path.parent.name == boundary
        ):
            raise OSError("power loss")
        replace(source, destination)
        if (
            boundary == "catalog_committed"
            and catalog
            or boundary == "response"
            and closing
        ):
            raise OSError("lost acknowledgement")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="power loss|lost acknowledgement"):
            client.post(url, json=request)
    frozen = releases.list()
    if not frozen:
        assert not any((releases.root / "source-snapshots").glob("*.docx"))

    restored, after = _open(tmp_path)
    if frozen:
        assert restored.authoring.get(dataset_id).state.value == "formal_released"
    replay = after.post(url, json=request)
    assert replay.status_code == 201, replay.text
    formal = restored.formal_datasets
    (release,) = formal.releases.list(include_removed=True)
    assert replay.json()["release_id"] == release.release_id
    if frozen:
        assert frozen == [release]
    assert restored.authoring.get(dataset_id).formal_release_ids == [release.release_id]
    assert len(formal.ledger.list_approvals(dataset_id)) == 2
    assert (
        len(
            [
                event
                for event in formal.ledger.list_events(dataset_id)
                if event.event_type == "release_frozen"
            ]
        )
        == 1
    )
    assert [case.case_id for case in release.cases] == [case_id]
    assert len(formal.resolve_native_benchmark(release.release_id).cases) == 1
    assert formal.rebuild(release.release_id).reproducible


def test_publication_verifies_staged_source_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    replace = os.replace

    def corrupt_staged_docx(src, dest):
        replace(src, dest)
        if Path(dest).parent.name == "source-snapshots":
            with Path(dest).open("ab") as stream:
                stream.write(b"valid zip, wrong digest")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", corrupt_staged_docx)
        rejected = client.post(url, json=request)
        assert rejected.status_code == 400, rejected.text
        assert "source" in rejected.json()["detail"].lower()
    assert not platform.formal_datasets.releases.list()
    assert client.post(url, json=request).status_code == 201


def test_committed_replay_checks_originals_without_rewriting_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    first = client.post(url, json=request)
    assert first.status_code == 201, first.text
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda p: p.parent.name.endswith("-snapshots"))
        again = client.post(url, json=request)
        assert again.status_code == 201, again.text
        assert again.json() == first.json()
    source = platform.formal_datasets.releases.source_snapshot(
        first.json()["release_id"]
    )
    source.write_bytes(b"damaged")
    assert client.post(url, json=request).status_code == 400
    assert source.read_bytes() == b"damaged"
    source.unlink()
    assert client.post(url, json=request).status_code == 400
    assert not source.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_hard_exit_at_catalog_boundary_recovers_only_its_own_files(
    tmp_path: Path, committed: bool
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    other = platform.formal_datasets.releases.root / "source-snapshots" / "other.docx"
    other.parent.mkdir()
    other.write_bytes(b"belongs to another publisher")
    # A real process exit bypasses ExitStack and TemporaryDirectory cleanups.
    crash = """
import json, os, sys
from pathlib import Path
from fastapi.testclient import TestClient
from rag_eval.api import create_app
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths

platform = PlatformService(PlatformPaths(Path(sys.argv[1])), product_enabled=True)
client = TestClient(create_app(platform, start_supervisor=False))
replace = os.replace
def interrupted(src, dest):
    if Path(dest).parent == platform.formal_datasets.releases.root:
        if json.loads(sys.argv[4]):
            replace(src, dest)
        os._exit(77)
    replace(src, dest)

os.replace = interrupted
client.post(sys.argv[2], json=json.loads(sys.argv[3]))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            crash,
            str(tmp_path),
            url,
            json.dumps(request),
            json.dumps(committed),
        ],
        check=False,
        timeout=30,
    )
    assert result.returncode == 77
    restored, after = _open(tmp_path)
    releases = restored.formal_datasets.releases
    assert not list(releases.root.glob(".prepare-*"))
    assert not list(releases.root.glob(".dataset-release-*.tmp"))
    assert other.read_bytes() == b"belongs to another publisher"
    assert len(releases.list()) == int(committed)
    assert len(list(other.parent.glob("*.docx"))) == int(committed) + 1
    assert after.post(url, json=request).status_code == 201
    assert len(releases.list()) == 1


@pytest.mark.parametrize("list_before_delete", [False, True])
def test_published_archive_listing_and_deletion_leave_release_intact(
    tmp_path: Path, list_before_delete: bool
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    release_id = client.post(url, json=request).json()["release_id"]
    root = f"/api/v1/authoring/datasets/{dataset_id}"
    formal = platform.formal_datasets
    release = formal.releases.get(release_id)
    archive = client.post(f"{root}/archive")
    assert archive.status_code == 200 and archive.json()["state"] == "archived"
    workspace = platform.authoring.store.workspace(dataset_id)
    before = {
        path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()
    }
    if list_before_delete:
        for _ in range(2):
            rows = client.get("/api/v1/authoring/datasets").json()
            assert rows == [archive.json()]
        assert before == {
            path: path.read_bytes() for path in workspace.rglob("*") if path.is_file()
        }
    assert formal.rebuild(release_id).reproducible
    assert client.post(url, json=request).status_code == 409
    assert client.get(root).json() == archive.json()
    assert client.delete(root).status_code == 204
    assert not workspace.exists()
    assert formal.releases.get(release_id) == release
    assert len(formal.resolve_native_benchmark(release_id).cases) == 1
    with pytest.raises(FormalDatasetError, match="rebuild.*authoring workspace"):
        formal.rebuild(release_id)
    assert not workspace.exists()


def test_manual_case_and_revised_gold_have_independent_editors(tmp_path: Path) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    root = f"/api/v1/authoring/datasets/{dataset_id}/candidates"
    question = {"target_id": target.target_id, "question": "延迟指标对应的数值是多少？"}
    created = client.post(root, json={**question, "editor": "  writer  "})
    assert created.status_code == 201, created.text
    candidate = created.json()["candidate_id"]
    url = f"{root}/{candidate}"
    answer = {
        "answer_kind": "text",
        "canonical_answer": "42 ms",
        "evidence": [{"source_object_id": target.primary_object_ids[0]}],
    }
    authoring = platform.authoring
    dataset = authoring.get(dataset_id)
    version = created.json()["version"]
    for editor, values in [("first", []), ("second", ["42 milliseconds"])]:
        result = client.post(
            f"{url}/resolve",
            json={
                "expected_candidate_version": version,
                "editor": f" {editor} ",
                "resolution": {**answer, "accepted_values": values},
            },
        )
        assert result.status_code == 200, result.text
        version = result.json()["version"]
        decision = verified_quality_decision(authoring, dataset, candidate)
        review = {
            "expected_candidate_version": version,
            "decision": "accept",
            "quality_decision": decision.model_dump(mode="json"),
        }
        for identity in ["writer", editor]:
            denied = client.post(f"{url}/review", json={**review, "reviewer": identity})
            assert denied.status_code == 400, denied.text
            assert "author cannot approve" in denied.text
    accepted = client.post(f"{url}/review", json={**review, "reviewer": "curator"})
    assert accepted.status_code == 200, accepted.text
    path, payload = _confirmed(client, dataset_id)
    assert client.post(path, json=payload).status_code == 201
    ledger = authoring.workflow.ledger
    case_id = ledger.case_id_for_candidate(candidate)
    assert ledger.current_case(dataset_id, case_id).actor == "writer"
    assert ledger.current_gold(dataset_id, ledger.gold_id_for_case(case_id)).actor == "second"


def test_manual_resolution_cannot_claim_a_model_as_provenance(tmp_path: Path) -> None:
    _, client, dataset_id, target = _start(tmp_path)
    root = f"/api/v1/authoring/datasets/{dataset_id}/candidates"
    question = {"target_id": target.target_id, "question": "延迟是多少毫秒？"}
    assert client.post(root, json=question).status_code == 422
    assert client.post(root, json={**question, "editor": "  "}).status_code == 422
    created = client.post(root, json={**question, "editor": "writer"}).json()
    url = f"{root}/{created['candidate_id']}"
    request = {
        "expected_candidate_version": created["version"],
        "resolution": {
            "answer_kind": "text",
            "canonical_answer": "42 ms",
            "evidence": [{"source_object_id": target.primary_object_ids[0]}],
            "resolution_method": "ollama",
            "provider_metadata": {"actor": "other"},
        },
    }
    assert client.post(f"{url}/resolve", json=request).status_code == 422
    response = client.post(f"{url}/resolve", json={**request, "editor": "editor"})
    assert response.status_code == 422, response.text
    changed = client.post(
        f"{url}/review",
        json={
            "decision": "edit",
            "reviewer": "other",
            "expected_candidate_version": created["version"],
            "edited_resolution": request["resolution"],
        },
    )
    assert changed.status_code == 400, changed.text
    assert client.get(url).json() == created


@pytest.mark.parametrize("folder", ["cases", "gold"])
def test_missing_authorship_cannot_be_recreated_from_candidate(
    tmp_path: Path, folder: str
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    review, request = _propose(platform, client, dataset_id, target)
    url = review.removesuffix("/review")
    before = client.get(url).json()
    workspace = platform.authoring.store.workspace(dataset_id)
    records = workspace / "ledger" / folder
    records.rename(tmp_path / "lost")
    edited = client.post(
        review,
        json={
            "expected_candidate_version": request["expected_candidate_version"],
            "decision": "edit",
            "edited_question": "延迟指标以毫秒计的数值是多少？",
            "reviewer": "other",
        },
    )
    assert edited.status_code == 400, edited.text
    assert client.get(url).json() == before
    assert not list(records.rglob("*.json"))


@pytest.mark.parametrize("existing_parent", [False, True])
def test_interrupted_release_pins_its_original_parent_after_another_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_parent: bool
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _confirmed(client, dataset_id)
    parent = None
    if existing_parent:
        original = client.post(url, json={**request, "release_version": "0.5"})
        assert original.status_code == 201, original.text
        parent = original.json()["release_id"]
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda path: path.parent.name == "releases")
        with pytest.raises(OSError, match="interrupted"):
            client.post(url, json=request)

    _, second = _open(tmp_path)
    newer = second.post(url, json={**request, "release_version": "2.0"})
    assert newer.status_code == 201, newer.text
    restored, after = _open(tmp_path)
    retry = after.post(url, json=request)
    assert retry.status_code == 201, retry.text
    releases = restored.formal_datasets.releases
    assert releases.get(retry.json()["release_id"]).parent_release_id == parent
    assert releases.get(newer.json()["release_id"]).parent_release_id == parent
    assert after.post(url, json=request).json() == retry.json()
    assert len(releases.list()) == 2 + int(existing_parent)


def test_one_publication_reads_each_immutable_revision_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    cases = {
        _approve(
            platform, client, dataset_id, target,
            question=f"第{n}次核验中，延迟指标对应的数值是多少？",
        )
        for n in range(4)
    }
    url, request = _confirmed(client, dataset_id)
    reads: Counter[Path] = Counter()
    scanned: Counter[Path] = Counter()
    io_open = io.open

    def measure_enumeration(enumerate_files):
        def enumerate_directory(folder="."):
            if isinstance(folder, (Path, str)) and Path(folder).name == "gold":
                scanned[Path(folder)] += 1
            return enumerate_files(folder)

        return enumerate_directory

    def counted(file, mode="r", *args, **kwargs):
        if (
            "r" in mode and isinstance(file, Path)
            and file.suffix == ".json" and file.parent.parent.name in {"cases", "gold"}
        ):
            reads[file] += 1
        return io_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as probe:
        probe.setattr(io, "open", counted)
        probe.setattr(os, "scandir", measure_enumeration(os.scandir))
        probe.setattr(os, "listdir", measure_enumeration(os.listdir))
        published = client.post(url, json=request)
    assert published.status_code == 201, published.text
    release = platform.formal_datasets.releases.get(published.json()["release_id"])
    assert {item.case_id for item in release.cases} == cases
    assert {path.parent.parent.name for path in reads} == {"cases", "gold"}
    assert max(reads.values()) == 1
    # Preflight and freeze each select one consistent set of current Gold.
    assert 0 < sum(scanned.values()) <= 2


def test_aborted_first_gold_cannot_block_an_unrelated_approved_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    selected = _approve(platform, client, dataset_id, target)
    root = f"/api/v1/authoring/datasets/{dataset_id}/candidates"
    draft = client.post(
        root,
        json={
            "target_id": target.target_id,
            "editor": "writer",
            "question": "表中的响应延迟为多少毫秒？",
        },
    ).json()
    proposal = f"{root}/{draft['candidate_id']}"
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda path: path.parent.name == ".pending")
        with pytest.raises(OSError, match="interrupted"):
            client.post(
                f"{proposal}/resolve",
                json={
                    "expected_candidate_version": draft["version"],
                    "editor": "resolver",
                    "resolution": {
                        "answer_kind": "text",
                        "canonical_answer": "42 ms",
                        "evidence": [{"source_object_id": target.primary_object_ids[0]}],
                    },
                },
            )
    restored, after = _open(tmp_path)
    assert after.get(proposal).json() == draft
    url, request = _confirmed(after, dataset_id)
    assert request["case_ids"] == [selected]
    published = after.post(url, json=request)
    assert published.status_code == 201, published.text
    release = restored.formal_datasets.releases.get(published.json()["release_id"])
    assert [case.case_id for case in release.cases] == [selected]
