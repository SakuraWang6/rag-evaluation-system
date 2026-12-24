"""Retry real review and publication requests across durable file boundaries."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rag_eval.api import create_app
from rag_eval.authoring.models import DiscoveryMethod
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
        root, json={"target_id": target.target_id, "question": question}
    )
    assert created.status_code == 201, created.text
    candidate = created.json()["candidate_id"]
    url = f"{root}/{candidate}"
    resolved = client.post(
        f"{url}/resolve",
        json={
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
