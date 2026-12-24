"""Semantic batches use one live executor and retry only unreviewed cases."""

from __future__ import annotations

import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.authoring.providers import LocalOllamaProvider, ProposalProviderError
from rag_eval.reviews import CaseReviewSource, CaseReviewVerdict
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform import test_artifact_presentation_v2 as artifacts
from tests.rag_eval_platform import test_review_eligibility as fx
from tests.rag_eval_platform.test_case_reviews import _semantic_case

CORRECTNESS = fx.BASE + "/semantic-reviews/answer-correctness"
SUPPORT = fx.BASE + "/semantic-reviews/answer-support"


def _open(home, *, automatic=False):
    service = PlatformService(PlatformPaths(home), automatic_semantic_reviews=automatic)
    return service, TestClient(create_app(service, start_supervisor=False))


def _publish(home, monkeypatch):
    return fx._publish(home, monkeypatch, fx._evaluated(_semantic_case("case-1")))


def _summary(client, axis="correctness"):
    return client.get(fx.BASE + "/reviews/summary").raise_for_status().json()[axis]


def _join(coordinator):
    worker = coordinator._threads[fx.RUN]
    worker.join(timeout=10)
    assert not worker.is_alive()


def _proposal(task):
    verdict = "equivalent" if task == "semantic_answer_adjudication" else "supported"
    return {"verdict": verdict, "reason": "synthetic review"}


