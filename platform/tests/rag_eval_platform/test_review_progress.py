"""An idle workbench polls for changes without rereading any Artifact files."""

import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.reviews import SemanticReviewRunState, SemanticReviewRunStatus
from rag_eval.runs import artifacts
from tests.rag_eval_platform.test_review_overlay_api import _service_with_run

BASE = "/api/v1/runs/run-1"
PROGRESS = BASE + "/reviews/progress"


def _revision(client):
    response = client.get(PROGRESS).raise_for_status()
    assert response.headers["cache-control"] == "no-store"
    value = response.json()
    assert set(value) == {"run_id", "revision"}
    assert value["run_id"] == "run-1"
    return value["revision"]


def test_polling_uses_neither_a_case_scan_nor_a_decision_as_a_score(tmp_path):
    service = _service_with_run(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    assert client.get("/api/v1/runs/unpublished/reviews/progress").status_code == 404
    with patch.object(
        artifacts, "_directory_hashes", wraps=artifacts._directory_hashes
    ) as scan:
        initial = _revision(client)
        assert all(_revision(client) == initial for _ in range(3))
        assert not scan.called
        client.get(BASE + "/reviews/summary").raise_for_status()
        assert scan.called
        scan.reset_mock()
        for store in (service.case_reviews, service.answer_support_reviews):
            store.save_review_run_status(
                SemanticReviewRunStatus(
                    run_id="run-1",
                    state=SemanticReviewRunState.COMPLETED,
                    candidate_count=1,
                    processed_count=1,
                )
            )
            new = _revision(client)
            assert new != initial and not scan.called
            initial = new
    for path, verdict in (
        ("review", "correct"),
        ("answer-support-review", "supported"),
        ("review", "incorrect"),
    ):
        client.post(
            BASE + "/cases/case-1/" + path, json={"verdict": verdict, "note": "private"}
        ).raise_for_status()
        new = _revision(client)
        assert new != initial and _revision(client) == new
        initial = new
    assert (
        client.get(BASE + "/reviews/summary").json()["correctness"]["counts"][
            "incorrect"
        ]
        == 1
    )


def test_two_decisions_with_identical_directory_timestamps_are_distinguishable(tmp_path):
    service = _service_with_run(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    directory = service.case_reviews.root / "run-1"
    revisions = []
    for verdict in ("correct", "incorrect", "correct"):
        client.post(
            BASE + "/cases/case-1/review", json={"verdict": verdict}
        ).raise_for_status()
        # Simulate an ordinary filesystem with only second-resolution timestamps.
        os.utime(directory, (1700000000, 1700000000))
        revisions.append(_revision(client))
    assert len(set(revisions)) == 3


def test_unwritable_progress_hint_does_not_undo_a_published_decision(tmp_path):
    service = _service_with_run(tmp_path)
    client = TestClient(create_app(service, start_supervisor=False))
    initial = _revision(client)
    with patch("rag_eval.reviews.atomic_write_bytes", side_effect=OSError("full")):
        result = client.post(BASE + "/cases/case-1/review", json={"verdict": "correct"})
    assert result.raise_for_status().json()["latest"]["revision"] == 1
    assert initial != _revision(client)
    assert client.get(BASE + "/reviews/summary").json()["correctness"]["counts"]["correct"] == 1
