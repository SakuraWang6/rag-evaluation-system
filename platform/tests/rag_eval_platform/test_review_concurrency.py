"""A successful response must survive races, file replacement and a restart."""

import asyncio
import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from httpx import ASGITransport, AsyncClient

from rag_eval import reviews
from rag_eval.authoring.providers import LocalOllamaProvider
from rag_eval.reviews import (
    AnswerSupportReviewStore,
    AnswerSupportVerdict,
    CaseReviewSource,
    CaseReviewStore,
    CaseReviewVerdict,
)
from tests.rag_eval_platform import test_artifact_presentation_v2 as fx

BASE = "/api/v1/runs/run-1"
CASE = BASE + "/cases/case-1"
DIGEST = "sha256:" + "b" * 64


def _client(home):
    service = fx.PlatformService(fx.PlatformPaths(home))
    app = fx.create_app(service, start_supervisor=False)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 4, 8])
@pytest.mark.parametrize(
    "path,axis,summary_axis,verdicts",
    [
        ("/review", "answer_correctness", "correctness", ["correct", "incorrect"]),
        (
            "/answer-support-review",
            "answer_support",
            "answer_support",
            ["supported", "unsupported"],
        ),
    ],
)
async def test_concurrent_review_receipts_survive_restart(
    tmp_path, count, path, axis, summary_axis, verdicts
):
    service = fx.PlatformService(fx.PlatformPaths(tmp_path))
    root = fx._write_v2_run(service) / "artifact-v2"
    files = {item: item.read_bytes() for item in root.rglob("*") if item.is_file()}
    assert files
    async with _client(tmp_path) as client:
        replies = await asyncio.gather(
            *(
                client.post(
                    CASE + path, json={"verdict": verdicts[i % 2], "reviewer": f"R{i}"}
                )
                for i in range(count)
            )
        )
    assert all(response.status_code == 200 for response in replies)
    receipts = [reply.json()["latest"] for reply in replies]
    assert sorted(item["revision"] for item in receipts) == list(range(1, count + 1))
    assert [(r["reviewer"], r["verdict"]) for r in receipts] == [
        (f"R{i}", verdicts[i % 2]) for i in range(count)
    ]
    async with _client(tmp_path) as client:
        overlay = (await client.get(CASE + "/reviews")).raise_for_status().json()
        summary = (
            (await client.get(BASE + "/reviews/summary")).raise_for_status().json()
        )
    history = overlay[axis]["review"]["history"]
    assert history == sorted(receipts, key=lambda item: item["revision"])
    for reply in replies:
        record = reply.json()
        assert record["history"] == history[: record["latest"]["revision"]]
        assert record["artifact_case_digest"] == overlay["artifact_case_digest"]
    (final,) = summary[summary_axis]["cases"]
    assert (final["effective_source"], final["review_revision"]) == ("human", count)
    assert final["effective_verdict"] == history[-1]["verdict"]
    assert {
        item: item.read_bytes() for item in root.rglob("*") if item.is_file()
    } == files


def _write(root, reviewer, source=CaseReviewSource.HUMAN, repetition=1, support=False):
    store = AnswerSupportReviewStore if support else CaseReviewStore
    verdict = AnswerSupportVerdict.SUPPORTED if support else CaseReviewVerdict.CORRECT
    return store(root).append(
        run_id="run",
        case_id="case",
        repetition=repetition,
        artifact_case_digest=DIGEST,
        verdict=verdict,
        source=source,
        reviewer=reviewer,
    )


@pytest.mark.parametrize("support", [False, True])
@pytest.mark.parametrize("first", [CaseReviewSource.HUMAN, CaseReviewSource.LLM])
def test_human_and_llm_serialized_across_store_instances(
    tmp_path, monkeypatch, support, first
):
    """Pause exactly after assigning revision 1 and before publishing it."""
    writing = Event()
    release = Event()
    attempting = Event()
    publish = reviews.atomic_write_json
    second = (
        CaseReviewSource.LLM
        if first == CaseReviewSource.HUMAN
        else CaseReviewSource.HUMAN
    )

    def pause(path, data):
        if data["decisions"][-1]["reviewer"] == "first":
            writing.set()
            assert release.wait(timeout=10)
        publish(path, data)

    def contender():
        attempting.set()
        return _write(tmp_path, "second", second, support=support)

    monkeypatch.setattr(reviews, "atomic_write_json", pause)
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = pool.submit(_write, tmp_path, "first", first, support=support)
        try:
            assert writing.wait(timeout=5)
            concurrent = pool.submit(contender)
            assert attempting.wait(timeout=5)
            # An unrelated repetition remains writable during the forced interleaving.
            other = pool.submit(
                _write, tmp_path, "other", repetition=2, support=support
            )
            assert other.result(timeout=3).latest.revision == 1
            assert not concurrent.done()
        finally:
            release.set()
        initial = pending.result(timeout=5)
        if first == CaseReviewSource.HUMAN:
            with pytest.raises(ValueError, match="human"):
                concurrent.result(timeout=5)
            expected = initial
        else:
            expected = concurrent.result(timeout=5)
            assert expected.decisions[:-1] == initial.decisions
    store = (AnswerSupportReviewStore if support else CaseReviewStore)(tmp_path)
    persisted = store.get("run", "case", 1, artifact_case_digest=DIGEST)
    assert persisted == expected
    assert persisted.latest == persisted.latest_human