@pytest.mark.parametrize(
    ("route", "axis", "manual", "verdict"),
    [
        (CORRECTNESS, "correctness", "/review", "correct"),
        (SUPPORT, "answer_support", "/answer-support-review", "supported"),
    ],
)
@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"verdict": ["private"]}, "verdict"),
        ({"verdict": None}, "verdict"),
        ({"reason": {"private": 1}}, "reason"),
        ({"reason": " \t"}, "reason"),
        ({"reason": "\u2800"}, "reason"),
        ({"reason": "\u034f"}, "reason"),
        ({"reason": "\ufe0f"}, "reason"),
        ({"reason": "\u115f\u1160\u3164\uffa0"}, "reason"),
        ({"reason": "private" + "a" * 3994}, "reason"),
        ({"reason": "\ud800"}, "reason"),
        ("missing", "reason"),
        (RuntimeError("private"), "model"),
    ],
)
def test_invalid_proposal_is_terminal_and_preserves_human_review(
    tmp_path, monkeypatch, route, axis, manual, verdict, bad, reason
):
    service, client = _publish(tmp_path, monkeypatch)
    run = service.run_history.get(fx.RUN)
    folder = service.paths.runs / fx.RUN / "artifact-v2"
    files = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert files
    coordinator = (
        service.semantic_review_coordinator
        if axis == "correctness"
        else service.semantic_support_review_coordinator
    )

    def invalid(*args, task, **kwargs):
        if isinstance(bad, Exception):
            raise bad
        value = _proposal(task)
        if bad == "missing":
            del value["reason"]
        else:
            value.update(bad)
        return value

    monkeypatch.setattr(LocalOllamaProvider, "propose", invalid)
    assert client.post(route).status_code == 202
    _join(coordinator)
    restarted, reader = _open(tmp_path)
    summary = _summary(reader, axis)
    status = summary["batch_status"]
    assert status["state"] == "completed_with_errors"
    assert status["candidate_count"] == status["processed_count"] == 1
    assert status["error_count"] == status["needs_human_count"] == 1
    assert status["adjudicated_count"] == 0
    assert status["completed_at"] and reason in status["detail"].lower()
    assert "private" not in status["detail"]
    assert (
        reader.post(route + "/cancel", params={"batch_id": status["batch_id"]}).json()
        == status
    )
    (entry,) = summary["cases"]
    assert entry["reviewable"] and entry["semantic_reviewable"]
    assert entry["review_revision"] is None
    assert reader.post(fx.CASE + manual, json={"verdict": verdict}).status_code == 200
    assert _summary(reader, axis)["counts"][verdict] == 1
    assert restarted.run_history.get(fx.RUN) == run
    assert {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == files


def test_early_request_does_not_block_automatic_post_run_review(tmp_path, monkeypatch):
    service, client = _open(tmp_path, automatic=True)
    case = fx._evaluated(_semantic_case("case-1"))
    publish = artifacts.ArtifactWriter.publish
    early = []

    def before_publication(writer, *args, **kwargs):
        assert service.run_history.get(fx.RUN).state == "running"
        early.append(client.post(CORRECTNESS))
        return publish(writer, *args, **kwargs)

    calls = []

    def propose(*args, task, **kwargs):
        calls.append(task)
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    monkeypatch.setattr(
        artifacts, "_evaluated_case", lambda **kw: (case.benchmark_case, case)
    )
    monkeypatch.setattr(artifacts.ArtifactWriter, "publish", before_publication)
    artifacts._write_v2_run(service, fx.RUN)
    assert early[0].status_code == 409 and "completed" in early[0].json()["detail"]
    assert not service.case_reviews.review_run_statuses()
    service.supervisor.on_run_completed(fx.RUN)
    _join(service.semantic_review_coordinator)
    _join(service.semantic_support_review_coordinator)
    assert client.post(CORRECTNESS).status_code == 200
    assert sorted(calls) == [
        "semantic_answer_adjudication",
        "semantic_answer_support_adjudication",
    ]
    assert _summary(client)["counts"]["correct"] == 1
    assert _summary(client, "answer_support")["counts"]["supported"] == 1


@pytest.mark.parametrize("route", [CORRECTNESS, SUPPORT])
def test_only_explicit_retry_requeues_a_failed_proposal(tmp_path, monkeypatch, route):
    service, client = _publish(tmp_path, monkeypatch)
    axis = "correctness" if route == CORRECTNESS else "answer_support"
    name = (
        "semantic_review_coordinator"
        if route == CORRECTNESS
        else "semantic_support_review_coordinator"
    )
    calls = []

    def propose(*args, task, **kwargs):
        calls.append(task)
        if len(calls) == 1:
            raise ProposalProviderError("private")
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    assert client.post(route).status_code == 202
    _join(getattr(service, name))
    failed = _summary(client, axis)["batch_status"]
    assert failed["state"] == "completed_with_errors"
    restarted, other = _open(tmp_path, automatic=True)
    coordinator = getattr(restarted, name)
    coordinator.resume_pending()
    assert len(calls) == 1 and _summary(other, axis)["batch_status"] == failed
    assert other.post(route).json() == failed
    assert failed["batch_id"] == 1
    retry = other.post(route, params={"retry_of": failed["batch_id"]})
    assert retry.status_code == 202
    assert retry.json()["batch_id"] == 2
    assert retry.json()["state"] == "queued"
    _join(coordinator)
    final = _summary(client, axis)["batch_status"]
    assert final["state"] == "completed" and final["error_count"] == 0
    assert final["candidate_count"] == final["processed_count"] == 1
    assert client.post(route).status_code == 200
    assert len(calls) == 2


def test_partial_failure_retries_only_the_unresolved_case(tmp_path, monkeypatch):
    service, _ = _open(tmp_path)
    cases = [_semantic_case(f"case-{n}") for n in range(4)]
    coordinator = service.semantic_review_coordinator
    store = service.case_reviews
    calls = []

    def propose(*args, task, **kwargs):
        calls.append(task)
        if len(calls) <= 2:
            return {"verdict": {}, "reason": "bad"}
        if len(calls) == 3:
            return {"verdict": "uncertain", "reason": "manual opinion needed"}
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    monkeypatch.setattr(coordinator, "cases_for_run", lambda _: cases)
    coordinator.schedule(fx.RUN)
    _join(coordinator)
    initial = store.review_run_status(fx.RUN)
    assert initial.state == "completed_with_errors"
    assert initial.processed_count == initial.candidate_count == len(cases)
    assert initial.adjudicated_count == initial.error_count == 2
    assert initial.needs_human_count == 3
    manual = store.append(
        run_id=fx.RUN,
        case_id=cases[0].case_id,
        repetition=1,
        artifact_case_digest=cases[0].case_digest,
        verdict=CaseReviewVerdict.CORRECT,
        source=CaseReviewSource.HUMAN,
        reviewer="fixture",
    )
    coordinator.schedule(fx.RUN, retry_of=initial.batch_id)
    _join(coordinator)
    final = store.review_run_status(fx.RUN)
    assert final.state == "completed"
    assert final.candidate_count == final.processed_count == 1
    assert len(calls) == 5
    records = [
        store.get(fx.RUN, c.case_id, 1, artifact_case_digest=c.case_digest)
        for c in cases
    ]
    assert records[0] == manual
    assert all(len(record.decisions) == 1 for record in records)
    assert records[2].latest.verdict == "needs_review"


@pytest.mark.parametrize("cancel", [False, True])
def test_shared_services_deduplicate_and_cancel_inflight_review(
    tmp_path, monkeypatch, cancel
):
    service, first = _publish(tmp_path, monkeypatch)
    second, other = _open(tmp_path)
    entered, release = Event(), Event()
    calls = []

    def delayed(*args, task, **kwargs):
        calls.append(task)
        entered.set()
        assert release.wait(timeout=15)
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed)
    assert first.post(CORRECTNESS).status_code == 202
    try:
        assert entered.wait(timeout=5)
        duplicate = other.post(CORRECTNESS)
        assert duplicate.status_code == 200 and duplicate.json()["state"] == "running"
        assert other.post(fx.CASE + "/semantic-review", json={}).status_code == 409
        second.semantic_review_coordinator.cancel_pending()
        second.semantic_review_coordinator.resume_pending()
        assert _summary(other)["batch_status"]["state"] == "running"
        if cancel:
            target = {"batch_id": duplicate.json()["batch_id"]}
            assert (
                other.post(CORRECTNESS + "/cancel", params=target).json()["state"]
                == "cancelling"
            )
            retry = first.post(CORRECTNESS)
            assert retry.status_code == 200 and retry.json()["state"] == "cancelling"
    finally:
        release.set()
        for owner in (service, second):
            if fx.RUN in owner.semantic_review_coordinator._threads:
                _join(owner.semantic_review_coordinator)
    assert len(calls) == 1
    summary = _summary(first)
    assert summary["counts"]["correct"] == 1
    assert summary["cases"][0]["review_revision"] == 1
    status = summary["batch_status"]
    assert status["state"] == ("cancelled" if cancel else "completed")
    assert status["candidate_count"] == status["processed_count"] == 1
    assert other.post(CORRECTNESS).status_code == 200
    assert len(calls) == 1


