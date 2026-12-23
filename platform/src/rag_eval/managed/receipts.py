"""Private write-before-ACK receipts. No question or answer crosses into Java."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from rag_eval.artifact_contract import canonical_artifact_bytes
from rag_eval.contracts.native import PreparedSystemV2
from rag_eval.managed.admission import Attempt
from rag_eval.runs.history import RunArtifactHistory
from rag_eval.runs.models import RunArtifactCaseV2
from rag_eval.runs.plans import digest_json
from rag_eval.runs.records import RunRecordV2, artifact_plan_binding_errors
from rag_eval.storage.atomic import atomic_write_bytes


def runtime_digest(prepared: PreparedSystemV2, effective: dict[str, object]) -> str:
    receipt = prepared.ingestion_receipt
    return digest_json(
        {
            "runtime": prepared.runtime_profile.model_dump(mode="json"),
            "observation": prepared.observation_profile.model_dump(mode="json"),
            "source": prepared.source_identity.model_dump(mode="json"),
            "effective": effective,
            "index_fingerprint": receipt.index_fingerprint,
            "index_artifact_digest": receipt.index_artifact_digest,
            # A mount has a new receipt but must prove the same original build.
            "receipt_digest": receipt.details.get(
                "source_receipt_digest", receipt.receipt_digest
            ),
        }
    )


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    attempt_id: UUID
    binding_digest: str
    case: RunArtifactCaseV2


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result: Result
    tag: str


class ReceiptStore:
    def __init__(self, home: Path, run_id: str, secret: str) -> None:
        self.home = home
        self.run_id = run_id
        self.directory = home / "managed" / run_id / "receipts"
        # Until ACK, the database cannot attest to the stored bytes itself.
        self._key = hmac.digest(secret.encode(), b"managed-receipt/v1", "sha256")

    def _tag(self, result: Result) -> str:
        return hmac.digest(self._key, canonical_artifact_bytes(result), "sha256").hex()

    def path(self, attempt: Attempt) -> Path:
        return self.directory / f"{attempt.attempt_id}.json"

    def save(self, attempt: Attempt, case: RunArtifactCaseV2) -> None:
        result = Result(
            run_id=self.run_id,
            attempt_id=attempt.attempt_id,
            binding_digest=attempt.binding_digest,
            case=case,
        )
        target = self.path(attempt)
        if target.exists() or target.is_symlink():
            raise FileExistsError("attempt already has a receipt")
        receipt = Receipt(result=result, tag=self._tag(result))
        atomic_write_bytes(target, canonical_artifact_bytes(receipt))

    def inspect(self, attempt: Attempt) -> dict[str, str]:
        """Attest an unacknowledged file without recording or accepting a decision."""
        if attempt.status != "UNKNOWN":
            raise ValueError("review requires an unknown attempt")
        try:
            _, proof = self._read(attempt)
        except FileNotFoundError:
            return {"state": "MISSING"}
        except (OSError, ValueError):
            return {"state": "INVALID"}
        return {"state": "VERIFIED", "evidence_digest": proof["receipt_digest"]}

    def load(self, attempt: Attempt) -> tuple[RunArtifactCaseV2, dict[str, str]]:
        case, proof = self._read(attempt)
        if (
            attempt.status == "UNKNOWN"
            and attempt.evidence_digest != proof["receipt_digest"]
        ):
            raise ValueError("unconfirmed checkpoint receipt")
        return case, proof

    def _read(self, attempt: Attempt) -> tuple[RunArtifactCaseV2, dict[str, str]]:
        path = self.path(attempt)
        if path.is_symlink():
            raise ValueError("unsafe receipt")
        raw = path.read_bytes()
        receipt = Receipt.model_validate_json(raw)
        result = receipt.result
        case = result.case
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        ref = path.relative_to(self.home).as_posix()
        if (
            raw != canonical_artifact_bytes(receipt)
            or not hmac.compare_digest(self._tag(result), receipt.tag)
            or result.run_id != self.run_id
            or result.binding_digest != attempt.binding_digest
            or result.attempt_id != attempt.attempt_id
            or case.case_id != attempt.case_id
            or case.seed != attempt.seed
            or case.repetition != attempt.repetition
            or (
                attempt.status == "VERIFIED"
                and (attempt.receipt_digest != digest or attempt.receipt_ref != ref)
            )
        ):
            raise ValueError("invalid checkpoint receipt")
        return case, {"receipt_ref": ref, "receipt_digest": digest}


def publication(history: RunArtifactHistory, record: RunRecordV2) -> dict[str, object]:
    """Project only unambiguous metrics read from a verified Artifact 2.0."""
    reader = history.artifact_reader(record.run_id)
    manifest = reader.manifest()
    if (
        not reader.verify().valid
        or manifest.artifact_digest != record.artifact_digest
        or manifest.started_at != record.started_at
        or manifest.completed_at != record.completed_at
        or artifact_plan_binding_errors(reader, history.plan(record.run_id))
    ):
        raise ValueError("invalid publication")
    return {
        "record_ref": f"runs/{record.run_id}/run-record.json",
        "record_state": record.state.value,
        "artifact_ref": f"runs/{record.run_id}/{record.artifact_path}",
        "artifact_digest": record.artifact_digest,
        "metrics": [
            {
                "metric_id": metric.metric_id,
                "descriptor_digest": metric.descriptor_digests[0],
                "status": metric.status.value,
                "value": metric.value,
                "observed_count": metric.observed_case_count,
                "total_count": metric.case_count,
            }
            for metric in reader.summary().metrics
            if len(metric.descriptor_digests) == 1
        ],
    }
