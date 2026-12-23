"""Run-scoped, graph-free Hybrid RAG worker for Direct Wire 2.0."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from rag_eval.adapters.generation import GenerationOptions, generate_answer
from rag_eval.adapters.installed import installed_version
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
    AdapterRunResultV2,
    ObservationProfileIdentity,
    RuntimeProfileIdentity,
)
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.managed.model_routes import GatewayRoutes
from rag_eval.worker.app import WorkerDefinition

from .config import HybridConfig
from .models import HASH_DIMENSION, embed, rerank
from .native import Corpus, ingest
from .observation import build_trace, capabilities
from .retrieval import (
    BM25,
    K1,
    TOKENIZER,
    B,
    Vector,
    cosine,
    fuse,
    select_context,
    token_count,
)

ADAPTER_ID = "hybrid-rag"
ADAPTER_VERSION = installed_version("rag-eval-adapter-hybrid-rag") or "0.1.0"


def _implementation_version() -> str:
    """Distinguish editable builds even when their wheel versions are equal."""
    digest = hashlib.sha256()
    root = Path(__file__).parent
    for source in sorted(root.rglob("*.py")):
        digest.update(source.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(source.read_bytes()).digest())
    return f"{ADAPTER_VERSION}+src.{digest.hexdigest()}"


SYSTEM_VERSION = _implementation_version()
INSTRUCTIONS = (
    "Answer the question concisely using only the context. "
    "If the evidence is insufficient, say so. Preserve units."
)


@dataclass(frozen=True, slots=True)
class _Session:
    config: HybridConfig
    prepared: PreparedSystemV2
    corpus: Corpus
    lexical: BM25
    vectors: tuple[Vector, ...]


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _receipt(
    config: HybridConfig, corpus: Corpus, lexical: BM25, vectors: tuple[Vector, ...]
) -> IngestionReceiptV2:
    # Bind the actual in-memory index, including the returned model vectors.
    # Hash one row at a time to avoid retaining a second copy of the index.
    rows = hashlib.sha256()
    for chunk, counts, vector in zip(
        corpus.chunks, lexical.counts, vectors, strict=True
    ):
        rows.update(canonical_json([chunk.chunk_id, counts, vector]).encode() + b"\n")
    artifact = rows.hexdigest()
    source = corpus.source_identity
    fingerprint = _digest(
        {
            "version": SYSTEM_VERSION,
            "source": source.source_sha256,
            "chunk_size": config.chunk_size,
            "chunk_overlap": config.chunk_overlap,
            "tokenizer": TOKENIZER,
            "embedding_binding": config.model.embedding_binding,
            "embedding_model": config.model.embedding_model,
            "index": artifact,
        }
    )
    return IngestionReceiptV2.build(
        document_id=source.document_id,
        source_sha256=source.source_sha256,
        index_fingerprint=fingerprint,
        index_artifact_digest=f"sha256:{artifact}",
        details={
            "ingestion_performed": True,
            "runtime_chunk_count": len(corpus.chunks),
            "embedding_dimension": len(vectors[0]),
            "index_storage": "in_memory",
        },
    )


class HybridRAGAdapter:
    def __init__(self) -> None:
        self._session: _Session | None = None
        self._closed = False
        self._routes = (
            GatewayRoutes.load(retrieval=True)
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
        config = HybridConfig.model_validate(resolved_config.adapter_config)
        if not self._routes and config.embedding_dimension is not None:
            raise ValueError("embedding_dimension requires a managed route")
        observed = self._routes.observe(config) if self._routes else {}
        corpus = ingest(
            original_docx,
            resolved_config.source_dir,
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
        )
        if not corpus.chunks:
            raise ValueError("DOCX contains no indexable paragraphs or table cells")
        lexical = BM25(corpus.chunks)
        vectors = await embed(config.model, [chunk.text for chunk in corpus.chunks])
        effective = config.model_dump(mode="json", exclude_none=True) | observed
        effective["generation"]["user_prompt"] = (
            config.generation.user_prompt or INSTRUCTIONS
        )
        effective["tokenizer"] = TOKENIZER
        effective["bm25"] = {"k1": K1, "b": B}
        effective["cache_policy"] = {"answer": False, "query": False, "llm": False}
        if config.model.embedding_binding == "deterministic_hash":
            effective["hash_dimension"] = HASH_DIMENSION
        prepared = PreparedSystemV2.build(
            effective_config=effective,
            source_identity=corpus.source_identity,
            runtime_profile=RuntimeProfileIdentity(
                profile_id="hybrid-rag/1.0.0",
                system_id=ADAPTER_ID,
                system_version=SYSTEM_VERSION,
                configuration_digest=_digest(effective),
            ),
            observation_profile=ObservationProfileIdentity.build(
                profile_id="hybrid-rag-observation/2.0",
                adapter_id=ADAPTER_ID,
                adapter_version=ADAPTER_VERSION,
                capabilities=capabilities(),
            ),
            ingestion_receipt=_receipt(config, corpus, lexical, vectors),
        )
        self._session = _Session(config, prepared, corpus, lexical, vectors)
        return prepared

    async def query(
        self,
        prepared_system: PreparedSystemV2,
        request: NativeQueryV2,
    ) -> AdapterRunResultV2:
        session = self._session
        if session is None or session.prepared != prepared_system:
            raise ValueError("query requires this worker's prepared system")
        started = monotonic()
        config = session.config
        options = GenerationOptions.model_validate(
            {**config.generation.model_dump(), **request.generation_options}
        )
        question = request.question
        (query_vector,) = await embed(config.model, [question])
        candidates = fuse(
            session.corpus.chunks,
            session.lexical.scores(question),
            [cosine(query_vector, vector) for vector in session.vectors],
            rrf_k=config.rrf_k,
            limit=request.retrieval_candidate_k,
        )
        ranked = await rerank(config, question, candidates)
        context = select_context(
            ranked, limit=request.final_context_k, budget=request.max_context_tokens
        )
        rendered = "\n\n".join(hit.chunk.text for hit in context)
        prompt = answer = None
        if request.generate_answer:
            prompt = (
                f"{options.user_prompt or INSTRUCTIONS}\n\nContext:\n{rendered}"
                f"\n\nQuestion: {question}"
            )
            answer = await generate_answer(
                config.model,
                prompt,
                options,
                offline_answer=context[0].chunk.text
                if context
                else "Insufficient evidence.",
            )
        elapsed = monotonic() - started
        trace = build_trace(
            prepared_system,
            request,
            session.corpus,
            candidates=candidates,
            ranked=ranked,
            context=context,
            prompt=prompt,
            answer=answer,
        )
        return AdapterRunResultV2(
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            system_id=ADAPTER_ID,
            system_version=SYSTEM_VERSION,
            trace=trace,
            telemetry={
                "native_query_executions": 1,
                "latency": {"native_query_latency": elapsed},
                "context_tokens": token_count(rendered),
            },
        )

    async def close(self) -> None:
        self._session = None
        self._closed = True


def create_worker_definition() -> WorkerDefinition:
    if os.getenv("RAG_EVAL_CONNECTION_MODE", "managed_worker") != "managed_worker":
        raise ValueError("hybrid-rag requires a managed Worker")
    return WorkerDefinition(
        adapter=HybridRAGAdapter(),
        identity=WorkerIdentityV2(
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            system_id=ADAPTER_ID,
            system_version=SYSTEM_VERSION,
        ),
    )