def _process_owner(home, entered, release, exit_at):
    """No process can inherit a monkeypatch or a lock from the test runner."""
    service, client = _open(home)
    reviewer = service.semantic_reviewer

    def delayed(*args, task, **kwargs):
        entered.set()
        assert release.wait(timeout=30)
        if exit_at == "request":
            os._exit(23)
        return _proposal(task)

    def published(*args, **kwargs):
        review(*args, **kwargs)
        os._exit(24)

    if exit_at == "commit":
        review = reviewer.review
        reviewer.review = published
    with patch.object(LocalOllamaProvider, "propose", delayed):
        assert client.post(CORRECTNESS).status_code == 202
        _join(service.semantic_review_coordinator)


@pytest.mark.parametrize(
    ("exit_at", "cancel"),
    [("never", False), ("request", False), ("request", True), ("commit", False)],
)
def test_owner_exit_and_recovery_are_visible_across_processes(
    tmp_path, monkeypatch, exit_at, cancel
):
    _publish(tmp_path, monkeypatch)
    restarted, other = _open(tmp_path, automatic=True)
    coordinator = restarted.semantic_review_coordinator
    ctx = multiprocessing.get_context("spawn")
    entered, release = ctx.Event(), ctx.Event()
    owner = ctx.Process(
        target=_process_owner, args=(tmp_path, entered, release, exit_at)
    )
    calls = []

    def propose(*args, task, **kwargs):
        calls.append(task)
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    owner.start()
    try:
        assert entered.wait(timeout=25)
        duplicate = other.post(CORRECTNESS)
        coordinator.resume_pending()
        coordinator.cancel_pending()
        if cancel:
            stopping = other.post(
                CORRECTNESS + "/cancel",
                params={"batch_id": duplicate.json()["batch_id"]},
            )
            assert stopping.json()["state"] == "cancelling"
    finally:
        release.set()
        owner.join(timeout=15)
        if owner.is_alive():
            owner.terminate()
            owner.join(timeout=5)
    assert owner.exitcode == {"never": 0, "request": 23, "commit": 24}[exit_at]
    assert duplicate.status_code == 200 and duplicate.json()["state"] == "running"
    coordinator.resume_pending()
    assert not calls
    stored = _summary(other)["batch_status"]
    assert stored["processed_count"] <= stored["candidate_count"] == 1
    if exit_at == "request":
        # Automatic restart must not repeat a possibly billed model call.
        assert stored["state"] == ("cancelled" if cancel else "completed_with_errors")
        assert other.post(CORRECTNESS).json() == stored
        retry = other.post(CORRECTNESS, params={"retry_of": stored["batch_id"]})
        assert retry.status_code == 202
        _join(coordinator)
        assert calls == ["semantic_answer_adjudication"]
    else:
        assert stored["state"] == "completed" and stored["processed_count"] == 1
        assert other.post(CORRECTNESS).status_code == 200
    final = _summary(other)
    assert final["counts"]["correct"] == 1
    assert final["cases"][0]["review_revision"] == 1
    assert final["batch_status"]["processed_count"] == 1


