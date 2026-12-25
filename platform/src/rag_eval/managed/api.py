"""Private FastAPI surface. No local supervisor, product routes or exports."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from rag_eval.datasets.curation import curation_store
from rag_eval.managed.admission import Attempt, BatchChecks, Dispatch, resolve
from rag_eval.managed.engine import ManagedEngine, preflight
from rag_eval.managed.receipts import publication
from rag_eval.managed.reports import (
    MAX_DOCUMENTS,
    MAX_FREEZE_BYTES,
    FreezeRequest,
    ReadRequest,
    freeze_report,
    read_report,
)
from rag_eval.runs.records import RunRecordStateV2
from rag_eval.service import PlatformService

MAX_RESOLVE_PLANS = 2048
MAX_RESOLVE_BYTES = 2 * 1024 * 1024
MAX_RESOLVED_BYTES = 32 * 1024 * 1024


async def _bounded_body(request: Request, limit: int) -> bytes:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > limit:
            raise HTTPException(413, "REPORT_CAPACITY_EXCEEDED")
        payload.extend(chunk)
    return bytes(payload)


def _batch_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def _batch_request(body: bytes) -> tuple[list[str], set[str]]:
    try:
        data = json.loads(body, object_pairs_hook=_batch_fields)
    except (ValueError, RecursionError):
        raise HTTPException(422, "INVALID_EXPERIMENT_BATCH") from None
    if not isinstance(data, dict) or set(data) != {
        "experiment_ids",
        "manifest_digests",
    }:
        raise HTTPException(422, "INVALID_EXPERIMENT_BATCH")
    ids, digests = data["experiment_ids"], data["manifest_digests"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= MAX_RESOLVE_PLANS
        or not isinstance(digests, list)
        or not 1 <= len(digests) <= MAX_DOCUMENTS
        or any(
            not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
            for key in ids
        )
        or len(set(ids)) != len(ids)
        or any(
            not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key)
            for key in digests
        )
        or len(set(digests)) != len(digests)
    ):
        raise HTTPException(422, "INVALID_EXPERIMENT_BATCH")
    return ids, set(digests)


def _resolve_batch(service: PlatformService, body: bytes) -> Response:
    ids, manifests = _batch_request(body)
    # Build the complete reply privately. A late failure must not leak a
    # partial matrix or leave the caller guessing which plans were checked.
    output = bytearray(b'{"plans":[')
    probes = {}
    with BatchChecks(service) as checks:
        # A prior page may now be ineligible, even if this page contains
        # only another domain. Validate every signed suite on the same view.
        checks.membership().require_manifests(manifests)
        for i, key in enumerate(ids):
            admitted = checks.resolve(service, key)
            metadata = admitted.metadata()
            binding = metadata.get("suite_binding")
            if (
                admitted.plan.experiment_id != key
                or not isinstance(binding, dict)
                or not isinstance(binding.get("manifest_digest"), str)
                or binding.get("manifest_digest") not in manifests
            ):
                raise ValueError("unexpected resolved experiment")
            preflight(service, admitted, probes=probes)
            row = JSONResponse(metadata).body
            if i:
                output.extend(b",")
            if len(output) + len(row) + 2 > MAX_RESOLVED_BYTES:
                raise HTTPException(413, "REPORT_CAPACITY_EXCEEDED")
            output.extend(row)
        with checks.publication_guard():
            output.extend(b"]}")
            return Response(bytes(output), media_type="application/json")


def _trace(request: Request) -> str:
    value = request.headers.get("X-Trace-Id", "")
    if re.fullmatch(r"tr_[a-fA-F0-9]{4,64}|[a-fA-F0-9]{32}", value):
        return value
    return "tr_" + uuid4().hex


def _suite_metadata(service: PlatformService, body: bytes) -> dict:
    data = json.loads(body)
    if (
        not isinstance(data, dict)
        or set(data) != {"suite_key", "revision", "manifest_digest"}
        or not isinstance(data["suite_key"], str)
        or not data["suite_key"].strip()
        or type(data["revision"]) is not int
        or not 0 < data["revision"] <= 2**31 - 1
        or not isinstance(data["manifest_digest"], str)
        or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", data["manifest_digest"])
    ):
        raise HTTPException(422, "INVALID_SUITE")
    manifest = curation_store(service).verify(
        data["suite_key"],
        data["revision"],
        data["manifest_digest"].removeprefix("sha256:"),
    )
    # Neither import/exclusion ledgers nor original document identifiers leave
    # the private curation store. Java only needs stable membership and pins.
    return manifest.model_dump(
        mode="json",
        include={
            "suite_key": True,
            "revision": True,
            "domain": True,
            "source_dataset": True,
            "synthetic_source": True,
            "split": True,
            "manifest_digest": True,
            "pool_key": True,
            "policy_digest": True,
            "members": {
                "__all__": {
                    "family_key",
                    "grouping_digest",
                    "release_id",
                    "release_digest",
                    "source_digest",
                    "mapping_digest",
                }
            },
        },
    )


def create_managed_app(
    service: PlatformService,
    *,
    control_url: str | None = None,
    hmac_secret: str | None = None,
) -> FastAPI:
    engine = ManagedEngine(
        service,
        control_url or os.environ["RAG_EVAL_CONTROL_URL"],
        hmac_secret or os.environ["RAG_EVAL_SERVICE_SECRET"],
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await run_in_threadpool(engine.close)

    app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
    route = "/internal/v1/executions/{job_id}"

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    @app.exception_handler(KeyError)
    @app.exception_handler(RuntimeError)
    async def invalid(_: Request, __: Exception):
        return JSONResponse(
            status_code=409, content={"code": "IDENTITY_OR_CONTENT_INVALID"}
        )

    @app.get("/internal/v1/health")
    async def health():
        # The process has opened its protected home and initialized the engine.
        # This private readiness response exposes no catalog or job metadata.
        return {"status": "ready"}

    @app.post("/internal/v1/plans/resolve")
    async def resolve_plan(request: Request):
        body = await request.body()
        engine.tokens.verify(
            request.headers.get("Authorization"), "resolve", None, body
        )
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get("experiment_id"), str):
            raise HTTPException(422, "INVALID_EXPERIMENT")
        admission = await run_in_threadpool(resolve, service, data["experiment_id"])
        await run_in_threadpool(preflight, service, admission)
        return admission.metadata()

    @app.post("/internal/v1/plans/resolve-batch")
    async def resolve_batch(request: Request):
        body = await _bounded_body(request, MAX_RESOLVE_BYTES)
        engine.tokens.verify(
            request.headers.get("Authorization"), "resolve-batch", None, body
        )
        return await run_in_threadpool(_resolve_batch, service, body)

    @app.post("/internal/v1/suites/resolve")
    async def resolve_suite(request: Request):
        body = await request.body()
        engine.tokens.verify(
            request.headers.get("Authorization"), "resolve-suite", None, body
        )
        return await run_in_threadpool(_suite_metadata, service, body)

    @app.post("/internal/v1/reports/freeze")
    async def freeze(request: Request):
        body = await _bounded_body(request, MAX_FREEZE_BYTES)
        engine.tokens.verify(
            request.headers.get("Authorization"), "freeze-report", None, body
        )

        def publish():
            return freeze_report(service, FreezeRequest.model_validate_json(body))

        return await run_in_threadpool(publish)

    @app.post("/internal/v1/reports/read")
    async def read(request: Request):
        body = await request.body()
        authorization = request.headers.get("Authorization")
        engine.tokens.verify(authorization, "read-report", None, body)
        query = ReadRequest.model_validate_json(body)
        # An unexpired signature alone says nothing about a later revocation.
        # Consume the one-time request in Java before touching private storage.
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=5
            ) as client:
                response = await client.post(
                    engine.control_url + "/internal/v1/disclosures/authorize",
                    content=body,
                    headers={
                        "Authorization": authorization,
                        "Content-Type": "application/json",
                        "X-Trace-Id": _trace(request),
                    },
                )
                if response.status_code != 200 or response.json() != {}:
                    raise HTTPException(403, "DISCLOSURE_DENIED")
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "DISCLOSURE_UNAVAILABLE") from None

        def deliver():
            # Build the large JSON response off the event loop. The signed
            # projection has already been validated and contains only JSON data.
            return JSONResponse(read_report(service, query))

        return await run_in_threadpool(deliver)

    @app.put(route, status_code=202)
    async def dispatch(job_id: UUID, request: Request):
        body = await request.body()
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "dispatch", str(job_id), body
        )
        scope = replace(scope, trace_id=_trace(request))
        payload = Dispatch.model_validate_json(body)
        run_id = await run_in_threadpool(engine.accept, job_id, scope, payload)
        return {"run_id": run_id}

    @app.get(route)
    def status(job_id: UUID, request: Request):
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "status", str(job_id)
        )
        record = engine.current(job_id, scope)
        receipts = engine.directory(record.run_id) / "receipts"
        return {
            "run_id": record.run_id,
            "lease_epoch": scope.lease_epoch,
            "plan_digest": scope.plan_digest,
            "record_state": record.state.value,
            # Only PostgreSQL knows which receipts have been acknowledged.
            "stored_receipts": sum(1 for _ in receipts.glob("*.json")),
            "artifact_digest": record.artifact_digest,
        }

    @app.post(route + "/stop")
    async def stop(job_id: UUID, request: Request):
        body = await request.body()
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "stop", str(job_id), body
        )
        target = None
        if body:
            command = json.loads(body)
            if command == {"cancel": True}:
                target = RunRecordStateV2.CANCELLED
            elif command == {"terminate": True}:
                target = RunRecordStateV2.FAILED
            else:
                raise HTTPException(422, "INVALID_STOP")
        await run_in_threadpool(engine.stop, job_id, scope, target)
        return Response(status_code=204)

    @app.post(route + "/review")
    async def review(job_id: UUID, request: Request):
        body = await request.body()
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "review", str(job_id), body
        )
        data = json.loads(body)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("publication"), bool)
            or not isinstance(data.get("attempts"), list)
        ):
            raise HTTPException(422, "INVALID_REVIEW")
        attempts = [Attempt.model_validate(row) for row in data["attempts"]]
        return await run_in_threadpool(
            engine.review, job_id, scope, attempts, data["publication"]
        )

    @app.get(route + "/publication-receipt")
    def publication_receipt(job_id: UUID, request: Request):
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "publication-receipt", str(job_id)
        )
        record = engine.current(job_id, scope)
        if record.state != RunRecordStateV2.COMPLETED:
            raise HTTPException(409, "PUBLICATION_INCOMPLETE")
        return {
            "run_id": record.run_id,
            "plan_digest": scope.plan_digest,
            "completed_at": record.completed_at,
            **publication(service.run_history, record),
        }

    return app
