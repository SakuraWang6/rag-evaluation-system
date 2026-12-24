"""Honest, run-scoped LightRAG Adapter behind direct Worker Wire 2.0."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, Literal, get_args
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from rag_eval.adapters.installed import installed_identity, installed_version
from rag_eval.adapters.native_observation import unavailable_native_result
from rag_eval.adapters.query_controls import QueryExecution, lightrag_graph_limits
from rag_eval.contracts.canonical import digest_json
from rag_eval.contracts.native import (
    IngestionReceiptV2,
    NativeHealthReportV2,
    NativeQueryV2,
    OriginalDocumentV2,
    PreparedSystemV2,
    ResolvedAdapterConfigV2,
)
from rag_eval.contracts.observation import (
    AdapterRunResultV2,
    ContentObservation,
    ObservationStatus,
)
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.managed.gateway import managed_call
from rag_eval.managed.model_routes import EmbeddingDimension
from rag_eval.worker.app import WorkerDefinition
from rag_eval.worker.index_snapshots import snapshot_details, verify_staged_index

from rag_eval_lightrag_adapter.canonical_provenance import (
    SUPPORTED_NATIVE_DOCX_CANONICALIZERS,
    NativeDocxDocumentMap,
    build_native_docx_provenance_manifest,
    load_native_docx_document_map,
    write_provenance_manifest,
)
from rag_eval_lightrag_adapter.gateway_bridge import NativeGateway
from rag_eval_lightrag_adapter.native_observation import (
    NativeObservationSnapshot,
    build_native_observation_snapshot,
    build_native_run_result_v2,
    build_prepared_identities,
)

ADAPTER_VERSION = "0.1.0"
# A query completion can reach the worker just after the model deadline.  The
# configured deadline remains identical for LightRAG's query LLM and the
# experiment contract; this short, non-configurable allowance is only for the
# loopback server to serialize and return that result without racing httpx.
QUERY_RESPONSE_GRACE_SECONDS = 15.0
DIRECT_SERVICE_VERSION = "external-lightrag-unverified"
DIRECT_SERVICE_READY_STATUSES = frozenset({"healthy", "ready", "ok", "running"})
DIRECT_SERVICE_STATUSES = DIRECT_SERVICE_READY_STATUSES | {
    "degraded",
    "unhealthy",
    "failed",
    "starting",
    "stopped",
    "error",
}
QueryMode = Literal["naive", "local", "global", "hybrid", "mix"]
ContextPolicy = Literal["native", "protected_text_kg"]
DIRECT_CAPABILITY_VALUES = {
    "query_modes": get_args(QueryMode),
    "context_policies": get_args(ContextPolicy),
    "protected_text_modes": tuple(
        mode for mode in get_args(QueryMode) if mode != "naive"
    ),
}
TokenBudget = Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
KG_TRACE_VERSION = "1.2"


def _installed_capabilities() -> dict[str, Any] | None:
    """Read capabilities from the same interpreter that will launch the server."""
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-P",
                "-c",
                (
                    "import lightrag.api.lightrag_server; "
                    "import lightrag.parser.docx.parse_document; "
                    "import json, lightrag.base as base; "
                    "print(json.dumps(getattr(base, 'EVALUATION_CAPABILITIES', {})))"
                ),
            ],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10.0,
        )
        if result.returncode:
            return None
        data = json.loads(result.stdout.splitlines()[-1])
        return data if isinstance(data, dict) else None
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def lightrag_server_available() -> bool:
    return _installed_capabilities() is not None


@dataclass(frozen=True, slots=True)
class _RuntimePreparation:
    effective_config: dict[str, Any]
    system_version: str


@dataclass(frozen=True, slots=True)
class _IngestionOutcome:
    index_fingerprint: str
    details: dict[str, Any]


class ChunkingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: Literal["fixed_token"] = "fixed_token"
    chunk_token_size: int = Field(default=1200, ge=1)
    chunk_overlap_token_size: int = Field(default=100, ge=0)


class ModelConfig(BaseModel):
    """Explicit model wiring; omitted fields retain a registered worker value.

    A formal run supplies these fields and the platform verifies the resolved
    artifact identities returned by ``prepare`` before ingestion.
    """

    model_config = ConfigDict(extra="forbid")

    llm_binding: str | None = None
    llm_model: str | None = None
    llm_host: str | None = None
    query_llm_binding: str | None = None
    query_llm_model: str | None = None
    query_llm_host: str | None = None
    embedding_binding: str | None = None
    embedding_model: str | None = None
    embedding_host: str | None = None
    llm_num_ctx: int = Field(default=32768, ge=1024)


class GenerationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float | None = Field(default=None, ge=0, le=2)
    seed: int | None = None
    user_prompt: str | None = None
    response_type: str | None = None


class LightRAGAdapterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: Literal["legacy", "structured"] = "legacy"
    connection_mode: Literal["managed_worker", "direct_service"] = "managed_worker"
    service_url: str | None = None
    embedding_dimension: EmbeddingDimension | None = None
    expected_target_source_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    query_mode: QueryMode = "naive"
    context_policy: ContextPolicy = "native"
    protected_text_tokens: TokenBudget | None = None
    max_entity_tokens: TokenBudget | None = None
    max_relation_tokens: TokenBudget | None = None
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    retrieval_candidate_k: int = Field(default=20, ge=1, le=1000)
    final_context_k: int = Field(default=5, ge=1, le=1000)
    max_context_tokens: TokenBudget = 12000
    enable_rerank: bool = False
    rerank_model: str | None = None
    ranking_strategy: Literal["none", "structured"] = "none"
    exact_id_types: list[str] = Field(default_factory=list)
    table_preceding_context: bool = False
    table_structured_envelope: bool = False
    table_view: bool = False
    table_row_view: bool = False
    entity_extraction_instruction_profile: Literal["legacy", "structured_fidelity"] = (
        "legacy"
    )
    model: ModelConfig = Field(default_factory=ModelConfig)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    server_start_timeout_seconds: float = Field(default=90.0, gt=0)
    # Per-native-track deadline.
    ingestion_timeout_seconds: float = Field(default=900.0, gt=0)
    # End-to-end allowance for one Platform -> Worker ingest call.
    ingestion_run_timeout_seconds: float = Field(default=7200.0, gt=0)
    # One user-visible deadline governs both the evaluation request and
    # LightRAG's query-role LLM.  Keep this integral because LightRAG reads
    # QUERY_LLM_TIMEOUT as an integer environment value.
    query_timeout_seconds: int = Field(default=300, ge=30)
    poll_interval_seconds: float = Field(default=0.25, gt=0)

    @model_validator(mode="after")
    def validate_connection(self) -> LightRAGAdapterConfig:
        if self.connection_mode == "direct_service":
            if self.expected_target_source_digest is not None:
                raise ValueError(
                    "a direct service cannot verify a target source digest"
                )
            if self.service_url is None:
                raise ValueError("direct LightRAG service URL is required")
            self.service_url = normalize_service_url(self.service_url)
        elif self.service_url is not None:
            raise ValueError("managed Worker mode must not set a direct service URL")
        self.validate_invariants()
        return self

    @property
    def uses_kg(self) -> bool:
        return self.query_mode != "naive"

    @property
    def process_options(self) -> str:
        # Fixed-token chunking with native extraction, or the historical
        # skip-extraction directive for the chunk-only profile.
        return "F" if self.uses_kg else "!"

    def validate_invariants(self) -> None:
        if self.context_policy == "protected_text_kg" and not self.uses_kg:
            raise ValueError("protected_text_kg is unavailable in naive mode")
        if self.protected_text_tokens is not None:
            if self.context_policy != "protected_text_kg":
                raise ValueError("protected_text_tokens requires protected_text_kg")
            if self.protected_text_tokens > self.max_context_tokens:
                raise ValueError("protected_text_tokens exceeds max_context_tokens")
        if self.final_context_k > self.retrieval_candidate_k:
            raise ValueError("final_context_k exceeds retrieval_candidate_k")
        if self.chunking.chunk_overlap_token_size >= self.chunking.chunk_token_size:
            raise ValueError("chunk overlap must be smaller than chunk token size")
        invalid = [
            value
            for value in self.exact_id_types
            if not value or not value.replace("_", "").isalnum()
        ]
        if invalid:
            raise ValueError(f"invalid exact-ID prefixes: {invalid}")
        if self.enable_rerank and not self.rerank_model:
            raise ValueError("rerank_model is required when enable_rerank is true")
        if self.ingestion_run_timeout_seconds < self.ingestion_timeout_seconds:
            raise ValueError(
                "ingestion_run_timeout_seconds must not be shorter than ingestion_timeout_seconds"
            )


def resolve_config(raw: dict[str, Any]) -> LightRAGAdapterConfig:
    profile = str(raw.get("profile", "legacy"))
    defaults: dict[str, Any] = {}
    if profile == "structured":
        defaults = {
            "ranking_strategy": "structured",
            "exact_id_types": ["FACT", "EQ", "REF"],
            "table_preceding_context": True,
            "entity_extraction_instruction_profile": "structured_fidelity",
        }
    config = LightRAGAdapterConfig.model_validate({**defaults, **raw})
    if config.uses_kg and config.connection_mode == "managed_worker":
        # Send the same resolved limits that are sealed in the receipt. Do
        # not let an ambient target setting silently choose a graph budget.
        return config.model_copy(update=lightrag_graph_limits(config.model_dump()))
    return config


def _direct_status(health: dict[str, Any]) -> str:
    value = health.get("status")
    status = value.lower() if isinstance(value, str) else "unknown"
    return status if status in DIRECT_SERVICE_STATUSES else "unknown"


def _direct_capabilities(health: dict[str, Any]) -> dict[str, list[str]]:
    """Only the external service's query options are meaningful for answer-only runs."""
    declared = health.get("evaluation_capabilities", {})
    if declared == {}:
        return {}
    # An invalid declaration cannot qualify as the absence of capability discovery.
    if not isinstance(declared, dict) or any(
        not isinstance(values, list) or not all(isinstance(v, str) for v in values)
        for key, values in declared.items()
        if key in DIRECT_CAPABILITY_VALUES
    ):
        return {key: [] for key in DIRECT_CAPABILITY_VALUES}
    return {
        key: [value for value in allowed if value in declared.get(key, [])]
        for key, allowed in DIRECT_CAPABILITY_VALUES.items()
    }