def _interrupted_queue(home, cases):
    service, _ = _open(home)
    coordinator = service.semantic_review_coordinator
    coordinator.cases_for_run = lambda _: cases
    calls = 0

    def propose(*args, task, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            os._exit(23)
        return _proposal(task)

    with patch.object(LocalOllamaProvider, "propose", propose):
        coordinator.schedule(fx.RUN)
        _join(coordinator)


def test_restart_continues_unstarted_work_but_ambiguous_call_needs_opt_in(
    tmp_path, monkeypatch
):
    cases = [_semantic_case(f"case-{n}") for n in range(3)]
    owner = multiprocessing.get_context("spawn").Process(
        target=_interrupted_queue, args=(tmp_path, cases)
    )
    owner.start()
    try:
        owner.join(timeout=30)
        assert owner.exitcode == 23
    finally:
        if owner.is_alive():
            owner.terminate()
            owner.join(timeout=5)
    restarted, _ = _open(tmp_path, automatic=True)
    coordinator = restarted.semantic_review_coordinator
    monkeypatch.setattr(coordinator, "cases_for_run", lambda _: cases)
    calls = []
    review = restarted.semantic_reviewer.review

    def record_call(run, case, **kwargs):
        calls.append(case.case_id)
        return review(run, case, **kwargs)

    monkeypatch.setattr(
        LocalOllamaProvider, "propose", lambda *a, task, **kw: _proposal(task)
    )
    monkeypatch.setattr(restarted.semantic_reviewer, "review", record_call)
    coordinator.resume_pending()
    _join(coordinator)
    status = restarted.case_reviews.review_run_status(fx.RUN)
    assert calls == ["case-2"]
    assert status.state == "completed_with_errors"
    assert status.processed_count == status.candidate_count == 3
    assert status.adjudicated_count == 2
    assert status.error_count == status.needs_human_count == 1
    assert not coordinator.schedule(fx.RUN, automatic=True).accepted
    assert not coordinator.schedule(fx.RUN).accepted
    assert coordinator.schedule(fx.RUN, retry_of=status.batch_id).accepted
    _join(coordinator)
    assert calls == ["case-2", "case-1"]
    final = restarted.case_reviews.review_run_status(fx.RUN)
    assert final.state == "completed"
    assert final.processed_count == final.candidate_count == 1


@pytest.mark.parametrize("summary", [True, False])
def test_worker_finishing_mid_read_cannot_pair_old_verdict_with_terminal_status(
    tmp_path, monkeypatch, summary
):
    service, writer = _publish(tmp_path, monkeypatch)
    reader, client = _open(tmp_path)
    release, entered = Event(), Event()

    def delayed(*args, task, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return _proposal(task)

    read = reader.case_reviews.get

    def read_then_finish(*args, **kwargs):
        stale = read(*args, **kwargs)
        release.set()
        _join(service.semantic_review_coordinator)
        return stale

    def view():
        if summary:
            result = _summary(client)
            return result["batch_status"], result["cases"][0]["effective_verdict"]
        result = client.get(fx.CASE + "/reviews").json()["answer_correctness"]
        return result["batch_status"], result["effective_verdict"]

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed)
    monkeypatch.setattr(reader.case_reviews, "get", read_then_finish)
    try:
        assert writer.post(CORRECTNESS).status_code == 202
        assert entered.wait(timeout=5)
        initial, before = view()
    finally:
        release.set()
    assert initial["state"] == "running" and before == "needs_review"
    final, after = view()
    assert final["state"] == "completed" and after == "correct"


def test_worker_start_failure_has_no_owner_and_can_be_retried(tmp_path, monkeypatch):
    from threading import Thread

    service, client = _publish(tmp_path, monkeypatch)
    coordinator = service.semantic_review_coordinator

    def fail_to_start(thread):
        raise RuntimeError("private")

    with monkeypatch.context() as patcher:
        patcher.setattr(Thread, "start", fail_to_start)
        status, accepted = coordinator.schedule(fx.RUN)
    assert not accepted and status.state == "completed_with_errors"
    assert status.completed_at and "private" not in status.detail
    monkeypatch.setattr(
        LocalOllamaProvider, "propose", lambda *a, task, **kw: _proposal(task)
    )
    retry = client.post(CORRECTNESS, params={"retry_of": status.batch_id})
    assert retry.status_code == 202
    _join(coordinator)
    assert _summary(client)["counts"]["correct"] == 1


def test_concurrent_retries_claim_once_while_a_human_can_still_adjudicate(
    tmp_path, monkeypatch
):
    service, client = _publish(tmp_path, monkeypatch)
    second, other = _open(tmp_path)
    entered, release = Event(), Event()
    calls = []

    def propose(*args, task, **kwargs):
        calls.append(task)
        if len(calls) == 1:
            raise ProposalProviderError("temporary failure")
        entered.set()
        assert release.wait(timeout=10)
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", propose)
    assert client.post(CORRECTNESS).status_code == 202
    _join(service.semantic_review_coordinator)
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            retry = {"retry_of": _summary(client)["batch_status"]["batch_id"]}
            pending = [
                pool.submit(c.post, CORRECTNESS, params=retry)
                for c in (client, other) * 3
            ]
            assert entered.wait(timeout=5)
            statuses = sorted(f.result(timeout=5).status_code for f in pending)
            assert statuses == [200] * 5 + [202]
            assert (
                other.post(
                    fx.CASE + "/review", json={"verdict": "incorrect"}
                ).status_code
                == 200
            )
    finally:
        release.set()
        for owner in (service, second):
            if fx.RUN in owner.semantic_review_coordinator._threads:
                _join(owner.semantic_review_coordinator)
    summary = _summary(client)
    assert len(calls) == 2
    assert summary["counts"]["incorrect"] == 1
    assert summary["cases"][0]["effective_source"] == "human"
    assert summary["cases"][0]["review_revision"] == 1
    assert summary["batch_status"]["needs_human_count"] == 0
    assert summary["batch_status"]["processed_count"] == 1


@pytest.mark.parametrize(
    ("route", "axis", "coordinator"),
    [
        (CORRECTNESS, "correctness", "semantic_review_coordinator"),
        (SUPPORT, "answer_support", "semantic_support_review_coordinator"),
    ],
)
def test_simultaneous_fast_failures_need_a_fresh_persisted_retry_id(
    tmp_path, monkeypatch, route, axis, coordinator
):
    service, first = _publish(tmp_path, monkeypatch)
    assert _summary(first, axis)["batch_status"]["batch_id"] is None
    assert first.post(route, params={"retry_of": 0}).status_code == 422
    stale = first.post(route, params={"retry_of": 1})
    assert stale.status_code == 200 and stale.json()["state"] == "not_started"
    calls = []

    def fail(*args, task, **kwargs):
        calls.append(task)
        raise ProposalProviderError("temporary")

    monkeypatch.setattr(LocalOllamaProvider, "propose", fail)

    def synchronized_requests(owners, params):
        ready = Barrier(8)

        def submit(index):
            ready.wait(timeout=10)
            return owners[index % 2][1].post(route, params=params)

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(submit, range(8)))
        for owner, _ in owners:
            worker = getattr(owner, coordinator)
            if fx.RUN in worker._threads:
                _join(worker)
        assert sorted(response.status_code for response in responses) == [200] * 7 + [
            202
        ]
        return {response.json()["batch_id"] for response in responses}

    assert synchronized_requests([(service, first), _open(tmp_path)], {}) == {1}
    failed = _summary(first, axis)["batch_status"]
    assert failed["state"] == "completed_with_errors" and len(calls) == 1
    restarted = [_open(tmp_path, automatic=True), _open(tmp_path)]
    assert synchronized_requests(restarted, {"retry_of": failed["batch_id"]}) == {2}
    final = _summary(first, axis)["batch_status"]
    assert final["batch_id"] == 2 and final["state"] == "completed_with_errors"
    assert (
        final["candidate_count"]
        == final["processed_count"]
        == final["error_count"]
        == 1
    )
    for params in ({}, {"retry_of": 1}, {"retry_of": 3}):
        duplicate = first.post(route, params=params)
        assert duplicate.status_code == 200 and duplicate.json() == final
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("route", "axis", "single", "verdict", "coordinator"),
    [
        (
            CORRECTNESS,
            "correctness",
            "/semantic-review",
            "correct",
            "semantic_review_coordinator",
        ),
        (
            SUPPORT,
            "answer_support",
            "/semantic-answer-support-review",
            "supported",
            "semantic_support_review_coordinator",
        ),
    ],
)
@pytest.mark.parametrize("failure", [False, True])
def test_single_proposal_already_in_flight_prevents_false_batch_errors(
    tmp_path, monkeypatch, route, axis, single, verdict, coordinator, failure
):
    _, first = _publish(tmp_path, monkeypatch)
    second, other = _open(tmp_path)
    entered, release = Event(), Event()
    calls = []

    def delayed(*args, task, **kwargs):
        calls.append(task)
        entered.set()
        assert release.wait(timeout=15)
        if failure and len(calls) == 1:
            raise ProposalProviderError("transient")
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(first.post, fx.CASE + single, json={})
        try:
            assert entered.wait(timeout=5)
            busy = other.post(route)
            assert busy.status_code == 409 and "in progress" in busy.json()["detail"]
            pending = _summary(other, axis)["batch_status"]
            assert pending["state"] == "not_started" and pending["batch_id"] is None
            assert not getattr(second, coordinator)._threads
        finally:
            release.set()
        assert request.result(timeout=5).status_code == (422 if failure else 200)
    start = other.post(route)
    if failure:
        assert start.status_code == 202
        _join(getattr(second, coordinator))
    else:
        assert start.status_code == 200 and start.json()["state"] == "skipped"
    result = _summary(first, axis)
    assert result["counts"][verdict] == result["cases"][0]["review_revision"] == 1
    status = result["batch_status"]
    assert status["error_count"] == status["needs_human_count"] == 0
    assert status["processed_count"] == status["candidate_count"] == int(failure)
    assert len(calls) == 1 + int(failure)


