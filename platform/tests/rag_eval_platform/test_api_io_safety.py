"""Bounded request and filesystem work for latency-sensitive API routes."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

from fastapi.testclient import TestClient
from starlette.requests import Request

import rag_eval.api as api_module
from rag_eval.api import create_app
from rag_eval.authoring.models import AnalysisJobStatus
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx


def _service(tmp_path: Path) -> PlatformService:
    return PlatformService(
        PlatformPaths(tmp_path / "platform"),
        product_enabled=True,
    )


def test_authoring_upload_streams_without_calling_unbounded_request_body(
    tmp_path: Path, monkeypatch
) -> None:
    async def forbidden_body(_request: Request) -> bytes:
        raise AssertionError("authoring upload must consume the bounded stream")

    monkeypatch.setattr(Request, "body", forbidden_body)
    response = TestClient(create_app(_service(tmp_path), start_supervisor=False)).post(
        "/api/v1/authoring/datasets",
        content=mini_docx(),
        headers={"x-rag-eval-filename": "private.docx"},
    )

    assert response.status_code == 201


def test_authoring_upload_rejects_oversize_content_before_storage(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    assert service.authoring is not None
    monkeypatch.setattr(api_module, "MAX_DOCX_BYTES", 8)

    def unexpected_upload(**_kwargs: object) -> None:
        raise AssertionError("oversize request must never reach authoring storage")

    monkeypatch.setattr(service.authoring, "upload_docx", unexpected_upload)
    response = TestClient(create_app(service, start_supervisor=False)).post(
        "/api/v1/authoring/datasets",
        content=b"123456789",
        headers={"x-rag-eval-filename": "oversize.docx"},
    )

    assert response.status_code == 413
    assert response.json()["detail"] == "uploaded DOCX exceeds the 128 MiB limit"


def test_authoring_upload_stops_consuming_chunked_body_at_the_limit(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    assert service.authoring is not None
    monkeypatch.setattr(api_module, "MAX_DOCX_BYTES", 8)
    app = create_app(service, start_supervisor=False)
    requests = [
        {"type": "http.request", "body": b"12345", "more_body": True},
        {"type": "http.request", "body": b"6789", "more_body": True},
    ]
    consumed = 0
    responses: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        nonlocal consumed
        if consumed >= len(requests):
            raise AssertionError("the app consumed beyond the overflowing chunk")
        message = requests[consumed]
        consumed += 1
        return message

    async def send(message: dict[str, object]) -> None:
        responses.append(message)

    async def invoke() -> None:
        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/v1/authoring/datasets",
                "raw_path": b"/api/v1/authoring/datasets",
                "query_string": b"",
                "headers": [(b"x-rag-eval-filename", b"oversize.docx")],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
                "root_path": "",
            },
            receive,
            send,
        )

    asyncio.run(invoke())

    assert consumed == 2
    assert responses[0]["status"] == 413


def test_formal_dataset_catalog_build_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    original = api_module.run_in_threadpool
    threads: dict[str, int] = {}

    async def observed_threadpool(func, *args, **kwargs):
        threads["event_loop"] = threading.get_ident()

        def observed_call(*call_args, **call_kwargs):
            threads["worker"] = threading.get_ident()
            return func(*call_args, **call_kwargs)

        return await original(observed_call, *args, **kwargs)

    monkeypatch.setattr(api_module, "run_in_threadpool", observed_threadpool)
    response = TestClient(create_app(service, start_supervisor=False)).get(
        "/api/v1/product/formal-datasets"
    )

    assert response.status_code == 200
    assert response.json() == {"releases": []}
    assert threads["worker"] != threads["event_loop"]


def test_durable_analysis_releases_request_and_workspace_reads_stay_responsive(
    tmp_path: Path, monkeypatch
) -> None:
    """A running parse must not consume the request scope or ASGI event loop."""

    service = _service(tmp_path)
    assert service.authoring is not None
    original_canonicalize = service.authoring.canonicalizer.canonicalize
    original_threadpool = api_module.run_in_threadpool
    parse_started = threading.Event()
    release_parse = threading.Event()
    loop_threads: set[int] = set()
    worker_threads: set[int] = set()

    async def observed_threadpool(func, *args, **kwargs):
        loop_threads.add(threading.get_ident())

        def observed_call(*call_args, **call_kwargs):
            worker_threads.add(threading.get_ident())
            return func(*call_args, **call_kwargs)

        return await original_threadpool(observed_call, *args, **kwargs)

    def paused_canonicalize(**kwargs: object):
        parse_started.set()
        if not release_parse.wait(5):
            raise AssertionError("fixture analysis was not released")
        return original_canonicalize(**kwargs)

    monkeypatch.setattr(api_module, "run_in_threadpool", observed_threadpool)
    monkeypatch.setattr(
        service.authoring.canonicalizer, "canonicalize", paused_canonicalize
    )

    with TestClient(create_app(service, start_supervisor=False)) as client:
        uploaded = client.post(
            "/api/v1/authoring/datasets",
            content=mini_docx(),
            headers={"x-rag-eval-filename": "private.docx"},
        )
        dataset_id = uploaded.json()["authoring_dataset_id"]
        started_at = monotonic()
        queued = client.post(
            f"/api/v1/authoring/datasets/{dataset_id}/analysis-jobs"
        )
        submit_elapsed = monotonic() - started_at

        try:
            assert queued.status_code == 202
            assert submit_elapsed < 1.0
            assert parse_started.wait(1)
            for suffix in (
                "targets",
                "candidates",
                "generation-jobs",
                "discovery-jobs",
                "quality-jobs",
            ):
                request_started = monotonic()
                response = client.get(
                    f"/api/v1/authoring/datasets/{dataset_id}/{suffix}"
                )
                assert response.status_code == 200
                assert response.json() == []
                assert monotonic() - request_started < 1.0
        finally:
            release_parse.set()
        deadline = monotonic() + 2
        while True:
            completed_response = client.get(
                f"/api/v1/authoring/datasets/{dataset_id}/analysis-jobs"
            )
            if completed_response.json()[0]["state"] == "completed":
                break
            assert monotonic() < deadline
            sleep(0.01)

    completed = service.authoring.list_analysis_jobs(dataset_id)[0]
    assert completed.state.value == "completed"
    assert loop_threads
    assert worker_threads
    assert loop_threads.isdisjoint(worker_threads)


def test_threadpooled_workspace_reads_preserve_not_found_responses(
    tmp_path: Path,
) -> None:
    client = TestClient(create_app(_service(tmp_path), start_supervisor=False))

    for suffix in (
        "",
        "/analysis-jobs",
        "/targets",
        "/candidates",
        "/generation-jobs",
        "/discovery-jobs",
        "/quality-jobs",
    ):
        response = client.get(f"/api/v1/authoring/datasets/missing{suffix}")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"]


def test_shutdown_cooperatively_interrupts_analysis_without_waiting_for_parse(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    assert service.authoring is not None
    dataset = service.authoring.upload_docx(
        filename="private.docx", payload=mini_docx()
    )
    job = service.authoring.create_analysis_job(dataset.authoring_dataset_id)
    original_canonicalize = service.authoring.canonicalizer.canonicalize
    started = threading.Event()
    exited = threading.Event()
    poll = threading.Event()

    def interruptible_canonicalize(**kwargs: object) -> None:
        checkpoint = kwargs["checkpoint"]
        assert callable(checkpoint)
        started.set()
        try:
            while True:
                checkpoint()
                poll.wait(0.005)
        finally:
            exited.set()

    monkeypatch.setattr(
        service.authoring.canonicalizer,
        "canonicalize",
        interruptible_canonicalize,
    )
    with TestClient(create_app(service, start_supervisor=False)) as client:
        assert started.wait(1)
        assert client.get("/api/v1/health").status_code == 200
        shutdown_started = monotonic()

    assert monotonic() - shutdown_started < 1.0
    assert exited.wait(0.1)
    persisted = service.authoring.get_analysis_job(
        dataset.authoring_dataset_id, job.job_id
    )
    assert persisted.state == AnalysisJobStatus.QUEUED
    assert persisted.cancel_requested is False
    assert service.authoring.get(dataset.authoring_dataset_id).state.value == "interrupted"

    monkeypatch.setattr(
        service.authoring.canonicalizer,
        "canonicalize",
        original_canonicalize,
    )
    with TestClient(create_app(service, start_supervisor=False)) as client:
        deadline = monotonic() + 2
        while True:
            recovered = client.get(
                f"/api/v1/authoring/datasets/{dataset.authoring_dataset_id}"
                f"/analysis-jobs"
            ).json()[0]
            if recovered["state"] == "completed":
                break
            assert monotonic() < deadline
            sleep(0.01)
    assert recovered["attempts"] == 2


def test_startup_recovery_is_nonblocking_and_concurrent_across_datasets(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    assert service.authoring is not None
    datasets = [
        SimpleNamespace(authoring_dataset_id="dataset-a"),
        SimpleNamespace(authoring_dataset_id="dataset-b"),
    ]
    release = threading.Event()
    both_started = threading.Event()
    started_ids: set[str] = set()
    started_lock = threading.Lock()
    monkeypatch.setattr(service.authoring, "list", lambda: datasets)
    monkeypatch.setattr(
        service.authoring,
        "list_analysis_jobs",
        lambda dataset_id: [
            SimpleNamespace(
                job_id=f"analysis-{dataset_id}",
                state=AnalysisJobStatus.QUEUED,
            )
        ],
    )
    monkeypatch.setattr(
        service.authoring.workflow, "list_generation_jobs", lambda _dataset: []
    )
    monkeypatch.setattr(
        service.authoring.workflow, "list_discovery_jobs", lambda _dataset: []
    )
    monkeypatch.setattr(
        service.authoring.workflow,
        "list_quality_assessment_jobs",
        lambda _dataset: [],
    )

    def resume_analysis(
        dataset_id: str, *, job_id: str, should_interrupt: object
    ) -> SimpleNamespace:
        assert job_id == f"analysis-{dataset_id}"
        assert callable(should_interrupt)
        with started_lock:
            started_ids.add(dataset_id)
            if len(started_ids) == 2:
                both_started.set()
        assert release.wait(2)
        return SimpleNamespace(state=AnalysisJobStatus.COMPLETED)

    monkeypatch.setattr(service.authoring, "run_analysis_job", resume_analysis)
    with TestClient(create_app(service, start_supervisor=False)) as client:
        try:
            health_started = monotonic()
            assert client.get("/api/v1/health").status_code == 200
            assert monotonic() - health_started < 1.0
            assert both_started.wait(1)
        finally:
            release.set()

    assert started_ids == {"dataset-a", "dataset-b"}
