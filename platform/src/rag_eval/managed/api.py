"""Private FastAPI surface. No local supervisor, product routes or exports."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from rag_eval.managed.admission import Dispatch, resolve
from rag_eval.managed.engine import ManagedEngine
from rag_eval.managed.receipts import publication
from rag_eval.runs.records import RunRecordStateV2
from rag_eval.service import PlatformService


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
    @app.exception_handler(OSError)
    @app.exception_handler(KeyError)
    @app.exception_handler(RuntimeError)
    async def invalid(_: Request, __: Exception):
        return JSONResponse(
            status_code=409, content={"code": "IDENTITY_OR_CONTENT_INVALID"}
        )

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
        return admission.metadata()

    @app.put(route, status_code=202)
    async def dispatch(job_id: UUID, request: Request):
        body = await request.body()
        scope = engine.tokens.verify(
            request.headers.get("Authorization"), "dispatch", str(job_id), body
        )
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
