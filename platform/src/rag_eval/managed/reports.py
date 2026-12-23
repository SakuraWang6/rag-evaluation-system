"""Versioned, restricted study reports. No live review lookup on disclosure."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.artifact_contract import artifact_digest, canonical_artifact_bytes
from rag_eval.contracts.benchmark import BenchmarkAnswerKindV2
from rag_eval.contracts.observation import ObservationStatus
from rag_eval.managed.admission import Dispatch
from rag_eval.managed.qualification import strict_pair, strict_reference
from rag_eval.managed.receipts import publication
from rag_eval.runs.models import RunArtifactCaseV2
from rag_eval.runs.plans import digest_json
from rag_eval.runs.records import RunRecordStateV2

if TYPE_CHECKING:
    from rag_eval.service import PlatformService

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
RunId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
Classification = Literal["EXPLORATORY", "CONFIRMATORY"]


class _Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False
    )


class RunPin(_Model):
    run_id: RunId
    experiment_id: Identifier
    plan_digest: Digest
    artifact_digest: Digest
    member_id: UUID
    domain: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    arm_code: Literal["A", "B", "C", "D"]


class FreezeRequest(_Model):
    study_id: UUID
    registration_id: UUID
    registration_digest: Digest
    classification: Classification
    analysis: dict[str, object]
    runs: tuple[RunPin, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def check_batch(self):
        if (
            not self.analysis
            or len({run.run_id for run in self.runs}) != len(self.runs)
            or len({run.experiment_id for run in self.runs}) != len(self.runs)
        ):
            raise ValueError("incomplete or duplicate batch")
        arms = {run.arm_code for run in self.runs}
        members = {run.member_id for run in self.runs}
        if (
            not {"A", "B"} <= arms
            or len({(run.member_id, run.arm_code) for run in self.runs})
            != len(self.runs)
            or len(members) * len(arms) != len(self.runs)
        ):
            raise ValueError("incomplete arm matrix")
        return self


class ReadRequest(_Model):
    study_id: UUID
    registration_id: UUID
    report_digest: Digest
    subject_id: str = Field(min_length=1, max_length=256)
    disclosure_id: UUID
    request_id: UUID
    run_id: RunId | None = None
    case_id: Identifier | None = None
    repetition: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_target(self):
        targets = {"run_id", "case_id", "repetition"} & self.model_fields_set
        if targets and (
            len(targets) != 3 or not all((self.run_id, self.case_id, self.repetition))
        ):
            raise ValueError("case coordinates must be complete")
        return self


class Decision(_Model):
    run_id: RunId
    case_id: Identifier
    repetition: int
    case_digest: Digest
    view_digest: Digest
    authorization_digest: Digest
    answerable: bool
    evidence_observed: bool
    verdict: Literal["correct", "incorrect", "needs_review", "unavailable"]
    correctness_revision: int = 0
    support_revision: int = 0
    support_verdict: Literal["supported", "unsupported", "needs_review"] | None = None
    correctness_digest: Digest
    support_digest: Digest


class Snapshot(_Model):
    version: Literal["managed-report/1"] = "managed-report/1"
    batch: FreezeRequest
    classification: Classification
    decisions: tuple[Decision, ...]
    domains_digest: Digest


def _verified_cases(service: PlatformService, batch: FreezeRequest):
    """Java checks the registration matrix. Independently check all execution pins."""
    members = {}
    analysis_digest = digest_json(batch.analysis)
    paired_contexts = {"A": "native", "B": "protected_text_kg"}
    for run in batch.runs:
        record = service.run_records.get(run.run_id)
        binding = service.paths.home / "managed" / run.run_id / "dispatch.json"
        if binding.is_symlink() or binding.parent.is_symlink():
            raise ValueError("unexpected execution binding")
        dispatch = Dispatch.model_validate_json(binding.read_bytes())
        policy = dispatch.execution_policy.model_extra or {}
        if (
            dispatch.registration_id != batch.registration_id
            or dispatch.grant_id is None
            or dispatch.expected.get("split") != "sealed_test"
            or digest_json(policy.get("analysis")) != analysis_digest
            or record.state != RunRecordStateV2.COMPLETED
            or record.run_id != run.run_id
            or not (dispatch.experiment_id == record.experiment_id == run.experiment_id)
            or not (
                dispatch.plan_digest == record.resolved_plan_digest == run.plan_digest
            )
            or record.artifact_digest != run.artifact_digest
        ):
            raise ValueError("unverified study run")
        if run.arm_code in paired_contexts and (
            dispatch.expected.get("query_mode") != "mix"
            or dispatch.expected.get("context_policy") != paired_contexts[run.arm_code]
        ):
            raise ValueError("unverified treatment")
        publication(service.run_history, record)
        plan = service.run_history.plan(run.run_id)
        pair = (
            run.domain,
            dispatch.grant_id,
            plan.benchmark_release,
            plan.case_ids,
            plan.seed,
            plan.repetitions,
        )
        if members.setdefault(run.member_id, pair) != pair:
            raise ValueError("unpaired study arms")
        authorization_digest = dispatch.authorization
        reader = service.run_history.artifact_reader(run.run_id)
        for case in reader.cases():
            yield run, case, authorization_digest


def _decision(
    service: PlatformService, run: RunPin, case: RunArtifactCaseV2, authorization: str
) -> Decision:
    # Freeze the effective verdict and the digest of each complete ledger. A
    # revision that only changes the review note still creates a new version.
    run_id = run.run_id

    def ledger(store):
        if store is None:
            raise ValueError("missing review service")
        record = store.get(
            run_id, case.case_id, case.repetition, artifact_case_digest=case.case_digest
        )
        if (record.run_id, record.case_id, record.repetition) != (
            run_id,
            case.case_id,
            case.repetition,
        ) or any(
            item.revision != index for index, item in enumerate(record.decisions, 1)
        ):
            raise ValueError("invalid review history")
        return record

    correctness = ledger(service.case_reviews)
    support = ledger(service.answer_support_reviews)
    support_review = support.latest_human or support.latest
    decision = correctness.latest_human or correctness.latest
    verdict = case.answer_judgment.value or case.answer_judgment.status.value
    if (
        not case.adapter_result
        or case.adapter_result.trace.answer.observation_status
        != ObservationStatus.OBSERVED
    ):
        verdict = "unavailable"
    elif decision:
        verdict = decision.verdict.value
    return Decision(
        run_id=run_id,
        case_id=case.case_id,
        repetition=case.repetition,
        case_digest=case.case_digest,
        view_digest=digest_json(_case_view(run, case, verdict)),
        authorization_digest=authorization,
        answerable=case.gold_answer.kind != BenchmarkAnswerKindV2.ABSTAIN,
        evidence_observed=case.evidence_judgment.status.value == "observed",
        verdict=verdict,
        correctness_revision=decision.revision if decision else 0,
        support_revision=support_review.revision if support_review else 0,
        support_verdict=support_review.verdict.value if support_review else None,
        correctness_digest=artifact_digest(correctness),
        support_digest=artifact_digest(support),
    )


def _arm_stats(code: str, rows: dict) -> dict:
    observed = {"correct", "incorrect"}
    answerable = {key: item for key, item in rows.items() if item.answerable}
    judged = sum(row.verdict in observed for row in answerable.values())
    rate = None
    if answerable and judged == len(answerable):
        # Weight repetitions within a question, questions within a document,
        # then give every document with answerable questions the same weight.
        documents = defaultdict(lambda: defaultdict(list))
        for (member, question, _), row in answerable.items():
            documents[member][question].append(row.verdict == "correct")
        rate = fmean(
            fmean(fmean(scores) for scores in doc.values())
            for doc in documents.values()
        )
    return {
        "arm_code": code,
        "answerable": len(answerable),
        "judged": judged,
        "correct": sum(row.verdict == "correct" for row in answerable.values()),
        "pass_rate": rate,
        "unanswerable": len(rows) - len(answerable),
        "correct_refusals": sum(
            not row.answerable and row.verdict == "correct" for row in rows.values()
        ),
    }


def _domains(batch: FreezeRequest, decisions: tuple[Decision, ...]) -> list[dict]:
    runs = {run.run_id: run for run in batch.runs}
    groups = defaultdict(lambda: defaultdict(dict))
    for row in decisions:
        run = runs[row.run_id]
        key = run.member_id, row.case_id, row.repetition
        groups[run.domain][run.arm_code][key] = row
    domains = []
    for domain, arms in sorted(groups.items()):
        stats = [_arm_stats(code, arms[code]) for code in sorted(arms)]
        a, b = stats[0]["pass_rate"], stats[1]["pass_rate"]
        wins = losses = ties = missing = 0
        for key, left in arms["A"].items():
            right = arms["B"][key]
            if left.answerable != right.answerable:
                raise ValueError("inconsistent case eligibility")
            if not left.answerable:
                continue
            if {left.verdict, right.verdict} - {"correct", "incorrect"}:
                missing += 1
            elif left.verdict == right.verdict:
                ties += 1
            elif right.verdict == "correct":
                wins += 1
            else:
                losses += 1
        domains.append(
            {
                "domain": domain,
                "documents": len({key[0] for key in arms["A"]}),
                "arms": stats,
                "wins": wins,
                "losses": losses,
                "ties": ties,
                "paired": wins + losses + ties,
                "missing": missing,
                "delta": None if a is None or b is None else b - a,
            }
        )
    return domains


def _classification(service, batch, decisions, domains) -> Classification:
    if (
        batch.classification != "CONFIRMATORY"
        or batch.analysis.get("paired_comparison") != "A:B"
        or batch.analysis.get("primary_metric") != "answer_pass_rate"
        or not domains
        or {row.run_id for row in decisions} != {pin.run_id for pin in batch.runs}
        or any(item.verdict not in {"correct", "incorrect"} for item in decisions)
        or any(domain["delta"] is None for domain in domains)
    ):
        return "EXPLORATORY"
    # Only the paired A/B arms participate in the evidence coverage gate.
    # A minimum effect is a hypothesis, never an eligibility requirement.
    thresholds = batch.analysis.get("thresholds")
    floor = (
        thresholds.get("evidence_coverage") if isinstance(thresholds, dict) else None
    )
    if type(floor) not in (int, float) or not 0 <= floor <= 1:
        return "EXPLORATORY"
    pins = {pin.run_id: pin for pin in batch.runs}
    coverage = defaultdict(list)
    for decision in decisions:
        pin = pins[decision.run_id]
        if pin.arm_code in {"A", "B"} and decision.answerable:
            coverage[pin.domain, pin.arm_code].append(decision.evidence_observed)
    if any(fmean(scores) < floor for scores in coverage.values()):
        return "EXPLORATORY"
    pairs = {(pin.member_id, pin.arm_code): pin.run_id for pin in batch.runs}
    for pin in batch.runs:
        if pin.arm_code == "A" and not strict_pair(
            service, pin.run_id, pairs[pin.member_id, "B"], analysis=batch.analysis
        ):
            return "EXPLORATORY"
        if pin.arm_code in {"C", "D"} and not strict_reference(
            service, pin.run_id, analysis=batch.analysis, arm_code=pin.arm_code
        ):
            return "EXPLORATORY"
    return "CONFIRMATORY"


def _path(service: PlatformService, study: UUID, digest: str) -> Path:
    service.home_access.require_managed()
    root = service.paths.home / "managed" / "reports" / str(study)
    path = root / (digest.removeprefix("sha256:") + ".json")
    if any(item.is_symlink() for item in (path, root, root.parent, root.parent.parent)):
        raise ValueError("invalid report storage")
    return path


def freeze_report(service: PlatformService, request: FreezeRequest) -> dict:
    service.home_access.require_managed()
    batch = request.model_copy(
        update={"runs": tuple(sorted(request.runs, key=lambda run: run.run_id))}
    )
    decisions = tuple(
        _decision(service, run, case, authorization)
        for run, case, authorization in _verified_cases(service, batch)
    )
    domains = _domains(batch, decisions)
    snapshot = Snapshot(
        batch=batch,
        classification=_classification(service, batch, decisions, domains),
        decisions=decisions,
        domains_digest=digest_json(domains),
    )
    raw = canonical_artifact_bytes(snapshot)
    digest = artifact_digest(snapshot)
    destination = _path(service, batch.study_id, digest)
    destination.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    # Concurrent freezes can converge on an existing version, never replace it.
    with NamedTemporaryFile(dir=destination.parent) as staging:
        staging.write(raw)
        staging.flush()
        os.fsync(staging.fileno())
        try:
            os.link(staging.name, destination)
        except FileExistsError:
            if destination.is_symlink() or not hmac.compare_digest(
                destination.read_bytes(), raw
            ):
                raise ValueError("report version conflict") from None
    return {
        "study_id": str(batch.study_id),
        "registration_id": str(batch.registration_id),
        "report_digest": digest,
        "classification": snapshot.classification,
    }


_PRIVATE = re.compile(
    r"(?i)\b(?:bearer\s+|sk-[a-z0-9_-]{8,}|traceback \(most recent call|"
    r"eyJ[a-z0-9_-]{10,}\.[a-z0-9_-]+\.)|"
    r"(?:api[-_ ]?key|password|secret|authorization|token|prompt|gold|rubric|"
    r"参考答案|评分规则|系统提示|提示词|密钥)[\"']?\s*[:=：]|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def _text(value: str, limit: int, prompt: str | None) -> str:
    if _PRIVATE.search(value) or (prompt and prompt in value):
        return "[redacted]"
    return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"


def _locations(trace, item) -> list[dict]:
    locations = []
    aliases = {
        "row": "row_index",
        "column": "column_index",
        "table": "table_index",
        "paragraph": "paragraph_index",
        "logical_row_start": "row_index",
        "logical_column_start": "column_index",
    }
    fields = {
        "body_ordinal",
        "paragraph_index",
        "table_index",
        "row_index",
        "column_index",
    }
    for edge in trace.provenance_edges:
        if (
            edge.edge_id not in item.provenance_edge_ids
            or edge.native_chunk_id != item.native_chunk_id
            or edge.native_content_sha256 != item.content_sha256
            or edge.source_sha256 != trace.source_identity.source_sha256
        ):
            continue
        span = edge.canonical_locator
        location = {
            aliases.get(key, key): value
            for key, value in span.coordinates.items()
            if aliases.get(key, key) in fields and type(value) is int and value >= 0
        }
        if span.text_start is not None:
            location.update(text_start=span.text_start, text_end=span.text_end)
        if location and location not in locations:
            locations.append(location)
        if len(locations) == 3:
            break
    return locations


def _case_view(run: RunPin, case: RunArtifactCaseV2, verdict: str) -> dict:
    trace = case.adapter_result.trace if case.adapter_result else None
    evidence = []
    answer = None
    prompt = trace.prompt_trace.content if trace else None
    if trace:
        # Avoid reproducing a whole short document in the answer or by
        # concatenating a small set of otherwise permissible snippets.
        contents = [
            item.content for item in trace.ingestion_catalog.items if item.content
        ]
        budget = min(480, sum(map(len, contents)) // 3) if contents else 480
        if trace.answer.observation_status == ObservationStatus.OBSERVED:
            value = trace.answer.content or ""
            if contents and all(content in value for content in contents):
                value = "[document withheld]"
            answer = _text(value, 512, prompt)
        for item in trace.final_context.items[:3]:
            if not item.content or not budget:
                continue
            snippet = _text(item.content, min(160, budget), prompt)
            budget = max(0, budget - len(snippet))
            evidence.append(
                {
                    "rank": item.native_rank,
                    "snippet": snippet,
                    "locations": _locations(trace, item),
                }
            )
    return {
        "run_id": run.run_id,
        "case_id": case.case_id,
        "repetition": case.repetition,
        "domain": run.domain,
        "arm_code": run.arm_code,
        "question": _text(case.question, 512, prompt),
        "answer": answer,
        "verdict": verdict,
        "evidence": evidence,
    }


def read_report(service: PlatformService, query: ReadRequest) -> dict:
    raw = _path(service, query.study_id, query.report_digest).read_bytes()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != query.report_digest:
        raise ValueError("report digest mismatch")
    snapshot = Snapshot.model_validate_json(raw)
    batch = snapshot.batch
    if (batch.study_id, batch.registration_id) != (
        query.study_id,
        query.registration_id,
    ):
        raise ValueError("report identity mismatch")
    requested = (query.run_id, query.case_id, query.repetition)
    selected = None
    # Recheck the entire batch even when only one case was requested.
    for (run, case, authorization), decision in zip(
        _verified_cases(service, batch), snapshot.decisions, strict=True
    ):
        identity = (run.run_id, case.case_id, case.repetition)
        if (
            identity != (decision.run_id, decision.case_id, decision.repetition)
            or case.case_digest != decision.case_digest
            or authorization != decision.authorization_digest
        ):
            raise ValueError("case identity mismatch")
        if identity == requested:
            # A new projection policy must never expand an older disclosure.
            selected = _case_view(run, case, decision.verdict)
            if digest_json(selected) != decision.view_digest:
                raise ValueError("case projection mismatch")
    header = {
        "study_id": str(batch.study_id),
        "registration_id": str(batch.registration_id),
        "report_digest": query.report_digest,
    }
    if query.run_id:
        if selected is None:
            raise ValueError("case outside the approved report")
        return header | selected
    domains = _domains(batch, snapshot.decisions)
    if digest_json(domains) != snapshot.domains_digest:
        raise ValueError("domain projection mismatch")
    return header | {"classification": snapshot.classification, "domains": domains}