def target_capabilities(
    config: LightRAGAdapterConfig, health: dict[str, Any]
) -> dict[str, Any]:
    """Require affirmative support on the actual serving process before upload."""
    reported = (
        _direct_capabilities(health)
        if config.connection_mode == "direct_service"
        else health.get("evaluation_capabilities")
    )
    if not isinstance(reported, dict):
        reported = {}
    capabilities: dict[str, Any] = {}
    for key in (
        "query_modes",
        "context_policies",
        "protected_text_modes",
        "stage_trace_modes",
    ):
        values = reported.get(key)
        if isinstance(values, list) and all(isinstance(v, str) for v in values):
            capabilities[key] = values
    if isinstance(reported.get("trace_schema_version"), str):
        capabilities["trace_schema_version"] = reported["trace_schema_version"]
    # Only naive/native can run without a capability declaration.
    if not config.uses_kg and not reported:
        return capabilities
    required = {
        "query_modes": config.query_mode,
        "context_policies": config.context_policy,
    }
    if config.context_policy == "protected_text_kg":
        required["protected_text_modes"] = config.query_mode
    if config.uses_kg and config.connection_mode == "managed_worker":
        required["stage_trace_modes"] = config.query_mode
        if capabilities.get("trace_schema_version") != KG_TRACE_VERSION:
            raise RuntimeError(
                f"LightRAG prerequisite missing for {config.query_mode} / "
                f"{config.context_policy}: single-query stage trace {KG_TRACE_VERSION}"
            )
    for key, value in required.items():
        if value not in capabilities.get(key, []):
            raise RuntimeError(
                f"LightRAG prerequisite missing for {config.query_mode} / "
                f"{config.context_policy}: {key} must include {value}"
            )
    return capabilities


def _empty_search(trace: dict[str, Any], answer: str | None) -> bool:
    """Only native no-context responses bypass prompt assembly and caching."""
    if answer not in {
        "Sorry, I'm not able to provide an answer to that question.[no-context]",
        "No relevant context found for the query.",
    }:
        return False
    if trace.get("status") == "unobserved":
        return trace.get("reason") == "No keywords available for retrieval"
    stages = trace.get("retrieval_stages")
    return (
        trace.get("status") == "observed"
        and trace.get("final_context") == ""
        and isinstance(stages, dict)
        and stages.get("final_context") == []
    )


def _check_query_execution(
    trace: dict[str, Any],
    request: NativeQueryV2,
    *,
    config: LightRAGAdapterConfig,
    policy: dict[str, Any],
    answer: str | None,
) -> tuple[QueryExecution, str | None]:
    """Check native query identity even if no retrieval stages can be mapped."""
    if trace.get("answer_cache_hit", False) is not False:
        return QueryExecution.CONFLICT, "managed LightRAG returned a cached answer"
    question = request.question.strip()
    expected = {
        "user_query": question,
        "query_mode": config.query_mode,
        "max_total_tokens": request.max_context_tokens,
        "protected_text_tokens": config.protected_text_tokens,
        **policy,
    }
    if config.uses_kg:
        expected["schema_version"] = KG_TRACE_VERSION
    optional = {
        "retrieval_candidate_k": request.retrieval_candidate_k,
        "chunk_top_k": request.final_context_k,
        "enable_rerank": config.enable_rerank,
    }
    for key, value in (expected | optional).items():
        if key in trace and (
            type(trace[key]) is not type(value) or trace[key] != value
        ):
            return (
                QueryExecution.CONFLICT,
                f"LightRAG trace differs from request for {key}",
            )
    missing = (expected.keys() | {"system_prompt", "final_prompt"}) - trace.keys()
    if not config.uses_kg and trace.get("schema_version") != KG_TRACE_VERSION:
        return QueryExecution.UNVERIFIED, None
    bypass = not request.generate_answer or _empty_search(trace, answer)
    if not bypass and "answer_cache_hit" not in trace:
        missing.add("answer_cache_hit")
    if missing:
        # A naive target without these fields can still provide its observed
        # stages, but that does not verify its treatment for a strict claim.
        reason = (
            f"LightRAG trace lacks required field {min(missing)}"
            if config.uses_kg and trace
            else None
        )
        return QueryExecution.UNVERIFIED, reason
    system = trace["system_prompt"]
    prompt = trace["final_prompt"]
    if bypass:
        if system is not None or prompt is not None or "answer_cache_hit" in trace:
            return QueryExecution.CONFLICT, "unexpected LightRAG generation trace"
    elif not isinstance(system, str) or not system.strip() or not prompt:
        return QueryExecution.UNVERIFIED, "missing LightRAG generation prompt"
    elif prompt != "\n\n".join((system, "---User Query---", question)):
        return (
            QueryExecution.CONFLICT,
            "LightRAG prompt differs from the submitted query",
        )
    return QueryExecution.VERIFIED, None