def test_batch_claims_candidate_before_worker_acquires_its_proposal_lock(
    tmp_path, monkeypatch
):
    service, first = _publish(tmp_path, monkeypatch)
    _, other = _open(tmp_path)
    coordinator = service.semantic_review_coordinator
    review = coordinator.reviewer.review
    entered, release = Event(), Event()
    calls = []

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return review(*args, **kwargs)

    def proposal(*args, task, **kwargs):
        calls.append(task)
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", proposal)
    monkeypatch.setattr(coordinator.reviewer, "review", delayed)
    try:
        assert first.post(CORRECTNESS).status_code == 202
        assert entered.wait(timeout=5)
        assert other.post(fx.CASE + "/semantic-review", json={}).status_code == 409
        assert not calls
    finally:
        release.set()
        _join(coordinator)
    assert _summary(other)["batch_status"]["adjudicated_count"] == 1
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("route", "axis", "name"),
    [
        (CORRECTNESS, "correctness", "semantic_review_coordinator"),
        (SUPPORT, "answer_support", "semantic_support_review_coordinator"),
    ],
)
def test_delayed_cancel_cannot_cancel_a_newer_batch(
    tmp_path, monkeypatch, route, axis, name
):
    service, first = _publish(tmp_path, monkeypatch)
    reader, other = _open(tmp_path)
    coordinator = getattr(service, name)
    started = [Event(), Event()]
    finish = [Event(), Event()]
    cancel_started, allow_cancel = Event(), Event()
    calls = []

    def delayed_model(*args, task, **kwargs):
        index = len(calls)
        calls.append(task)
        started[index].set()
        assert finish[index].wait(timeout=15)
        if not index:
            raise ProposalProviderError("temporary")
        return _proposal(task)

    get_run = reader.run_history.get

    def delayed_get(*args, **kwargs):
        cancel_started.set()
        assert allow_cancel.wait(timeout=15)
        return get_run(*args, **kwargs)

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed_model)
    monkeypatch.setattr(reader.run_history, "get", delayed_get)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_pass = first.post(route)
        assert first_pass.status_code == 202
        batch_id = first_pass.json()["batch_id"]
        cancel = route + "/cancel"
        target = {"batch_id": batch_id}
        try:
            assert started[0].wait(timeout=5)
            late = pool.submit(other.post, cancel, params=target)
            assert cancel_started.wait(timeout=5)
            assert first.post(cancel, params=target).json()["state"] == "cancelling"
            finish[0].set()
            _join(coordinator)
            assert _summary(first, axis)["batch_status"]["state"] == "cancelled"
            retry = first.post(route, params={"retry_of": batch_id})
            assert retry.status_code == 202 and retry.json()["batch_id"] != batch_id
            assert started[1].wait(timeout=5)
            allow_cancel.set()
            stale = late.result(timeout=5)
            assert stale.status_code == 200 and stale.json()["state"] == "running"
            assert stale.json()["batch_id"] == retry.json()["batch_id"]
            assert not stale.json()["cancel_requested"]
        finally:
            allow_cancel.set()
            for event in finish:
                event.set()
            _join(coordinator)
    final = _summary(other, axis)["batch_status"]
    assert final["state"] == "completed" and not final["cancel_requested"]
    assert final["adjudicated_count"] == 1 and len(calls) == 2


