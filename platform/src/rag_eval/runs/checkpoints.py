"""Round-local recovery for registered prepared indexes in the controlled store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from rag_eval.artifact_contract import canonical_artifact_bytes
from rag_eval.contracts.benchmark import BenchmarkCaseV2
from rag_eval.contracts.native import PreparedSystemV2
from rag_eval.runs.models import RunArtifactCaseV2, case_artifact_path
from rag_eval.runs.plans import digest_json
from rag_eval.storage.atomic import atomic_write_bytes


class RoundCheckpoints:
    """Only the executor reads these files. Workers receive no saved answers."""

    def __init__(
        self,
        root: Path,
        *,
        plan_digest: str,
        prepared: PreparedSystemV2,
        effective_config: dict[str, object],
        repetition: int,
        seed: int,
    ) -> None:
        self.root = root
        self.repetition = repetition
        self.seed = seed
        receipt = prepared.ingestion_receipt
        self.binding = digest_json(
            {
                "plan": plan_digest,
                "runtime": prepared.runtime_profile.model_dump(mode="json"),
                "observation": prepared.observation_profile.model_dump(mode="json"),
                "effective": effective_config,
                "round": repetition,
                "seed": seed,
                "receipt": receipt.details.get(
                    "source_receipt_digest", receipt.receipt_digest
                ),
                "index": receipt.index_artifact_digest,
            }
        )

    def start(self, benchmark: BenchmarkCaseV2) -> RunArtifactCaseV2 | None:
        path = self.root / case_artifact_path(benchmark.case_id, self.repetition)
        intent = path.with_suffix(".binding")
        if intent.exists():
            if not path.is_file() or intent.read_text() == "pending":
                raise ValueError("query outcome unknown, refusing automatic reissue")
            payload = path.read_bytes()
            if intent.read_text() != self._digest(payload):
                raise ValueError(
                    "checkpoint digest differs from the prepared round or case"
                )
            case = RunArtifactCaseV2.model_validate_json(payload)
            if (
                case.benchmark_case != benchmark
                or case.repetition != self.repetition
                or case.seed != self.seed
            ):
                raise ValueError("checkpoint belongs to another case or round")
            return case
        if path.exists():
            raise ValueError("missing checkpoint binding")
        intent.parent.mkdir(parents=True, exist_ok=True)
        with intent.open("x") as stream:
            stream.write("pending")
            stream.flush()
            os.fsync(stream.fileno())
        return None

    def _digest(self, payload: bytes) -> str:
        return hashlib.sha256(self.binding.encode() + payload).hexdigest()

    def finish(self, case: RunArtifactCaseV2) -> None:
        path = self.root / case_artifact_path(case.case_id, self.repetition)
        payload = canonical_artifact_bytes(case)
        atomic_write_bytes(path, payload)
        atomic_write_bytes(path.with_suffix(".binding"), self._digest(payload).encode())