class LightRAGAdapter:
    def __init__(
        self, *, connection_mode: str | None = None, service_url: str | None = None
    ) -> None:
        self._connection_mode = connection_mode
        self._gateway = NativeGateway() if managed_call() else None
        if self._gateway and connection_mode == "direct_service":
            raise ValueError("managed LightRAG requires an isolated server")
        self._service_url = service_url
        self._config: LightRAGAdapterConfig | None = None
        self._resolved_config: ResolvedAdapterConfigV2 | None = None
        self._server: subprocess.Popen[str] | None = None
        self._server_log = None
        self._server_log_path: Path | None = None
        self._server_log_redactions: tuple[str, ...] = ()
        self._client: httpx.AsyncClient | None = None
        self._endpoint: str | None = None
        self._closed = False
        self._source_by_file: dict[str, str] = {}
        self._native_docx_provenance_by_document: dict[str, NativeDocxDocumentMap] = {}
        self._runtime_provenance_by_chunk: dict[str, dict[str, Any]] = {}
        self._provenance_map_digest: str | None = None
        self._runtime_chunk_store: dict[str, dict[str, Any]] = {}
        self._native_provenance_manifest: dict[str, Any] | None = None
        self._native_observation_snapshot: NativeObservationSnapshot | None = None
        self._native_observation_status = ObservationStatus.UNOBSERVED
        self._native_observation_reason = "native DOCX ingestion has not run"
        self._index_fingerprint: str | None = None
        self._work_dir: Path | None = None
        self._prepared_system: PreparedSystemV2 | None = None

    async def prepare(
        self,
        original_docx: OriginalDocumentV2,
        resolved_config: ResolvedAdapterConfigV2,
    ) -> PreparedSystemV2:
        if self._gateway:
            config = resolve_config(dict(resolved_config.adapter_config))
            self._gateway.validate_config(config)
            snapshot = resolved_config.index_snapshot
            mount = (
                snapshot is not None and snapshot.preparation_mode == "snapshot_mount"
            )
            await self._gateway.start()
            async with self._gateway.operation(
                mount=mount, require_chat=config.uses_kg and not mount
            ):
                return await self._prepare(original_docx, resolved_config)
        if (
            managed_call()
            or resolved_config.adapter_config.get("embedding_dimension") is not None
        ):
            raise ValueError("managed LightRAG transport was not initialized")
        return await self._prepare(original_docx, resolved_config)

    async def _prepare(
        self,
        original_docx: OriginalDocumentV2,
        resolved_config: ResolvedAdapterConfigV2,
    ) -> PreparedSystemV2:
        prepared = await self._prepare_runtime(
            resolved_config,
            dict(resolved_config.adapter_config),
        )
        ingestion = await self._ingest_document(original_docx, prepared)
        source, runtime, observation = build_prepared_identities(
            document=original_docx,
            runtime_config=prepared.effective_config,
            system_version=prepared.system_version,
            adapter_version=ADAPTER_VERSION,
        )
        if self._native_observation_snapshot is not None:
            snapshot = self._native_observation_snapshot
            if (source, runtime, observation) != (
                snapshot.source_identity,
                snapshot.runtime_profile,
                snapshot.observation_profile,
            ):
                raise RuntimeError("LightRAG prepared identities drifted after ingest")
        if resolved_config.index_snapshot is not None:
            ingestion.details.update(
                snapshot_details(
                    resolved_config,
                    original_docx,
                    identity=WorkerIdentityV2(
                        adapter_id="lightrag",
                        adapter_version=ADAPTER_VERSION,
                        system_id="lightrag",
                        system_version=prepared.system_version,
                    ),
                    build_inputs=snapshot_build_inputs(
                        self._require_prepared(), prepared.effective_config
                    ),
                )
            )
        artifact_digest = ingestion.details.get("index_artifact_digest")
        receipt = IngestionReceiptV2.build(
            document_id=original_docx.document_id,
            source_sha256=original_docx.source_sha256,
            index_fingerprint=ingestion.index_fingerprint,
            index_artifact_digest=(
                str(artifact_digest) if artifact_digest is not None else None
            ),
            details=dict(ingestion.details),
            ingested_documents=(
                0 if ingestion.details.get("ingestion_performed") is False else 1
            ),
        )
        self._prepared_system = PreparedSystemV2.build(
            effective_config=prepared.effective_config,
            source_identity=source,
            runtime_profile=runtime,
            observation_profile=observation,
            ingestion_receipt=receipt,
        )
        return self._prepared_system

    async def _prepare_runtime(
        self, resolved_config: ResolvedAdapterConfigV2, config: dict[str, Any]
    ) -> _RuntimePreparation:
        if self._closed:
            raise RuntimeError("adapter is closed")
        if self._config is not None:
            raise RuntimeError("adapter is already prepared")
        if self._connection_mode == "direct_service":
            config = {"service_url": self._service_url, **config}
        effective = resolve_config(config)
        if self._connection_mode and (
            self._connection_mode != effective.connection_mode
            or self._service_url != effective.service_url
        ):
            raise ValueError("connection differs from Worker launch configuration")
        work_dir = Path(resolved_config.work_dir).resolve()
        snapshot = resolved_config.index_snapshot
        if snapshot and effective.connection_mode == "direct_service":
            raise ValueError("unverified direct service cannot prepare index snapshots")
        if snapshot and snapshot.preparation_mode == "snapshot_mount":
            verify_staged_index(resolved_config)
            if {path.name for path in work_dir.iterdir()} != {"storage"}:
                raise RuntimeError("unexpected files beside staged index")
        elif work_dir.exists() and any(work_dir.iterdir()):
            raise RuntimeError(
                "run work directory is not empty; refusing stale index reuse"
            )
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "inputs").mkdir()
        (work_dir / "storage").mkdir(exist_ok=True)

        self._resolved_config = resolved_config
        self._config = effective
        self._work_dir = work_dir
        if effective.connection_mode == "direct_service":
            health = await self._connect_direct_service(effective)
            capabilities = target_capabilities(effective, health)
            observation = {
                "status": _direct_status(health),
                "evaluation_capabilities": capabilities,
            }
            health_digest = hashlib.sha256(
                json.dumps(observation, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            return _RuntimePreparation(
                effective_config={
                    **effective.model_dump(
                        mode="json",
                        exclude={"model", "service_url", "embedding_dimension"},
                    ),
                    "ingestion_policy": {
                        "ingestion_performed": False,
                        "external_preexisting_index": True,
                    },
                    "runtime": {
                        "connection_mode": "direct_service",
                        "evaluation_capabilities": capabilities,
                        "service_endpoint_digest": hashlib.sha256(
                            (effective.service_url or "").encode()
                        ).hexdigest(),
                        "health_observation_digest": health_digest,
                        "model_identity": "service_managed_unverified",
                    },
                    "model_digests": {},
                    "model_artifacts": {},
                    "cache_policy": {"answer": "external_service_owned"},
                    "isolation": "external_preexisting_service",
                    "provenance_capability": "answer_only",
                    "code_identity": {
                        "adapter": installed_identity("rag-eval-adapter-lightrag")
                    },
                },
                system_version=DIRECT_SERVICE_VERSION,
            )
        target_digest = package_source_digest("lightrag")
        if (
            effective.expected_target_source_digest is not None
            and target_digest != effective.expected_target_source_digest
        ):
            raise RuntimeError(
                "installed LightRAG target source digest differs from plan"
            )
        health = await self._start_server(work_dir)
        capabilities = target_capabilities(effective, health)
        target = code_identity()
        core_version = health.get("core_version")
        if core_version and core_version != target["lightrag"]["package_version"]:
            raise RuntimeError("LightRAG server and installed version differ")
        observed = health.get("configuration") or {}
        if self._gateway:
            runtime_identity = self._gateway.verify_runtime(observed)
            model_artifacts = {
                role: binding.artifact.model_dump(mode="json")
                for role, binding in self._gateway.bindings.items()
            }
        else:
            runtime_identity = safe_runtime_identity(
                build_server_environment(effective, work_dir)
            )
            for name in (
                "llm_binding",
                "llm_model",
                "llm_binding_host",
                "embedding_binding",
                "embedding_model",
                "embedding_binding_host",
            ):
                if isinstance(observed.get(name), str) and observed[name]:
                    runtime_identity[name] = observed[name]
            model_artifacts = await ollama_model_artifacts(runtime_identity)
        kg_model = None
        if effective.uses_kg:
            if self._gateway:
                kg_model = self._gateway.bindings["llm"].artifact.model_dump(
                    mode="json", exclude={"resolved_at"}
                )
            else:
                kg_model = await extraction_model_identity(
                    runtime_identity, model_artifacts
                )
        if snapshot:
            required = {"embedding": model_artifacts.get("embedding")}
            if effective.uses_kg:
                required["KG extraction"] = kg_model
            for role, model in required.items():
                if (
                    not model
                    or not model.get("verified")
                    or not (
                        model.get("resolved_digest")
                        or (self._gateway and model.get("revision"))
                    )
                ):
                    raise RuntimeError(
                        f"LightRAG snapshot requires a verified {role} model digest"
                    )
        return _RuntimePreparation(
            effective_config={
                **effective.model_dump(
                    mode="json",
                    exclude={"embedding_dimension"}
                    if effective.embedding_dimension is None
                    else None,
                ),
                **(self._gateway.details if self._gateway else {}),
                "ingestion_policy": {
                    "parser": "native",
                    "process_options": effective.process_options,
                    "kg_extraction": effective.uses_kg,
                    "kg_extraction_model": kg_model,
                },
                "runtime": runtime_identity,
                "evaluation_capabilities": capabilities,
                "target_source_digest": target_digest,
                "tokenizer": {
                    "package": "tiktoken",
                    "version": installed_version("tiktoken"),
                    "model": observed.get("tiktoken_model_name"),
                },
                "model_digests": model_digests(model_artifacts),
                "model_artifacts": model_artifacts,
                "prompt_digests": {
                    "lightrag_prompt_sources": package_prompt_digest("lightrag")
                },
                "cache_policy": {"answer": False, "query": False, "llm": False},
                "isolation": "run_scoped_managed_process",
                "code_identity": target,
            },
            system_version=system_version(),
        )

    async def health(self) -> NativeHealthReportV2:
        if self._closed:
            return NativeHealthReportV2(status="closed", ready=False)
        if self._connection_mode == "direct_service" or (
            self._config is not None and self._config.connection_mode == "direct_service"
        ):
            try:
                if self._client is None:
                    self._open_direct_client(self._service_url)
                payload = await self._get_json("/health", timeout=2.0)
            except (httpx.HTTPError, TypeError, ValueError, RuntimeError):
                return NativeHealthReportV2(
                    status="failed",
                    ready=False,
                    details={"reason": "external service health request failed"},
                )
            observed_status = _direct_status(payload)
            ready = observed_status in DIRECT_SERVICE_READY_STATUSES
            return NativeHealthReportV2(
                status=observed_status,
                ready=ready,
                details={
                    "endpoint": "external_service",
                    "prepared": self._prepared_system is not None,
                    "provenance_capability": "answer_only",
                    **(
                        {"evaluation_capabilities": _direct_capabilities(payload)}
                        if ready
                        else {"reason": "external service health is not ready"}
                    ),
                },
            )
        if self._server is None:
            capabilities = _installed_capabilities()
            if capabilities is None:
                return NativeHealthReportV2(
                    status="missing_dependency",
                    ready=False,
                    details={
                        "prepared": False,
                        "required_module": "lightrag.api.lightrag_server",
                    },
                )
            return NativeHealthReportV2(
                status="initialized",
                ready=True,
                details={
                    "prepared": False,
                    "target_source_digest": package_source_digest("lightrag"),
                    "evaluation_capabilities": capabilities,
                    **(self._gateway.details if self._gateway else {}),
                },
            )
        if self._server.poll() is not None:
            return NativeHealthReportV2(
                status="failed",
                ready=False,
                details={"server_exit_code": self._server.returncode},
            )
        try:
            payload = await self._get_json("/health", timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            return NativeHealthReportV2(
                status="starting", ready=False, details={"reason": str(exc)}
            )
        return NativeHealthReportV2(
            status=str(payload.get("status") or "ready"),
            ready=True,
            details={
                "endpoint": "loopback",
                "prepared": True,
                **(self._gateway.details if self._gateway else {}),
            },
        )

    async def _ingest_document(
        self, document: OriginalDocumentV2, prepared: _RuntimePreparation
    ) -> _IngestionOutcome:
        config = self._require_prepared()
        self._source_by_file = {}
        self._native_docx_provenance_by_document = {}
        self._runtime_chunk_store = {}
        self._native_provenance_manifest = None
        self._native_observation_snapshot = None
        self._native_observation_status = ObservationStatus.UNOBSERVED
        self._native_observation_reason = "native DOCX observation was not admitted"
        if config.connection_mode == "direct_service":
            _source_name, source_bytes = self._materialize_document(0, document)
            if hashlib.sha256(source_bytes).hexdigest() != document.source_sha256:
                raise ValueError("source checksum does not match the staged DOCX")
            self._native_observation_status = ObservationStatus.UNSUPPORTED
            self._native_observation_reason = (
                "external pre-existing LightRAG indexes do not expose a verified "
                "canonical provenance contract"
            )
            service_identity = hashlib.sha256(
                (config.service_url or "").encode("utf-8")
            ).hexdigest()
            self._index_fingerprint = hashlib.sha256(
                f"external-service\0{service_identity}".encode("utf-8")
            ).hexdigest()
            return _IngestionOutcome(
                index_fingerprint=self._index_fingerprint,
                details={
                    "failed_documents": 0,
                    "ingestion_performed": False,
                    "external_preexisting_index": True,
                    "external_service_identity_digest": service_identity,
                    "provenance_capability": "answer_only",
                    "native_observation": {
                        "observation_status": self._native_observation_status.value,
                        "reason": self._native_observation_reason,
                    },
                },
            )
        digest = hashlib.sha256()
        digest.update(
            json.dumps(
                ingestion_identity(config), sort_keys=True, separators=(",", ":")
            ).encode()
        )
        source_name, source_bytes = self._materialize_document(0, document)
        digest.update(document.document_id.encode())
        digest.update(b"\0")
        digest.update(source_bytes)
        digest.update(b"\0")
        self._source_by_file[source_name] = document.document_id
        native_docx = self._load_native_docx_provenance(document)
        if native_docx is not None:
            observed_source_sha = hashlib.sha256(source_bytes).hexdigest()
            if native_docx.source_sha256 != observed_source_sha:
                raise ValueError(
                    "native canonical provenance source checksum does not "
                    "match the uploaded DOCX"
                )
            self._native_docx_provenance_by_document[document.document_id] = native_docx
            digest.update(native_docx.canonical_sidecar_sha256.encode())
            digest.update(b"\0")

        snapshot = self._require_resolved_config().index_snapshot
        if snapshot is None or snapshot.preparation_mode == "fresh_build":
            try:
                response = await self._post_document(
                    source_name,
                    source_bytes,
                    document.media_type,
                )
                track_id = response.get("track_id")
                if not isinstance(track_id, str) or not track_id:
                    raise RuntimeError("LightRAG ingestion did not return a track_id")
                await self._wait_for_ingestion(track_id)
            except Exception as exc:
                raise RuntimeError(
                    "LightRAG ingestion failed: "
                    f"{type(exc).__name__}: {exception_diagnostic(exc)}"
                ) from exc
        provenance_manifest = self._build_ingestion_provenance_manifest()
        provenance_path = self._require_work_dir() / "canonical-provenance-map.json"
        self._provenance_map_digest = write_provenance_manifest(
            provenance_path, provenance_manifest
        )
        self._runtime_provenance_by_chunk = provenance_manifest["runtime_chunks"]
        if (
            len(self._native_docx_provenance_by_document) == 1
            and self._native_provenance_manifest is not None
        ):
            native_document = next(
                iter(self._native_docx_provenance_by_document.values())
            )
            try:
                self._native_observation_snapshot = build_native_observation_snapshot(
                    document=native_document,
                    stored_chunks=self._runtime_chunk_store,
                    provenance_manifest=self._native_provenance_manifest,
                    runtime_config=prepared.effective_config,
                    system_version=prepared.system_version,
                    adapter_version=ADAPTER_VERSION,
                )
                self._native_observation_status = ObservationStatus.OBSERVED
                self._native_observation_reason = "observed"
            except Exception as exc:  # noqa: BLE001
                # Observation is fail-closed independently of native ingestion:
                # an invalid proof never changes LightRAG's indexed system.
                self._native_observation_status = ObservationStatus.CORRUPTED
                self._native_observation_reason = exception_diagnostic(exc)
        else:
            self._native_observation_reason = (
                "Wire 2.0 requires exactly one native DOCX canonical catalog"
            )
        self._index_fingerprint = digest.hexdigest()
        provenance_statuses: dict[str, int] = {}
        for mapping in self._runtime_provenance_by_chunk.values():
            status = str(mapping.get("provenance_status") or "missing")
            provenance_statuses[status] = provenance_statuses.get(status, 0) + 1
        details: dict[str, Any] = {
            "failed_documents": 0,
            "system_version": prepared.system_version,
            **{
                key: prepared.effective_config[key]
                for key in (
                    "code_identity",
                    "target_source_digest",
                    "tokenizer",
                    "evaluation_capabilities",
                    "ingestion_policy",
                    "model_digests",
                    "query_mode",
                    "context_policy",
                    "protected_text_tokens",
                    "max_entity_tokens",
                    "max_relation_tokens",
                    "max_context_tokens",
                )
                if key in prepared.effective_config
            },
            "canonical_provenance_map_digest": self._provenance_map_digest,
            "canonical_provenance_map_path": "canonical-provenance-map.json",
            "canonical_provenance_documents": len(
                self._native_docx_provenance_by_document
            ),
            "runtime_chunk_provenance": provenance_statuses,
            "native_observation": {
                "observation_status": self._native_observation_status.value,
                "reason": self._native_observation_reason,
            },
            "native_source_pins": {
                document_id: {
                    "source_sha256": native.source_sha256,
                    "canonical_sidecar_sha256": native.canonical_sidecar_sha256,
                    "canonicalizer": native.canonicalizer,
                }
                for document_id, native in sorted(
                    self._native_docx_provenance_by_document.items()
                )
            },
        }
        if snapshot is None:
            details["index_artifact_digest"] = directory_digest(
                self._require_work_dir() / "storage"
            )
        return _IngestionOutcome(
            index_fingerprint=self._index_fingerprint,
            details=details,
        )

    async def query(
        self,
        prepared_system: PreparedSystemV2,
        request: NativeQueryV2,
    ) -> AdapterRunResultV2:
        if self._prepared_system is None or prepared_system != self._prepared_system:
            raise ValueError("query references a different prepared system")
        config = self._require_prepared()
        candidate_k = request.retrieval_candidate_k
        context_k = request.final_context_k
        max_tokens = request.max_context_tokens
        if candidate_k > 1000 or max_tokens > 1_000_000:
            raise ValueError("query exceeds LightRAG retrieval or token limits")
        if config.protected_text_tokens and config.protected_text_tokens > max_tokens:
            raise ValueError("protected_text_tokens exceeds query max_context_tokens")
        policy = config.model_dump(
            include={
                "context_policy",
                "protected_text_tokens",
                "max_entity_tokens",
                "max_relation_tokens",
            },
            exclude_none=True,
        )
        observe_stages = config.connection_mode == "managed_worker"
        payload = {
            "query": request.question,
            "mode": config.query_mode,
            **policy,
            "retrieval_candidate_k": candidate_k,
            "chunk_top_k": context_k,
            "max_total_tokens": max_tokens,
            "enable_rerank": config.enable_rerank,
            "evaluation_trace": observe_stages,
            "include_references": observe_stages,
            "include_chunk_content": observe_stages,
            "stream": False,
        }
        payload.update(generation_payload(config, request.generation_options))
        started = monotonic()
        endpoint = "/query" if request.generate_answer else "/query/data"
        stop_reason = None
        if self._gateway:
            async with self._gateway.operation(
                require_chat=config.uses_kg, require_answer=request.generate_answer
            ) as completion:
                response = await self._post_json(endpoint, payload)
            stop_reason = completion.reason_for(response.get("response"))
        elif managed_call():
            raise ValueError("managed LightRAG transport was not initialized")
        else:
            response = await self._post_json(endpoint, payload)
        elapsed = monotonic() - started
        text = response.get("response") if request.generate_answer else None
        answer = (
            ContentObservation.generated(
                text,
                truncated=response.get("response_truncated"),
                stop_reason=stop_reason,
            )
            if isinstance(text, str)
            else None
        )
        if config.connection_mode == "direct_service":
            if request.generate_answer and answer is None:
                return unavailable_native_result(
                    prepared=prepared_system,
                    query=request,
                    status=ObservationStatus.FAILED,
                    reason="external LightRAG answer response is malformed",
                    answer=None,
                    telemetry={
                        "latency": {"native_query_latency": elapsed},
                        "native_query_executions": 1,
                        "provenance_capability": "answer_only",
                    },
                )
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=ObservationStatus.UNSUPPORTED,
                reason=self._native_observation_reason,
                answer=answer,
                telemetry={
                    "latency": {"native_query_latency": elapsed},
                    "native_query_executions": 1,
                    "provenance_capability": "answer_only",
                },
            )
        trace = response.get("evaluation_trace")
        if trace is not None and not isinstance(trace, dict):
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=ObservationStatus.CORRUPTED,
                reason="LightRAG did not return the requested evaluation trace",
                answer=answer,
                telemetry={
                    "latency": {"native_query_latency": elapsed},
                    "native_query_executions": 1,
                },
            )
        trace = trace or {}
        stages = trace.get("retrieval_stages")
        if request.generate_answer and answer is None:
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=ObservationStatus.FAILED,
                reason="LightRAG answer response is malformed",
                answer=None,
                telemetry={
                    "latency": {"native_query_latency": elapsed},
                    "native_query_executions": 1,
                },
            )
        telemetry = {
            "latency": {"native_query_latency": elapsed},
            "native_query_executions": 1,
            "query_mode": config.query_mode,
            "retrieval_candidate_k": candidate_k,
            "chunk_top_k": context_k,
            **policy,
            "max_total_tokens": max_tokens,
            "index_fingerprint": self._index_fingerprint,
            "core_trace_schema": trace.get("schema_version"),
            "token_usage": (
                response.get("token_usage")
                if isinstance(response.get("token_usage"), dict)
                else None
            ),
        }
        execution, conflict = _check_query_execution(
            trace, request, config=config, policy=policy, answer=text
        )
        telemetry["query_execution"] = execution.value
        if conflict:
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=ObservationStatus.CORRUPTED,
                reason=conflict,
                answer=answer,
                telemetry=telemetry,
            )
        snapshot = self._native_observation_snapshot
        if snapshot is None:
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=self._native_observation_status,
                reason=self._native_observation_reason,
                answer=answer,
                telemetry=telemetry,
            )
        try:
            if trace.get("status", "observed") != "observed":
                stages = None
            if stages is not None and not isinstance(stages, dict):
                raise TypeError("LightRAG retrieval stages are malformed")
            # KG modes merge extra graph candidates with vector hits. The
            # requested vector depth does not bound the merged chunk stream.
            candidate_cutoff = None if config.uses_kg else candidate_k
            result = build_native_run_result_v2(
                snapshot=snapshot,
                case_id=request.case_id,
                retrieval_stages=stages or {},
                evaluation_trace=trace,
                final_prompt=trace.get("final_prompt"),
                answer=answer,
                candidate_cutoff=candidate_cutoff,
                ranked_cutoff=context_k if config.enable_rerank else candidate_cutoff,
                context_cutoff=context_k,
                generate_answer=request.generate_answer,
            )
        except (TypeError, ValueError) as exc:
            return unavailable_native_result(
                prepared=prepared_system,
                query=request,
                status=ObservationStatus.CORRUPTED,
                reason=exception_diagnostic(exc),
                answer=answer,
                telemetry=telemetry,
            )
        return result.model_copy(update={"telemetry": telemetry})

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._gateway:
            await self._gateway.close()
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        server, self._server = self._server, None
        if server is not None and server.poll() is None:
            server.terminate()
            try:
                await asyncio.to_thread(server.wait, 5)
            except subprocess.TimeoutExpired:
                server.kill()
                await asyncio.to_thread(server.wait, 5)
        if self._server_log is not None:
            self._server_log.close()
            self._server_log = None
        if self._server_log_path is not None:
            redact_runtime_endpoints_in_logs(
                self._server_log_path.parent, self._server_log_redactions
            )
            self._server_log_path = None
            self._server_log_redactions = ()

    async def _start_server(self, work_dir: Path) -> dict[str, Any]:
        assert self._config is not None
        port = reserve_loopback_port()
        self._endpoint = f"http://127.0.0.1:{port}"
        self._server_log_path = work_dir / "lightrag-server.log"
        self._server_log = self._server_log_path.open("a", encoding="utf-8")
        environment = build_server_environment(self._config, work_dir)
        if self._gateway:
            self._gateway.configure(environment, self._config)
        self._server_log_redactions = runtime_log_redactions(environment)
        resolved = self._require_resolved_config()
        # LightRAG embeds its workspace name in storage paths. Both arms
        # must open the original namespace inside their own isolated copies.
        workspace = (
            "eval_index" if resolved.index_snapshot else f"eval_{resolved.run_id}"
        )
        command = [
            sys.executable,
            "-P",
            "-m",
            "lightrag.api.lightrag_server",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--working-dir",
            str(work_dir / "storage"),
            "--input-dir",
            str(work_dir / "inputs"),
            "--workspace",
            workspace,
            "--workers",
            "1",
        ]
        self._server = subprocess.Popen(
            command,
            cwd=work_dir,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=self._server_log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        # This client only ever talks to the adapter-owned loopback server.
        # Inheriting a developer's HTTP(S)/SOCKS proxy turns that private
        # request into an external route (or a proxy connection failure),
        # which made a successfully started LightRAG process look unhealthy.
        self._client = httpx.AsyncClient(
            base_url=self._endpoint,
            headers={"X-API-Key": self._gateway.server_key} if self._gateway else {},
            timeout=180.0,
            trust_env=False,
        )
        deadline = monotonic() + self._config.server_start_timeout_seconds
        while monotonic() < deadline:
            if self._server.poll() is not None:
                self._redact_server_logs()
                raise RuntimeError(
                    f"managed LightRAG server exited with code {self._server.returncode}"
                )
            try:
                health = await self._get_json("/health", timeout=2.0)
                if str(health.get("status", "")).lower() == "healthy":
                    return health
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.2)
        self._redact_server_logs()
        raise TimeoutError("managed LightRAG server did not become healthy")

    def _open_direct_client(self, service_url: str | None) -> None:
        if not service_url:
            raise ValueError("direct service URL is required")
        self._endpoint = service_url
        api_key = os.getenv("LIGHTRAG_API_KEY", "").strip()
        headers = {"X-API-Key": api_key} if api_key else None
        self._client = httpx.AsyncClient(
            base_url=self._endpoint,
            headers=headers,
            timeout=180.0,
            trust_env=False,
            follow_redirects=False,
        )

    async def _connect_direct_service(
        self, config: LightRAGAdapterConfig
    ) -> dict[str, Any]:
        try:
            if self._client is None:
                self._open_direct_client(config.service_url)
            payload = await self._get_json("/health", timeout=5.0)
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError):
            raise RuntimeError("external LightRAG health request failed") from None
        if _direct_status(payload) not in DIRECT_SERVICE_READY_STATUSES:
            raise RuntimeError("external LightRAG health response is not ready")
        return payload

    def _redact_server_logs(self) -> None:
        if self._server_log is not None:
            self._server_log.flush()
        if self._server_log_path is not None:
            redact_runtime_endpoints_in_logs(
                self._server_log_path.parent, self._server_log_redactions
            )

    async def _wait_for_ingestion(self, track_id: str) -> None:
        assert self._config is not None
        deadline = monotonic() + self._config.ingestion_timeout_seconds
        while monotonic() < deadline:
            payload = await self._get_json(
                f"/documents/track_status/{track_id}", timeout=30.0
            )
            documents = payload.get("documents")
            if isinstance(documents, list) and documents:
                statuses = {
                    str(item.get("status", "")).lower()
                    for item in documents
                    if isinstance(item, dict)
                }
                if statuses and statuses <= {"processed"}:
                    return
                if "failed" in statuses:
                    messages = [
                        str(item.get("error_msg") or "failed")
                        for item in documents
                        if isinstance(item, dict)
                    ]
                    raise RuntimeError(
                        f"LightRAG document processing failed: {messages}"
                    )
            await asyncio.sleep(self._config.poll_interval_seconds)
        raise TimeoutError(f"LightRAG ingestion timed out for track {track_id}")

    async def _get_json(self, path: str, *, timeout: float) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError("LightRAG client is not initialized")
        response = await self._client.get(path, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("LightRAG returned a non-object response")
        return payload

    async def _post_json(
        self, path: str, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError("LightRAG client is not initialized")
        request_timeout = (
            timeout
            if timeout is not None
            else self._require_prepared().query_timeout_seconds
            + QUERY_RESPONSE_GRACE_SECONDS
        )
        response = await self._client.post(path, json=payload, timeout=request_timeout)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise RuntimeError("LightRAG returned a non-object response")
        return body

    async def _post_document(
        self, filename: str, content: bytes, mime_type: str
    ) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError("LightRAG client is not initialized")
        config = self._require_prepared()
        response = await self._client.post(
            "/documents/upload",
            files={"file": (filename, content, mime_type)},
            data={"process_options": config.process_options},
            timeout=config.ingestion_timeout_seconds,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise RuntimeError("LightRAG returned a non-object response")
        return body

    def _load_native_docx_provenance(
        self, document: OriginalDocumentV2
    ) -> NativeDocxDocumentMap | None:
        """Load a v2 table graph for a source-only native DOCX.

        Unlike the v1 source-text bridge, this mapping does not claim that the
        adapter knows LightRAG's parsed document stream. It permits only an
        exact, unique table-grid equivalence later, when the runtime chunk is
        available. All other native content remains deliberately unmapped.
        """

        raw_path = document.canonical_catalog_path
        raw_digest = document.canonical_catalog_sha256
        if not isinstance(raw_path, str) or Path(raw_path).name != raw_path:
            raise ValueError("canonical provenance path is not a safe staged filename")
        if not raw_path.lower().endswith(".jsonl"):
            return None
        if (
            not isinstance(raw_digest, str)
            or len(raw_digest) != 64
            or any(character not in "0123456789abcdef" for character in raw_digest)
        ):
            raise ValueError("canonical provenance digest is malformed")
        sidecar_path = Path(self._require_resolved_config().source_dir) / raw_path
        if not sidecar_path.is_file():
            raise ValueError("canonical provenance sidecar is missing from source sandbox")
        native = load_native_docx_document_map(
            document_id=document.document_id,
            sidecar_path=sidecar_path,
            expected_sidecar_sha256=raw_digest,
        )
        return (
            native
            if native.canonicalizer in SUPPORTED_NATIVE_DOCX_CANONICALIZERS
            else None
        )

    def _materialize_document(
        self, index: int, document: OriginalDocumentV2
    ) -> tuple[str, bytes]:
        """Checksum the one original DOCX inside the worker source sandbox."""

        if Path(document.source_path).suffix.lower() != ".docx":
            raise ValueError("Native v2 accepts only DOCX input")
        source_root = Path(self._require_resolved_config().source_dir).resolve()
        source_path = (source_root / document.source_path).resolve()
        try:
            source_path.relative_to(source_root)
        except ValueError as exc:
            raise ValueError("source_path escapes the prepared source sandbox") from exc
        if not source_path.is_file():
            raise ValueError("source-only document is missing from source sandbox")
        payload = source_path.read_bytes()
        observed_digest = hashlib.sha256(payload).hexdigest()
        if observed_digest != document.source_sha256:
            raise ValueError("source-only DOCX checksum does not match OriginalDocumentV2")
        return safe_source_name(index, document.document_id, source_path.suffix), payload

    def _build_ingestion_provenance_manifest(self) -> dict[str, Any]:
        if not self._native_docx_provenance_by_document:
            self._runtime_chunk_store = {}
            self._native_provenance_manifest = None
            return {"runtime_chunks": {}}
        payload = self._load_authoritative_text_chunk_store(
            purpose="native DOCX provenance"
        )
        native_docx_manifest = build_native_docx_provenance_manifest(
            documents=self._native_docx_provenance_by_document,
            document_by_file=self._source_by_file,
            stored_chunks=payload,
        )
        self._native_provenance_manifest = native_docx_manifest
        return native_docx_manifest

    def _load_authoritative_text_chunk_store(
        self, *, purpose: str
    ) -> dict[str, dict[str, Any]]:
        candidates = sorted(
            (self._require_work_dir() / "storage").rglob("kv_store_text_chunks.json")
        )
        if len(candidates) != 1:
            raise RuntimeError(
                f"LightRAG {purpose} requires one authoritative text chunk "
                f"store; observed {len(candidates)}"
            )
        payload = json.loads(candidates[0].read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or any(
            not isinstance(value, dict) for value in payload.values()
        ):
            raise RuntimeError("LightRAG text chunk store is malformed")
        self._runtime_chunk_store = {
            str(key): dict(value) for key, value in payload.items()
        }
        return self._runtime_chunk_store

    def _require_prepared(self) -> LightRAGAdapterConfig:
        if self._closed:
            raise RuntimeError("adapter is closed")
        if self._config is None:
            raise RuntimeError("adapter is not prepared")
        if self._config.connection_mode == "direct_service" and self._client is None:
            raise RuntimeError("direct LightRAG client is not prepared")
        if self._config.connection_mode == "managed_worker" and (
            self._server is None or self._server.poll() is not None
        ):
            raise RuntimeError(
                "managed LightRAG server is not running"
            )
        return self._config

    def _require_work_dir(self) -> Path:
        if self._work_dir is None:
            raise RuntimeError("adapter work directory is not initialized")
        return self._work_dir

    def _require_resolved_config(self) -> ResolvedAdapterConfigV2:
        if self._resolved_config is None:
            raise RuntimeError("adapter has no resolved Native v2 configuration")
        return self._resolved_config


def exception_diagnostic(exc: BaseException) -> str:
    """Return a non-empty diagnostic without discarding the exception type."""

    message = str(exc).strip() or "<no message>"
    return f"{type(exc).__name__}: {message}"


def build_server_environment(
    config: LightRAGAdapterConfig, work_dir: Path
) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "PATH",
            "TIKTOKEN_CACHE_DIR",
            "VIRTUAL_ENV",
            "CONDA_PREFIX",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "LLM_BINDING",
            "LLM_BINDING_API_KEY",
            "LLM_MODEL",
            "LLM_BINDING_HOST",
            "OLLAMA_HOST",
            "QUERY_LLM_BINDING",
            "QUERY_LLM_BINDING_API_KEY",
            "QUERY_LLM_MODEL",
            "QUERY_LLM_BINDING_HOST",
            "EMBEDDING_BINDING",
            "EMBEDDING_BINDING_API_KEY",
            "EMBEDDING_MODEL",
            "EMBEDDING_BINDING_HOST",
        }
    }
    environment.update(
        {
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "LIGHTRAG_DISABLE_EVAL_JOBS": "1",
            "LIGHTRAG_DISABLE_WEBUI": "1",
            "AUTH_ACCOUNTS": "",
            "LIGHTRAG_API_KEY": "",
            "LIGHTRAG_KV_STORAGE": "JsonKVStorage",
            "LIGHTRAG_DOC_STATUS_STORAGE": "JsonDocStatusStorage",
            "LIGHTRAG_GRAPH_STORAGE": "NetworkXStorage",
            "LIGHTRAG_VECTOR_STORAGE": "NanoVectorDBStorage",
            "WORKING_DIR": str(work_dir / "storage"),
            "INPUT_DIR": str(work_dir / "inputs"),
            "CHUNK_SIZE": str(config.chunking.chunk_token_size),
            "CHUNK_OVERLAP_SIZE": str(config.chunking.chunk_overlap_token_size),
            "LIGHTRAG_PARSER": "*:native" if config.uses_kg else "*:native-!",
            "ENABLE_LLM_CACHE": "0",
            "ENABLE_LLM_CACHE_FOR_EXTRACT": "0",
            "LIGHTRAG_EXACT_ID_TYPES": ",".join(
                value.upper() for value in config.exact_id_types
            ),
            "LIGHTRAG_RANKING_STRATEGY": config.ranking_strategy,
            "LIGHTRAG_TABLE_PRECEDING_CONTEXT": bool_env(
                config.table_preceding_context
            ),
            "LIGHTRAG_TABLE_STRUCTURED_ENVELOPE": bool_env(
                config.table_structured_envelope
            ),
            "LIGHTRAG_TABLE_VIEW": bool_env(config.table_view),
            "LIGHTRAG_TABLE_ROW_VIEW": bool_env(config.table_row_view),
            "ENTITY_EXTRACTION_INSTRUCTION_PROFILE": config.entity_extraction_instruction_profile,
            "RERANK_BY_DEFAULT": bool_env(config.enable_rerank),
            "RERANK_BINDING": "cohere" if config.enable_rerank else "null",
            "RERANK_MODEL": config.rerank_model or "",
            "OLLAMA_LLM_NUM_CTX": str(config.model.llm_num_ctx),
            "QUERY_OLLAMA_LLM_NUM_CTX": str(config.model.llm_num_ctx),
            # Do not use global LLM_TIMEOUT here: the evaluation contract is
            # specifically about answer generation, and the query role is the
            # only LLM role reached by a query request.
            "QUERY_LLM_TIMEOUT": str(config.query_timeout_seconds),
        }
    )
    apply_model_environment(environment, config.model)
    apply_generation_environment(environment, config)
    return environment


def redact_runtime_endpoints_in_log(path: Path, values: Iterable[str]) -> None:
    """Remove launch-only endpoint/credential values from persisted logs.

    Do not retain a digest of a credential: low-entropy tokens can otherwise
    be guessed offline from the supposedly sanitized run artifact.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for value in sorted(set(values), key=len, reverse=True):
        text = text.replace(value, "[redacted runtime value]")
    path.write_text(text, encoding="utf-8")


def runtime_log_redactions(environment: dict[str, str]) -> tuple[str, ...]:
    """Return launch-only endpoints and credentials that logs must never retain."""

    return tuple(
        value
        for key, value in environment.items()
        if (key.endswith("_HOST") or key.endswith("_API_KEY")) and value
    )


def redact_runtime_endpoints_in_logs(directory: Path, values: Iterable[str]) -> None:
    for path in directory.glob("*.log"):
        redact_runtime_endpoints_in_log(path, values)


def ingestion_identity(config: LightRAGAdapterConfig) -> dict[str, Any]:
    return {
        "process_options": config.process_options,
        **(
            {"embedding_dimension": config.embedding_dimension}
            if config.embedding_dimension is not None
            else {}
        ),
        "chunking": config.chunking.model_dump(mode="json"),
        "table_preceding_context": config.table_preceding_context,
        "table_structured_envelope": config.table_structured_envelope,
        "table_view": config.table_view,
        "table_row_view": config.table_row_view,
        **(
            {
                "entity_extraction_instruction_profile": config.entity_extraction_instruction_profile,
                "llm_binding": config.model.llm_binding or os.getenv("LLM_BINDING"),
                "llm_model": config.model.llm_model or os.getenv("LLM_MODEL"),
                "llm_num_ctx": config.model.llm_num_ctx,
            }
            if config.uses_kg
            else {}
        ),
        "embedding_binding": config.model.embedding_binding
        or os.getenv("EMBEDDING_BINDING"),
        "embedding_model": config.model.embedding_model or os.getenv("EMBEDDING_MODEL"),
        "embedding_host": config.model.embedding_host
        or os.getenv("EMBEDDING_BINDING_HOST")
        or os.getenv("OLLAMA_HOST"),
        "system_version": system_version(),
    }


def snapshot_build_inputs(
    config: LightRAGAdapterConfig, effective: dict[str, Any]
) -> dict[str, Any]:
    """Freeze index inputs without answer model, reranking or query policy."""
    inputs = ingestion_identity(config)
    runtime = effective["runtime"]
    inputs.pop("embedding_host")
    for role in ("embedding", "llm") if config.uses_kg else ("embedding",):
        for suffix in ("model", "binding"):
            key = f"{role}_{suffix}"
            inputs[key] = runtime.get(key)
        endpoint = runtime.get(f"{role}_binding_host") or runtime.get("ollama_host")
        inputs[f"{role}_endpoint_digest"] = (
            hashlib.sha256(endpoint.encode()).hexdigest() if endpoint else None
        )
    return {
        **inputs,
        "ingestion_policy": effective["ingestion_policy"],
        "embedding_digest": effective["model_digests"].get("embedding"),
        "tokenizer": effective["tokenizer"],
        "code_identity": effective["code_identity"],
        "target_source_digest": effective["target_source_digest"],
    }


def safe_runtime_identity(environment: dict[str, str]) -> dict[str, str | None]:
    return {
        name.lower(): environment.get(name)
        for name in (
            "LLM_BINDING",
            "LLM_MODEL",
            "QUERY_LLM_BINDING",
            "QUERY_LLM_MODEL",
            "QUERY_LLM_BINDING_HOST",
            "EMBEDDING_BINDING",
            "EMBEDDING_MODEL",
            "EMBEDDING_BINDING_HOST",
            "LLM_BINDING_HOST",
            "OLLAMA_HOST",
        )
    }


def is_loopback_endpoint(value: str) -> bool:
    """Return whether an HTTP endpoint must bypass ambient proxy settings.

    The adapter's managed LightRAG service always binds to loopback.  Ollama is
    commonly local too, while an explicitly configured remote model host may
    legitimately depend on a proxy.  Classify only unambiguous loopback hosts
    here; do not perform DNS resolution or widen the bypass to private networks.
    """

    host = urlsplit(value).hostname
    if host is None:
        return False
    return host.casefold().rstrip(".") in {"127.0.0.1", "localhost", "::1"}


async def ollama_model_artifacts(
    identity: dict[str, str | None],
) -> dict[str, dict[str, Any]]:
    roles = {
        "llm": (
            identity.get("query_llm_binding") or identity.get("llm_binding"),
            identity.get("query_llm_model") or identity.get("llm_model"),
            identity.get("query_llm_binding_host")
            or identity.get("llm_binding_host")
            or identity.get("ollama_host")
            or "http://127.0.0.1:11434",
        ),
        "embedding": (
            identity.get("embedding_binding"),
            identity.get("embedding_model"),
            identity.get("embedding_binding_host")
            or identity.get("ollama_host")
            or "http://127.0.0.1:11434",
        ),
    }
    results: dict[str, dict[str, Any]] = {}
    for role, (binding, model, host) in roles.items():
        if not model:
            continue
        digest = None
        if str(binding or "").lower() == "ollama":
            try:
                # A local Ollama server is another loopback-only dependency.
                # Keep a configured proxy available for remote model hosts,
                # but never send 127.0.0.1/localhost through it.
                async with httpx.AsyncClient(
                    timeout=5.0,
                    trust_env=not is_loopback_endpoint(str(host)),
                ) as client:
                    response = await client.get(f"{str(host).rstrip('/')}/api/tags")
                    response.raise_for_status()
                    digest = exact_ollama_model_digest(
                        response.json().get("models", []), str(model)
                    )
            except (httpx.HTTPError, AttributeError, ValueError):
                digest = None
        resolved = normalize_ollama_digest(digest)
        results[role] = {
            "display_name": str(model).split(":", 1)[0],
            "requested_ref": str(model),
            "resolved_digest": resolved,
            "revision": None,
            "resolver": str(binding or "unknown"),
            "resolved_at": datetime.now(UTC).isoformat(),
            "verified": resolved is not None,
        }
    return results


def model_digests(artifacts: dict[str, dict[str, Any]]) -> dict[str, str]:
    digests = {}
    for role, value in artifacts.items():
        if value.get("resolved_digest"):
            digests[role] = str(value["resolved_digest"])
        elif value.get("revision"):
            digests[role] = digest_json(
                {
                    "provider": value["resolver"],
                    "model": value["requested_ref"],
                    "revision": value["revision"],
                }
            )
        else:
            digests[role] = identity_digest(
                str(value.get("resolver")), str(value.get("requested_ref"))
            )
    return digests


async def extraction_model_identity(
    runtime: dict[str, str | None], artifacts: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Extraction uses the base LLM, which can differ from the query role."""
    if any(
        runtime.get(f"query_{name}") not in (None, runtime.get(name))
        for name in ("llm_binding", "llm_model", "llm_binding_host")
    ):
        artifacts = await ollama_model_artifacts(
            {
                k: v
                for k, v in runtime.items()
                if k.startswith("llm_") or k == "ollama_host"
            }
        )
    return {k: v for k, v in artifacts.get("llm", {}).items() if k != "resolved_at"}


def normalize_ollama_digest(value: str | None) -> str | None:
    """Normalize Ollama's bare `/api/tags` digest to a contract SHA-256 URI."""

    candidate = str(value or "").strip()
    if candidate.startswith("sha256:"):
        candidate = candidate.removeprefix("sha256:")
    if len(candidate) != 64 or any(
        character not in "0123456789abcdef" for character in candidate
    ):
        return None
    return f"sha256:{candidate}"


def exact_ollama_model_digest(rows: object, requested_ref: str) -> str | None:
    """Resolve only the exact requested tag; short-name matching is ambiguous."""

    if not isinstance(rows, list):
        return None
    for item in rows:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "")
        if name == requested_ref:
            return str(item.get("digest") or "") or None
    return None


def apply_model_environment(environment: dict[str, str], model: ModelConfig) -> None:
    values = {
        "LLM_BINDING": model.llm_binding,
        "LLM_MODEL": model.llm_model,
        "LLM_BINDING_HOST": model.llm_host,
        "QUERY_LLM_BINDING": model.query_llm_binding,
        "QUERY_LLM_MODEL": model.query_llm_model,
        "QUERY_LLM_BINDING_HOST": model.query_llm_host,
        "EMBEDDING_BINDING": model.embedding_binding,
        "EMBEDDING_MODEL": model.embedding_model,
        "EMBEDDING_BINDING_HOST": model.embedding_host,
    }
    environment.update({key: value for key, value in values.items() if value is not None})


def apply_generation_environment(
    environment: dict[str, str], config: LightRAGAdapterConfig
) -> None:
    generation = config.generation
    binding = config.model.query_llm_binding or config.model.llm_binding or environment.get(
        "QUERY_LLM_BINDING"
    ) or environment.get("LLM_BINDING")
    if str(binding or "").lower() != "ollama":
        return
    if generation.temperature is not None:
        environment["QUERY_OLLAMA_LLM_TEMPERATURE"] = str(generation.temperature)
    if generation.seed is not None:
        environment["QUERY_OLLAMA_LLM_SEED"] = str(generation.seed)


def generation_payload(
    config: LightRAGAdapterConfig, requested: dict[str, Any]
) -> dict[str, Any]:
    allowed = {"user_prompt", "response_type", "temperature", "seed"}
    unknown = sorted(set(requested).difference(allowed))
    if unknown:
        raise ValueError(f"unsupported LightRAG generation options: {unknown}")
    payload: dict[str, Any] = {}
    for key in ("user_prompt", "response_type"):
        value = requested.get(key, getattr(config.generation, key))
        if value is not None:
            payload[key] = value
    for key in ("temperature", "seed"):
        value = requested.get(key)
        configured = getattr(config.generation, key)
        if value is not None and value != configured:
            raise ValueError(
                f"{key} must be fixed during prepare; request-level override is not supported"
            )
    return payload


def directory_digest(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.exists():
        return "sha256:" + digest.hexdigest()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def code_identity() -> dict[str, dict[str, str | None]]:
    return {
        "adapter": installed_identity("rag-eval-adapter-lightrag"),
        "lightrag": installed_identity("lightrag-hku"),
    }


def normalize_service_url(value: str) -> str:
    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("direct LightRAG service URL must be absolute HTTP(S)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("direct LightRAG service URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("direct LightRAG service URL must not contain query or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("direct LightRAG service URL has an invalid port") from exc
    if parsed.path not in {"", "/"}:
        raise ValueError("direct LightRAG service URL must not contain a path")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))


def identity_digest(binding: str, model: str) -> str:
    return (
        "identity-sha256:" + hashlib.sha256(f"{binding}\0{model}".encode()).hexdigest()
    )


def package_source_digest(package: str, *, prompts_only: bool = False) -> str:
    """Also pin editable builds, whose distribution metadata lacks a commit."""
    spec = importlib.util.find_spec(package)
    if spec is None or spec.origin is None:
        raise RuntimeError(f"cannot inspect installed package {package}")
    root = Path(spec.origin).parent
    files = sorted(
        path
        for path in root.rglob("*.py")
        if not prompts_only or "prompt" in path.name.lower()
    )
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def package_prompt_digest(package: str) -> str:
    return package_source_digest(package, prompts_only=True)


def safe_source_name(index: int, document_id: str, suffix: str = ".txt") -> str:
    normalized_extension = suffix
    # A content source uses a plain-text staged filename.  For source-only
    # inputs retain only a conservative, basename-derived suffix so LightRAG
    # can select its native parser (for example ``.docx``).
    if suffix.startswith("."):
        normalized_extension = suffix.lower()
        if not normalized_extension[1:].isalnum() or len(normalized_extension) > 16:
            normalized_extension = ".bin"
    else:
        normalized_extension = ".txt"
    source_hash = hashlib.sha256(document_id.encode()).hexdigest()[:12]
    return f"source-{index:05d}-{source_hash}{normalized_extension}"


def bool_env(value: bool) -> str:
    return "1" if value else "0"


def reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def system_version() -> str:
    return installed_version("lightrag-hku") or "unknown"


def create_worker_definition() -> WorkerDefinition:
    mode = os.environ.get("RAG_EVAL_CONNECTION_MODE", "managed_worker")
    if mode not in {"managed_worker", "direct_service"}:
        raise ValueError("unsupported Worker connection mode")
    service_url = None
    if mode == "direct_service":
        service_url = normalize_service_url(os.environ.get("RAG_EVAL_SERVICE_URL", ""))
    return WorkerDefinition(
        adapter=LightRAGAdapter(connection_mode=mode, service_url=service_url),
        identity=WorkerIdentityV2(
            adapter_id="lightrag",
            adapter_version=ADAPTER_VERSION,
            system_id="lightrag",
            system_version=DIRECT_SERVICE_VERSION if mode == "direct_service" else system_version(),
        ),
    )
