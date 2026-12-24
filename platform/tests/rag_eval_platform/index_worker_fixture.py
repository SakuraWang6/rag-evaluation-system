"""Isolated test Worker with a nondeterministic graph and a query audit trail."""

import sys
from pathlib import Path
from uuid import uuid4

from rag_eval.adapters.fake import FakeAdapter, create_worker_definition
from rag_eval.contracts.native import IngestionReceiptV2, PreparedSystemV2
from rag_eval.worker.app import WorkerDefinition
from rag_eval.worker.index_snapshots import snapshot_details, verify_staged_index


class NondeterministicGraph(FakeAdapter):
    async def prepare(self, original_docx, resolved_config):
        self.work = Path(resolved_config.work_dir)
        graph = self.work / "storage" / "graph.bin"
        if resolved_config.index_snapshot.preparation_mode == "fresh_build":
            graph.parent.mkdir(parents=True)
            graph.write_bytes(uuid4().bytes)
            (self.work / "built").touch()
            (graph.parent / "llm_response_cache.json").write_text("private")
        else:
            verify_staged_index(resolved_config)
            assert not (graph.parent / "llm_response_cache.json").exists()
        prepared = await super().prepare(original_docx, resolved_config)
        details = snapshot_details(
            resolved_config,
            original_docx,
            identity=create_worker_definition().identity,
            build_inputs={"parser": "docx1", "extractor": "fixture-1"},
        )
        receipt = IngestionReceiptV2.build(
            document_id=original_docx.document_id,
            source_sha256=original_docx.source_sha256,
            ingested_documents=int(details["ingestion_performed"]),
            index_fingerprint=graph.read_bytes().hex(),
            index_artifact_digest=details["index_artifact_digest"],
            details=details,
        )
        self._prepared = PreparedSystemV2.build(
            source_identity=prepared.source_identity,
            runtime_profile=prepared.runtime_profile,
            observation_profile=prepared.observation_profile,
            effective_config=prepared.effective_config | resolved_config.adapter_config,
            ingestion_receipt=receipt,
        )
        return self._prepared

    async def query(self, prepared_system, request):
        with (self.work / "queries").open("a") as log:
            log.write(request.case_id + "\n")
        return await super().query(prepared_system, request)


def worker() -> WorkerDefinition:
    assert "rag_eval.runs.index_snapshots" not in sys.modules
    assert "rag_eval.evaluation.unified.scorer" not in sys.modules
    return WorkerDefinition(
        NondeterministicGraph(), create_worker_definition().identity
    )