def test_unavailable_binding_does_not_erase_the_explicit_retry_requirement(
    tmp_path, monkeypatch
):
    service, client = _publish(tmp_path, monkeypatch)
    coordinator = service.semantic_review_coordinator
    calls = []

    def proposal(*args, task, **kwargs):
        calls.append(task)
        if len(calls) == 1:
            raise ProposalProviderError("temporary")
        return _proposal(task)

    monkeypatch.setattr(LocalOllamaProvider, "propose", proposal)
    assert client.post(CORRECTNESS).status_code == 202
    _join(coordinator)
    failed = _summary(client)["batch_status"]
    retry = {"retry_of": failed["batch_id"]}
    with monkeypatch.context() as disabled:
        disabled.setattr(
            coordinator.reviewer, "automatically_available", lambda: (False, "disabled")
        )
        assert client.post(CORRECTNESS, params=retry).status_code == 409
    assert client.post(CORRECTNESS).json() == failed
    assert len(calls) == 1
    assert client.post(CORRECTNESS, params=retry).status_code == 202
    _join(coordinator)
    assert _summary(client)["batch_status"]["state"] == "completed"
    assert len(calls) == 2


def test_single_completing_during_admission_is_counted_only_in_the_case_ledger(
    tmp_path, monkeypatch
):
    _, first = _publish(tmp_path, monkeypatch)
    second, other = _open(tmp_path)
    coordinator = second.semantic_review_coordinator
    entered, release, stored = Event(), Event(), Event()
    calls = []

    def delayed(*args, task, **kwargs):
        calls.append(task)
        entered.set()
        assert release.wait(timeout=10)
        return _proposal(task)

    def single():
        try:
            return first.post(fx.CASE + "/semantic-review", json={})
        finally:
            stored.set()

    select = coordinator.cases_for_run

    def publish_during_selection(run_id):
        cases = select(run_id)
        release.set()
        assert stored.wait(timeout=5)
        return cases

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed)
    monkeypatch.setattr(coordinator, "cases_for_run", publish_during_selection)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(single)
        try:
            assert entered.wait(timeout=5)
            skipped = other.post(CORRECTNESS)
            assert skipped.status_code == 200 and skipped.json()["state"] == "skipped"
        finally:
            release.set()
        assert request.result(timeout=5).status_code == 200
    summary = _summary(other)
    assert summary["counts"]["correct"] == summary["cases"][0]["review_revision"] == 1
    status = summary["batch_status"]
    assert (
        status["error_count"]
        == status["candidate_count"]
        == status["processed_count"]
        == 0
    )
    assert len(calls) == 1
