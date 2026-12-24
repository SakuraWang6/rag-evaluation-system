"""Explicitly select active approved questions without mutating review history."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.rag_eval_platform.test_publication_recovery import (
    _approve,
    _interrupt_rename,
    _publication,
    _start,
)


def _successor(home: Path):
    platform, client, dataset_id, target = _start(home)
    old_case = _approve(platform, client, dataset_id, target)
    authoring = platform.authoring
    dataset = authoring.get(dataset_id)
    _, successor = authoring.workflow.create_target_revision(
        dataset,
        target_id=target.target_id,
        reviewer="editor",
        reason="correct target scope",
    )
    authoring.workflow.batch_admit_targets(
        dataset,
        target_ids=[successor.target_id],
        reviewer="peer",
        reason="verified scope",
    )
    new_case = _approve(
        platform, client, dataset_id, successor, question="表格中记录的延迟具体是多少？"
    )
    return platform, client, dataset_id, old_case, new_case, successor


def test_superseded_approval_requires_an_explicit_verified_selection(
    tmp_path: Path,
) -> None:
    platform, client, dataset_id, old_case, new_case, successor = _successor(tmp_path)
    url, request = _publication(dataset_id)
    root = url.removesuffix("/formal-releases")
    approved = client.get(f"{root}/approved").json()
    assert {item["case_id"] for item in approved} == {old_case, new_case}
    history = platform.formal_datasets.ledger.case_history(dataset_id, old_case)
    implicit = client.post(url, json=request)
    assert implicit.status_code == 422, implicit.text
    plan = client.get(f"{root}/publication-plan").json()
    members = {item["case_id"]: item for item in plan["members"]}
    assert plan["eligible_case_ids"] == [new_case]
    assert members[old_case]["reason"] == "superseded"
    assert members[old_case]["successor_target_id"] == successor.target_id
    assert members[old_case]["replacement_case_ids"] == [new_case]
    assert members[new_case]["eligible"] is True
    confirm = {
        **request,
        "selection_digest": plan["selection_digest"],
        "case_ids": [new_case],
    }
    invalid = client.post(url, json={**confirm, "case_ids": [old_case, new_case]})
    assert invalid.status_code == 409
    assert (
        old_case in invalid.json()["detail"]
        and "superseded" in invalid.json()["detail"]
    )
    assert not platform.formal_datasets.releases.list()
    result = client.post(url, json=confirm)
    assert result.status_code == 201, result.text
    assert result.json()["case_ids"] == [new_case]
    release = platform.formal_datasets.releases.get(result.json()["release_id"])
    assert [item.case_id for item in release.cases] == [new_case]
    assert (
        len(platform.formal_datasets.resolve_native_benchmark(release.release_id).cases)
        == 1
    )
    assert client.get(f"{root}/approved").json() == approved
    assert platform.formal_datasets.ledger.case_history(dataset_id, old_case) == history
    assert client.post(url, json=confirm).json() == result.json()


def test_confirmed_selection_binds_the_approval_set_across_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform, client, dataset_id, _, new_case, successor = _successor(tmp_path)
    url, request = _publication(dataset_id)
    plan_url = url.removesuffix("/formal-releases") + "/publication-plan"
    plan = client.get(plan_url).json()
    confirm = {
        **request,
        "selection_digest": plan["selection_digest"],
        "case_ids": [new_case],
    }
    with monkeypatch.context() as fault:
        _interrupt_rename(fault, lambda p: p.parent.name == "source-snapshots")
        with pytest.raises(OSError, match="interrupted"):
            client.post(url, json=confirm)
    _approve(
        platform, client, dataset_id, successor, question="响应延迟在表中写作多少？"
    )
    latest = client.get(plan_url).json()
    assert latest["selection_digest"] != plan["selection_digest"]
    assert client.post(url, json=confirm).status_code == 409
    refreshed = {**confirm, "selection_digest": latest["selection_digest"]}
    assert client.post(url, json=refreshed).status_code == 409
    assert not platform.formal_datasets.releases.list()
    result = client.post(url, json={**refreshed, "release_version": "2.0"})
    assert result.status_code == 201, result.text
    assert result.json()["case_ids"] == [new_case]


def test_excluding_superseded_cases_keeps_earlier_frozen_release_and_pins(
    tmp_path: Path,
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    old_case = _approve(platform, client, dataset_id, target)
    formal = platform.formal_datasets
    original = formal.freeze(
        dataset_id, release_version="previous", case_ids=(old_case,), actor="publisher"
    )
    before = formal.resolve_native_benchmark(original.release_id)
    authoring = platform.authoring
    dataset = authoring.get(dataset_id)
    authoring.workflow.create_target_revision(
        dataset,
        target_id=target.target_id,
        reviewer="editor",
        reason="pending correction",
    )
    url, request = _publication(dataset_id)
    plan_url = url.removesuffix("/formal-releases") + "/publication-plan"
    pending = client.get(plan_url).json()
    assert pending["members"][0]["replacement_case_ids"] == []
    assert pending["eligible_case_ids"] == []
    rejected = client.post(
        url,
        json={**request, "case_ids": [old_case], "selection_digest": pending["selection_digest"]},
    )
    assert rejected.status_code == 409
    assert old_case in rejected.json()["detail"] and "superseded" in rejected.json()["detail"]
    assert formal.releases.get(original.release_id) == original
    assert formal.resolve_native_benchmark(original.release_id) == before


def test_approval_selection_refuses_partial_unknown_empty_or_duplicate_requests(
    tmp_path: Path,
) -> None:
    _, client, dataset_id, _, new_case, _ = _successor(tmp_path)
    url, request = _publication(dataset_id)
    plan = client.get(url.removesuffix("/formal-releases") + "/publication-plan").json()
    digest = plan["selection_digest"]
    for invalid in (
        {"case_ids": [new_case]},
        {"selection_digest": digest},
        {"selection_digest": digest, "case_ids": []},
    ):
        result = client.post(url, json={**request, **invalid})
        assert result.status_code == 422, result.text
    for invalid in (
        {"selection_digest": digest, "case_ids": [new_case, new_case]},
        {"selection_digest": digest, "case_ids": ["other"]},
    ):
        result = client.post(url, json={**request, **invalid})
        assert result.status_code == 409, result.text


def test_publish_requires_confirmed_members_even_when_all_are_current(
    tmp_path: Path,
) -> None:
    platform, client, dataset_id, target = _start(tmp_path)
    _approve(platform, client, dataset_id, target)
    url, request = _publication(dataset_id)
    missing = client.post(url, json=request)
    assert missing.status_code == 422, missing.text
    assert {failure["loc"][-1] for failure in missing.json()["detail"]} == {
        "selection_digest", "case_ids"
    }
    assert not platform.formal_datasets.releases.list(include_removed=True)