@pytest.mark.asyncio
async def test_late_model_proposal_conflicts_without_overwriting_human(
    tmp_path, monkeypatch
):
    service = fx.PlatformService(fx.PlatformPaths(tmp_path))
    fx._write_v2_run(service)
    computing, release = Event(), Event()

    def delayed(*args, **kwargs):
        computing.set()
        assert release.wait(timeout=10)
        return {"verdict": "supported", "reason": "synthetic delayed result"}

    monkeypatch.setattr(LocalOllamaProvider, "propose", delayed)
    async with _client(tmp_path) as client:
        pending = asyncio.create_task(
            client.post(CASE + "/semantic-answer-support-review", json={})
        )
        try:
            assert await asyncio.to_thread(computing.wait, 4)
            manual = await client.post(
                CASE + "/answer-support-review", json={"verdict": "unsupported"}
            )
            assert manual.status_code == 200
        finally:
            release.set()
        assert (await pending).status_code == 409
        history = (await client.get(CASE + "/reviews")).json()["answer_support"][
            "review"
        ]["history"]
        assert history == [manual.json()["latest"]]


def test_overlapping_automated_proposals_only_commit_once(tmp_path):
    first = _write(tmp_path, "first", CaseReviewSource.LLM)
    second = _write(tmp_path, "late", CaseReviewSource.LLM)
    assert first == second
    assert first.latest.revision == 1


def _process_append(root, barrier, index, results):
    barrier.wait(timeout=20)
    receipt = _write(root, f"process-{index}")
    results.put((receipt.latest.revision, receipt.latest.reviewer))


def test_separate_processes_append_distinct_revisions(tmp_path):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    results = context.Queue()
    processes = [
        context.Process(target=_process_append, args=(tmp_path, barrier, i, results))
        for i in range(4)
    ]
    for process in processes:
        process.start()
    try:
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
        receipts = sorted(results.get(timeout=2) for _ in processes)
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        results.close()
    record = CaseReviewStore(tmp_path).get(
        "run", "case", 1, artifact_case_digest=DIGEST
    )
    assert [(item.revision, item.reviewer) for item in record.decisions] == receipts
    assert [rev for rev, _ in receipts] == list(range(1, 5))


def _crash_during_append(root, published):
    publish = reviews.atomic_write_json

    def crash(path, data):
        if published:
            publish(path, data)
        # Simulate a lost writer without running context managers or finalizers.
        os._exit(23)

    reviews.atomic_write_json = crash
    _write(root, "interrupted")


@pytest.mark.parametrize("published", [False, True])
def test_next_writer_recovers_after_process_exit(tmp_path, published):
    first = _write(tmp_path, "first")
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_during_append, args=(tmp_path, published)
    )
    process.start()
    try:
        process.join(timeout=30)
        assert process.exitcode == 23
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)

    recovered = _write(tmp_path, "next")
    assert recovered.decisions[0] == first.latest
    expected = [(1, "first"), (2, "interrupted"), (3, "next")]
    if not published:
        expected = [(1, "first"), (2, "next")]
    assert [(d.revision, d.reviewer) for d in recovered.decisions] == expected
    assert (
        CaseReviewStore(tmp_path).get("run", "case", 1, artifact_case_digest=DIGEST)
        == recovered
    )


def test_failed_publication_releases_ledger_and_preserves_revision(
    tmp_path, monkeypatch
):
    first = _write(tmp_path, "first", support=True)

    def fail(path, data):
        raise OSError("synthetic write failure")

    with monkeypatch.context() as patch:
        patch.setattr(reviews, "atomic_write_json", fail)
        with pytest.raises(OSError, match="synthetic write failure") as failure:
            _write(tmp_path, "failed", support=True)

    # Keep the exception and its writer frame alive through the next append.
    recovered = _write(tmp_path, "next", support=True)
    assert failure.value.__traceback__ is not None
    assert recovered.decisions[:-1] == first.decisions
    assert (recovered.latest.revision, recovered.latest.reviewer) == (2, "next")


@pytest.mark.parametrize("corruption", ["run", "case", "repetition", "revision"])
def test_damaged_history_cannot_be_extended(tmp_path, corruption):
    _write(tmp_path, "first")
    (path,) = tmp_path.rglob("*.json")
    data = json.loads(path.read_text())
    if corruption == "revision":
        data["decisions"][0]["revision"] = 2
    elif corruption == "repetition":
        data["repetition"] = 2
    else:
        data[f"{corruption}_id"] = "other"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        _write(tmp_path, "second")
    assert json.loads(path.read_text()) == data
