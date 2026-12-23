"""Question-only generation with source binding and no retrieval."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from rag_eval.adapters.generation import (
    GenerationModel,
    GenerationOptions,
    generate_answer,
)
from rag_eval.adapters.installed import installed_version
from rag_eval.adapters.native_observation import unavailable_native_result
from rag_eval.contracts.canonical import canonical_json
from rag_eval.contracts.native import (
    IngestionReceiptV2,
    NativeHealthReportV2,
    NativeQueryV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import (
    AdapterCapabilitiesV2,
    AdapterRunResultV2,
    ObservationProfileIdentity,
    ObservationStatus,
    RuntimeProfileIdentity,
    SourceIdentity,
)
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.managed.model_routes import GatewayRoutes
from rag_eval.worker.app import WorkerDefinition

ADAPTER_ID = "closed-book"
ADAPTER_VERSION = installed_version("rag-eval-adapter-closed-book") or "0.1.0"
DEFAULT_INSTRUCTIONS = (
    "Answer the question directly and concisely using your own knowledge. "
    "If you do not know the answer, say so."
)


class ClosedBookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    connection_mode: Literal["managed_worker"] = "managed_worker"
    query_mode: Literal["closed_book"] = "closed_book"
    model: GenerationModel = Field(default_factory=GenerationModel)
    generation: GenerationOptions = Field(default_factory=GenerationOptions)


@dataclass(frozen=True, slots=True)
class _Session:
    source_dir: Path
    document: OriginalDocumentV2
    config: ClosedBookConfig
    prepared: PreparedSystemV2


def _verify_source(root: Path, document: OriginalDocumentV2) -> None:
    # Hash both staged files as opaque byte streams. Neither file is decoded.
    for name, expected in (
        (document.source_path, document.source_sha256),
        (document.canonical_catalog_path, document.canonical_catalog_sha256),
    ):
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("source is outside or absent from the source directory")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(
                    "staged source SHA-256 differs from the declared identity"
                )


class ClosedBookAdapter:
    def __init__(self) -> None:
        self._session: _Session | None = None
        self._closed = False
        self._routes = (
            GatewayRoutes.load(retrieval=False)
            if os.getenv("RAG_EVAL_MANAGED_WORKER") == "1"
            else None
        )

    async def health(self) -> NativeHealthReportV2:
        return NativeHealthReportV2(
            status="closed" if self._closed else "ready",
            ready=not self._closed,
            details={
                **(self._routes.details if self._routes else {}),
                "prepared": self._session is not None,
                "provenance_capability": "answer_only",
            },
        )

    async def prepare(
        self,
        original_docx: OriginalDocumentV2,
        resolved_config: ResolvedAdapterConfigV2,
    ) -> PreparedSystemV2:
        if self._closed:
            raise RuntimeError("adapter is closed")
        if self._session is not None:
            raise RuntimeError("adapter is already prepared")
        config = ClosedBookConfig.model_validate(resolved_config.adapter_config)
        observed = self._routes.observe(config) if self._routes else {}
        source_dir = Path(resolved_config.source_dir).resolve()
        _verify_source(source_dir, original_docx)
        source = SourceIdentity(
            document_id=original_docx.document_id,
            source_sha256=original_docx.source_sha256,
            media_type=original_docx.media_type,
            source_coordinate_schema="ooxml-structural-v1",
            canonical_catalog_sha256=original_docx.canonical_catalog_sha256,
        )
        effective = config.model_dump(mode="json", exclude_none=True) | observed
        effective["generation"]["user_prompt"] = (
            config.generation.user_prompt or DEFAULT_INSTRUCTIONS
        )
        effective["cache_policy"] = {"answer": False, "query": False, "llm": False}
        prepared = PreparedSystemV2.build(
            effective_config=effective,
            source_identity=source,
            runtime_profile=RuntimeProfileIdentity(
                profile_id="closed-book/1.0.0",
                system_id=ADAPTER_ID,
                system_version=ADAPTER_VERSION,
                configuration_digest=hashlib.sha256(
                    canonical_json(effective).encode()
                ).hexdigest(),
            ),
            observation_profile=ObservationProfileIdentity.build(
                profile_id="closed-book-observation/2.0",
                adapter_id=ADAPTER_ID,
                adapter_version=ADAPTER_VERSION,
                capabilities=AdapterCapabilitiesV2(prompt_trace=True, answer=True),
            ),
            ingestion_receipt=IngestionReceiptV2.build(
                document_id=source.document_id,
                source_sha256=source.source_sha256,
                ingested_documents=0,
                index_fingerprint="no-index:closed-book",
                details={
                    "ingestion_performed": False,
                    "closed_book_no_retrieval": True,
                },
            ),
        )
        self._session = _Session(source_dir, original_docx, config, prepared)
        return prepared

    async def query(
        self,
        prepared_system: PreparedSystemV2,
        request: NativeQueryV2,
    ) -> AdapterRunResultV2:
        session = self._session
        if session is None:
            raise RuntimeError("adapter is not prepared")
        if prepared_system != session.prepared:
            raise ValueError("query references a different prepared system")
        started = monotonic()
        _verify_source(session.source_dir, session.document)
        prompt = answer = None
        if request.generate_answer:
            options = GenerationOptions.model_validate(
                {**session.config.generation.model_dump(), **request.generation_options}
            )
            instructions = options.user_prompt or DEFAULT_INSTRUCTIONS
            prompt = f"{instructions}\n\nQuestion: {request.question}"
            answer = await generate_answer(
                session.config.model, prompt, options, offline_answer=request.question
            )
        return unavailable_native_result(
            prepared=prepared_system,
            query=request,
            status=ObservationStatus.UNSUPPORTED,
            reason="Closed-book generation does not ingest or retrieve documents.",
            answer=answer,
            rendered_prompt=prompt,
            telemetry={
                "native_query_executions": 1,
                "latency": {"native_query_latency": monotonic() - started},
            },
        )

    async def close(self) -> None:
        self._session = None
        self._closed = True


def create_worker_definition() -> WorkerDefinition:
    if os.environ.get("RAG_EVAL_CONNECTION_MODE", "managed_worker") != "managed_worker":
        raise ValueError("closed-book requires a managed Worker")
    return WorkerDefinition(
        adapter=ClosedBookAdapter(),
        identity=WorkerIdentityV2(
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            system_id=ADAPTER_ID,
            system_version=ADAPTER_VERSION,
        ),
    )
