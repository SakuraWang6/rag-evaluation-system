"""Per-query execution evidence, independent of retrieval observability."""

from __future__ import annotations

from enum import StrEnum

from rag_eval.contracts.observation import AdapterRunResultV2


class QueryExecution(StrEnum):
    VERIFIED = "verified"
    CONFLICT = "conflict"
    UNVERIFIED = "unverified"


def execution_issue(result: AdapterRunResultV2 | None) -> QueryExecution | None:
    """Read the check committed with the answer, never infer it from a stage.

    A missing LightRAG check cannot prove that a historical answer came from
    the requested treatment. Other adapters do not dispatch a second native
    query behind the Worker and need no such attestation.
    """
    if result is None:
        return None
    check = result.telemetry.get("query_execution")
    if check == QueryExecution.VERIFIED or (
        check is None and result.adapter_id != "lightrag"
    ):
        return None
    if check == QueryExecution.CONFLICT:
        return QueryExecution.CONFLICT
    return QueryExecution.UNVERIFIED
