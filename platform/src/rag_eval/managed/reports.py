"""Versioned, restricted study reports. No live review lookup on disclosure."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import fmean
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.adapters.query_controls import execution_issue
from rag_eval.artifact_contract import artifact_digest, canonical_artifact_bytes
from rag_eval.contracts.benchmark import BenchmarkAnswerKindV2
from rag_eval.contracts.observation import ObservationStatus
from rag_eval.managed import attribution
from rag_eval.managed.admission import BatchChecks, Dispatch
from rag_eval.managed.inference import infer, plan_for
from rag_eval.managed.protocols import (
    ORIGINAL,
    StudyProtocol,
    protocol_by_version,
    protocol_for,
)
from rag_eval.managed.qualification import strict_pair, strict_reference
from rag_eval.managed.receipts import publication
from rag_eval.review_policy import (
    SupportUnavailable,
    can_review_answer,
    support_summary,
    support_unavailable_reason,
)
from rag_eval.runs.models import RunArtifactCaseV2
from rag_eval.runs.plans import PrimaryScope, digest_json
from rag_eval.runs.records import RunRecordStateV2

if TYPE_CHECKING:
    from rag_eval.service import PlatformService

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
RunId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
Classification = Literal["EXPLORATORY", "CONFIRMATORY"]

# Keep the new publication envelope in step with Java ReportCapacity. Archived
# disclosures still verify their own frozen matrix, without a new admission.
MAX_FREEZE_BYTES = 48 * 1024 * 1024
MAX_DOMAINS = 16
MAX_DOCUMENTS = 12_000
MAX_EXECUTIONS = 120_000
MAX_IDENTIFIER = 128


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
    arm_code: Identifier
    config_digest: Digest | None = None
    query_tokens: int | None = Field(default=None, ge=0)


class _Batch(_Model):
    study_id: UUID
    registration_id: UUID
    registration_digest: Digest
    classification: Classification
    analysis: dict[str, object]
    runs: tuple[RunPin, ...] = Field(min_length=2)
    metering_complete: bool = False

    @property
    def protocol(self) -> StudyProtocol:
        return protocol_for(self.analysis)

    @model_validator(mode="after")
    def check_batch(self):
        if (
            not self.analysis
            or len({run.run_id for run in self.runs}) != len(self.runs)
            or len({run.experiment_id for run in self.runs}) != len(self.runs)
        ):
            raise ValueError("incomplete or duplicate batch")
        members = {}
        configs = {}
        pairs = set()
        for run in self.runs:
            if (
                members.setdefault(run.member_id, run.domain) != run.domain
                or configs.setdefault(run.arm_code, run.config_digest)
                != run.config_digest
            ):
                raise ValueError("inconsistent domain or configuration")
            pairs.add((run.member_id, run.arm_code))
        self.protocol.validate_codes(set(configs))
        if len(pairs) != len(self.runs) or len(members) * len(configs) != len(pairs):
            raise ValueError("incomplete arm matrix")
        return self


class FreezeRequest(_Batch):
    @model_validator(mode="after")
    def check_registration(self):
        domains = {run.domain for run in self.runs}
        plan_for(self.analysis, domains)
        if (
            len(domains) > MAX_DOMAINS
            or len({run.member_id for run in self.runs}) > MAX_DOCUMENTS
            or any(len(run.experiment_id) > MAX_IDENTIFIER for run in self.runs)
        ):
            raise ValueError("report capacity exceeded")
        return self


class _ArchivedBatch(_Batch):
    @property
    def protocol(self) -> StudyProtocol:
        # Only immutable report reads can encounter pre-registry A:B metadata.
        # Keep its original analysis untouched for dispatch digest verification.
        if (
            "protocol" not in self.analysis
            and self.analysis.get("paired_comparison") == "A:B"
        ):
            return protocol_by_version(ORIGINAL)
        return super().protocol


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


class _DecisionFields(_Model):
    run_id: RunId
    case_id: Identifier
    repetition: int
    case_digest: Digest
    view_digest: Digest
    authorization_digest: Digest
    answerable: bool
    verdict: Literal["correct", "incorrect", "needs_review", "unavailable"]
    correctness_revision: int = 0
    support_revision: int = 0
    support_verdict: Literal["supported", "unsupported", "needs_review"] | None = None
    correctness_digest: Digest
    support_digest: Digest
    observations: attribution.Observations | None = None
    comparison: dict | None = None
    synthetic: bool = False
    failed: bool = False
    worker_identity_digest: Digest | None = None


class Decision(_DecisionFields):
    support_unavailable_reason: SupportUnavailable | None = Field(
        default=None, exclude_if=lambda reason: reason is None
    )
    support_source: Literal["human", "llm"] | None = Field(
        default=None, exclude_if=lambda source: source is None
    )
    execution_issue: Literal["conflict", "unverified"] | None = Field(
        default=None, exclude_if=lambda issue: issue is None
    )
    evidence_result: Literal[
        "complete", "partial", "missing", "execution_failed", "no_trace", "unlocalized"
    ]


class _ArchivedDecision(_DecisionFields):
    # v1 and v2 did not retain enough information to reconstruct a hit rate.
    evidence_observed: bool


class _SnapshotFields(_Model):
    classification: Classification
    domains_digest: Digest


class _Publication(_SnapshotFields):
    version: Literal["managed-report/4"]
    decisions: tuple[Decision, ...]
    projection: dict
    batch: FreezeRequest


class Snapshot(_SnapshotFields):
    """Decoder for previously frozen bytes, never used to issue a report."""

    version: Literal[
        "managed-report/1", "managed-report/2", "managed-report/3", "managed-report/4"
    ]
    decisions: tuple[Decision, ...] | tuple[_ArchivedDecision, ...]
    projection: dict | None = None
    batch: _ArchivedBatch

    @model_validator(mode="after")
    def check_version(self):
        if not self.decisions or isinstance(self.decisions[0], Decision) != (
            self.version in {"managed-report/3", "managed-report/4"}
        ):
            raise ValueError("unexpected evidence record for report version")
        return self


@dataclass(frozen=True, slots=True)
class _VerifiedDispatch:
    expected: dict[str, object]
    authorization: str


def _verified_cases(service: PlatformService, batch: _Batch):
    """Java checks the registration matrix. Independently check all execution pins."""
    members = {}
    sources = {}
    analysis_digest = digest_json(batch.analysis)
    protocol = batch.protocol
    executions = 0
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
            or (
                run.config_digest
                and run.config_digest != dispatch.expected.get("config_digest")
            )
        ):
            raise ValueError("unverified study run")
        protocol.check_role(run.arm_code, dispatch.expected)
        if (
            isinstance(batch, FreezeRequest)
            and not dispatch.expected["research"]["synthetic"]
            and policy.get("model_profile") != protocol.roles[run.arm_code]["metering"]
        ):
            raise ValueError("unverified study model profile")
        publication(service.run_history, record)
        plan = service.run_history.plan(run.run_id)
        executions += len(plan.case_ids) * plan.repetitions
        if isinstance(batch, FreezeRequest) and (
            executions > MAX_EXECUTIONS
            or any(len(key) > MAX_IDENTIFIER for key in plan.case_ids)
        ):
            raise ValueError("report capacity exceeded")
        if isinstance(batch, FreezeRequest) and (
            not plan.primary_scope
            or plan.primary_scope.model_dump(mode="json")
            != dispatch.expected.get("primary_scope")
        ):
            raise ValueError("unverified primary scope")
        pair = (
            run.domain,
            plan.primary_scope,
            dispatch.grant_id,
            plan.benchmark_release,
            plan.case_ids,
            plan.seed,
            plan.repetitions,
        )
        if members.setdefault(run.member_id, pair) != pair:
            raise ValueError("unpaired study arms")
        source = plan.original_document.source_sha256
        if sources.setdefault(source, run.member_id) != run.member_id:
            raise ValueError("duplicate document in the study")
        reader = service.run_history.artifact_reader(run.run_id)
        receipts = reader.manifest().ingestion_receipts
        expected = {
            (case_id, repetition, plan.seed + repetition - 1)
            for case_id in plan.case_ids
            for repetition in range(1, plan.repetitions + 1)
        }
        applicable = {}
        # The authorization covers every case ID. Compute it once per checked
        # run and derive it anew on the next freeze or authorized read.
        verified = _VerifiedDispatch(dispatch.expected, dispatch.authorization)
        for case in reader.cases():
            answerable = case.gold_answer.kind != BenchmarkAnswerKindV2.ABSTAIN
            if applicable.setdefault(case.case_id, answerable) != answerable:
                raise ValueError("inconsistent applicability across repetitions")
            key = case.case_id, case.repetition, case.seed
            if key not in expected:
                raise ValueError("unregistered case, repetition or seed")
            expected.remove(key)
            receipt = (
                receipts[case.repetition - 1]
                if len(receipts) == plan.repetitions
                else None
            )
            yield run, case, verified, receipt
        if expected:
            raise ValueError("incomplete frozen document")
        if (
            plan.primary_scope
            and PrimaryScope.from_cases(applicable) != plan.primary_scope
        ):
            raise ValueError("primary scope differs from execution")


def _evidence_result(case: RunArtifactCaseV2) -> str:
    if case.status != "completed":
        return "execution_failed"
    if case.evidence_judgment.status.value == "observed":
        return case.evidence_judgment.value
    if (
        not case.adapter_result
        or case.adapter_result.trace.final_context.observation_status
        != ObservationStatus.OBSERVED
    ):
        return "no_trace"
    return "unlocalized"


def _decision(
    service: PlatformService,
    run: RunPin,
    case: RunArtifactCaseV2,
    dispatch: _VerifiedDispatch,
    receipt,
) -> Decision:
    # Freeze the effective verdict and the digest of each complete ledger. A
    # revision that only changes the review note still creates a new version.
    run_id = run.run_id

    def ledger(store):
        if store is None:
            raise ValueError("missing review service")
        return store.get(
            run_id, case.case_id, case.repetition, artifact_case_digest=case.case_digest
        )

    correctness = ledger(service.case_reviews)
    support = ledger(service.answer_support_reviews)
    # A review can assess an observed answer. The execution attestation
    # separately determines whether that answer belongs to this treatment.
    issue = execution_issue(case.adapter_result)
    decision = support_review = None
    support_reason = "answer_unavailable" if issue else support_unavailable_reason(case)
    verdict = "unavailable"
    if issue is None and can_review_answer(case):
        decision = correctness.latest_human or correctness.latest
        if support_reason is None:
            support_review = support.latest_human or support.latest
        verdict = (
            decision.verdict.value
            if decision
            else case.answer_judgment.value or case.answer_judgment.status.value
        )
    research = dispatch.expected.get("research") or {}
    return Decision(
        run_id=run_id,
        case_id=case.case_id,
        repetition=case.repetition,
        case_digest=case.case_digest,
        view_digest=digest_json(_observed_view(run, case, verdict)),
        authorization_digest=dispatch.authorization,
        observations=attribution.observe(case, receipt),
        execution_issue=issue.value if issue else None,
        failed=case.status != "completed" or issue is not None,
        synthetic=research.get("synthetic") is True
        or any(
            route.startswith("mock/") for route in research.get("required_models", [])
        ),
        worker_identity_digest=research.get("worker_identity_digest"),
        answerable=case.gold_answer.kind != BenchmarkAnswerKindV2.ABSTAIN,
        evidence_result="execution_failed" if issue else _evidence_result(case),
        verdict=verdict,
        correctness_revision=decision.revision if decision else 0,
        support_unavailable_reason=support_reason,
        support_source=support_review.source.value if support_review else None,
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


def _domains(batch: _Batch, decisions: tuple[_DecisionFields, ...]) -> list[dict]:
    """Original managed-report/1 projection, including its rate subtraction."""
    runs = {run.run_id: run for run in batch.runs}
    groups = defaultdict(lambda: defaultdict(dict))
    for row in decisions:
        run = runs[row.run_id]
        key = run.member_id, row.case_id, row.repetition
        groups[run.domain][run.arm_code][key] = row
    first, second = batch.protocol.pair
    domains = []
    for domain, arms in sorted(groups.items()):
        stats = [_arm_stats(code, arms[code]) for code in sorted(arms)]
        rates = {item["arm_code"]: item["pass_rate"] for item in stats}
        a, b = rates[first], rates[second]
        wins = losses = ties = missing = 0
        for key, left in arms[first].items():
            right = arms[second][key]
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
                "documents": len({key[0] for key in arms[first]}),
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


def _classification(
    service, batch, decisions, domains, *, controls=None, checks=None
) -> Classification:
    first, second = batch.protocol.pair
    if (
        batch.classification != "CONFIRMATORY"
        or batch.analysis.get("primary_metric") != "answer_pass_rate"
        or not domains
        or any(row.execution_issue for row in decisions)
        or {row.run_id for row in decisions} != {pin.run_id for pin in batch.runs}
    ):
        return "EXPLORATORY"
    # infer() applies completeness and coverage to each primary comparison.
    # Reference verdicts are disclosed in their own arm.
    pairs = {(pin.member_id, pin.arm_code): pin.run_id for pin in batch.runs}
    for pin in batch.runs:
        if pin.arm_code == first and not (
            controls[pin.member_id]
            if controls is not None
            else strict_pair(
                service,
                pin.run_id,
                pairs[pin.member_id, second],
                analysis=batch.analysis,
                checks=checks,
            )
        ):
            return "EXPLORATORY"
        if pin.arm_code not in (first, second) and not strict_reference(
            service,
            pin.run_id,
            analysis=batch.analysis,
            arm_code=pin.arm_code,
            checks=checks,
        ):
            return "EXPLORATORY"
    return "CONFIRMATORY"


def _evidence_stats(rows: list[Decision]) -> dict:
    counts = Counter(row.evidence_result for row in rows if row.answerable)
    observed = counts["complete"] + counts["partial"] + counts["missing"]
    reasons = {
        key: counts[key]
        for key in ("execution_failed", "no_trace", "unlocalized")
        if counts[key]
    }
    return {
        "evidence_observed": observed,
        "evidence_observation_rate": observed / counts.total() if counts else None,
        "evidence_complete": counts["complete"],
        "evidence_partial": counts["partial"],
        "evidence_missing": counts["missing"],
        "evidence_complete_rate": counts["complete"] / observed if observed else None,
        "evidence_unavailable": sum(reasons.values()),
        "evidence_unavailable_reasons": reasons,
    }


def _results(batch: FreezeRequest, decisions, controls):
    """Project complete document clusters and pair observations without another retrieval."""
    protocol = batch.protocol
    first, second = protocol.pair
    by_id = {pin.run_id: pin for pin in batch.runs}
    pins = {(pin.member_id, pin.arm_code): pin for pin in batch.runs}
    groups = defaultdict(lambda: defaultdict(dict))
    for row in decisions:
        pin = by_id[row.run_id]
        key = pin.member_id, row.case_id, row.repetition
        rows = groups[pin.member_id][pin.arm_code]
        if key in rows:
            raise ValueError("duplicate report coordinate")
        rows[key] = row

    if {(m, a) for m in groups for a in groups[m]} != pins.keys():
        raise ValueError("missing registered document or arm")
    domains = _domains(batch, decisions)
    diagnostics = {}
    for summary in domains:
        name = summary["domain"]
        members = sorted({run.member_id for run in batch.runs if run.domain == name})
        documents = []
        gains = []
        alignments = []
        for member in members:
            arms = groups[member]
            baseline = arms[first]
            if not baseline or any(
                rows.keys() != baseline.keys()
                or any(
                    row.answerable != baseline[k].answerable for k, row in rows.items()
                )
                for rows in arms.values()
            ):
                raise ValueError("unpaired case coordinates")
            scores = []
            for code in sorted(arms):
                stats = _arm_stats(code, arms[code])
                scores.append({"run_id": pins[member, code].run_id, **stats})
            planned = paired = 0
            questions = defaultdict(list)
            for key, left in baseline.items():
                right = arms[second][key]
                diagnosis = attribution.diagnose(
                    left,
                    right,
                    shared=protocol.share_index,
                    controlled=controls[member],
                )
                if left.execution_issue or right.execution_issue:
                    diagnosis["status"] = "UNVERIFIED_CONTROL"
                alignments.append(diagnosis)
                for row in (left, right):
                    diagnostics[row.run_id, row.case_id, row.repetition] = diagnosis
                if left.answerable:
                    planned += 1
                    differences = questions[left.case_id]
                    if {left.verdict, right.verdict} <= {"correct", "incorrect"}:
                        paired += 1
                        differences.append(
                            int(right.verdict == "correct")
                            - int(left.verdict == "correct")
                        )
            # Average paired integer differences within a question, then within
            # a document. Round only the published values, never the two arms
            # before subtraction. Incomplete documents cannot contribute a gain.
            gain = None
            if planned and planned == paired:
                gain = sum(
                    Fraction(sum(values), len(values)) for values in questions.values()
                ) / len(questions)
                gains.append(gain)
            documents.append(
                {
                    "member_id": str(member),
                    "arms": scores,
                    "questions": len(questions),
                    "planned": planned,
                    "paired": paired,
                    "missing": planned - paired,
                    "delta": float(gain) if gain is not None else None,
                }
            )
        applicable = sum(doc["planned"] > 0 for doc in documents)
        summary.update(
            primary_documents=applicable,
            refusal_only_documents=len(documents) - applicable,
            document_results=documents,
            delta=float(sum(gains) / len(gains))
            if gains and not summary["missing"]
            else None,
            planned=sum(doc["planned"] for doc in documents),
            questions=sum(doc["questions"] for doc in documents),
            attribution=attribution.summarize(alignments),
        )
        for arm in summary["arms"]:
            code = arm["arm_code"]
            selected = [pins[member, code] for member in members]
            rows = [row for member in members for row in groups[member][code].values()]
            workers = {row.worker_identity_digest for row in rows}
            tokens = [pin.query_tokens for pin in selected]
            measured = batch.metering_complete and None not in tokens
            arm.update(
                primary=code in protocol.pair,
                adapter_id=protocol.roles[code]["adapter"],
                config_digest=selected[0].config_digest,
                worker_identity_digest=next(iter(workers))
                if len(workers) == 1
                else None,
                queries=len(rows),
                failed=sum(row.failed for row in rows),
                needs_review=sum(row.verdict == "needs_review" for row in rows),
                unavailable=sum(row.verdict == "unavailable" for row in rows),
                **_evidence_stats(rows),
                answer_support=support_summary(
                    (row.support_verdict, row.support_unavailable_reason) for row in rows
                ),
                query_tokens=sum(tokens) if measured else None,
                tokens_per_query=sum(tokens) / len(rows) if measured else None,
            )
    return domains, diagnostics


def _freeze_projection(service, batch, decisions, *, checks: BatchChecks | None = None):
    plan = plan_for(batch.analysis, {run.domain for run in batch.runs})
    if plan.data_kind == "PUBLIC_HOLDOUT" and any(row.synthetic for row in decisions):
        raise ValueError("synthetic execution cannot produce a public holdout report")
    first, second = batch.protocol.pair
    pins = {(run.member_id, run.arm_code): run.run_id for run in batch.runs}
    issues: dict[str, set[str]] = defaultdict(set)
    controls = {
        run.member_id: strict_pair(
            service,
            run.run_id,
            pins[run.member_id, second],
            analysis=batch.analysis,
            checks=checks,
            issues=issues[run.domain],
        )
        for run in batch.runs
        if run.arm_code == first
    }
    by_run = {pin.run_id: pin for pin in batch.runs}
    for row in decisions:
        if row.execution_issue:
            pin = by_run[row.run_id]
            issues[pin.domain].add(f"QUERY_EXECUTION_{row.execution_issue.upper()}")
            if pin.arm_code in (first, second):
                controls[pin.member_id] = False
    domains, diagnostics = _results(batch, decisions, controls)
    classification = _classification(
        service, batch, decisions, domains, controls=controls, checks=checks
    )
    # A missing reference verdict is local. Missing accounting on any executed
    # arm invalidates the whole batch, even if the input flag claims otherwise.
    measured = batch.metering_complete and all(
        run.query_tokens is not None for run in batch.runs
    )
    if not measured:
        classification = "EXPLORATORY"
    assessment = infer(
        domains, plan, classification=classification, data_kind=plan.data_kind
    )
    for domain in domains:
        domain["inference"]["reasons"].extend(sorted(issues[domain["domain"]]))
    projection = {
        "domains": domains,
        "inference": assessment,
        "metering_complete": measured,
        "comparison_eligible": all(controls.values()),
        "protocol_version": batch.analysis["protocol"]["version"],
    }
    pinned = tuple(
        row.model_copy(
            update={
                "comparison": diagnostics.get((row.run_id, row.case_id, row.repetition))
            }
        )
        for row in decisions
    )
    return _Publication(
        version="managed-report/4",
        batch=batch,
        classification=classification,
        decisions=pinned,
        projection=projection,
        domains_digest=digest_json(projection),
    )


def _path(service: PlatformService, study: UUID, digest: str) -> Path:
    service.home_access.require_managed()
    root = service.paths.home / "managed" / "reports" / str(study)
    path = root / (digest.removeprefix("sha256:") + ".json")
    if any(item.is_symlink() for item in (path, root, root.parent, root.parent.parent)):
        raise ValueError("invalid report storage")
    return path


def freeze_report(service: PlatformService, request: FreezeRequest) -> dict:
    service.home_access.require_managed()
    batch = FreezeRequest.model_validate(request).model_copy(
        update={"runs": tuple(sorted(request.runs, key=lambda run: run.run_id))}
    )
    decisions = tuple(
        _decision(service, *verified) for verified in _verified_cases(service, batch)
    )
    with BatchChecks(service) as checks:
        snapshot = _freeze_projection(service, batch, decisions, checks=checks)
        return _publish_report(service, snapshot, checks)


def _publish_report(
    service: PlatformService, snapshot: _Publication, checks: BatchChecks
) -> dict:
    batch = snapshot.batch
    raw = canonical_artifact_bytes(snapshot)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    destination = _path(service, batch.study_id, digest)
    destination.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    # Concurrent freezes can converge on an existing version, never replace it.
    with NamedTemporaryFile(dir=destination.parent) as staging:
        staging.write(raw)
        staging.flush()
        os.fsync(staging.fileno())
        with checks.publication_guard():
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


def _observed_view(run: RunPin, case: RunArtifactCaseV2, verdict: str) -> dict:
    # No extra source text. A small ranked list of verified DOCX coordinates
    # lets a recipient inspect the same case without expanding the snippet budget.
    trace = case.adapter_result.trace if case.adapter_result else None
    stages = []
    for name, stage in attribution.stages(trace).items():
        observed = stage and stage.observation_status == ObservationStatus.OBSERVED
        stages.append(
            {
                "stage": name,
                "observation_status": stage.observation_status.value
                if stage
                else "unobserved",
                "completeness": stage.completeness.value if stage else "unknown",
                "item_count": len(stage.items) if observed else None,
                "positions": [
                    {"rank": item.native_rank, "locations": _locations(trace, item)}
                    for item in stage.items[:5]
                ]
                if observed
                else [],
            }
        )
    return _case_view(run, case, verdict) | {"stages": stages}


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
    historical = snapshot.version == "managed-report/1"
    for (run, case, dispatch, receipt), decision in zip(
        _verified_cases(service, batch), snapshot.decisions, strict=True
    ):
        identity = (run.run_id, case.case_id, case.repetition)
        if (
            identity != (decision.run_id, decision.case_id, decision.repetition)
            or case.case_digest != decision.case_digest
            or dispatch.authorization != decision.authorization_digest
            or (
                not historical
                and attribution.observe(case, receipt) != decision.observations
            )
        ):
            raise ValueError("case identity mismatch")
        if identity == requested:
            # A new projection policy must never expand an older disclosure.
            project = _case_view if historical else _observed_view
            selected = project(run, case, decision.verdict)
            if digest_json(selected) != decision.view_digest:
                raise ValueError("case projection mismatch")
            if not historical:
                selected.update(
                    version=snapshot.version, comparison=decision.comparison
                )
            if snapshot.version == "managed-report/4":
                selected["evidence_result"] = decision.evidence_result
                selected["answer_support"] = {
                    "unavailable_reason": decision.support_unavailable_reason,
                    "verdict": decision.support_verdict,
                    "source": decision.support_source,
                    "revision": decision.support_revision,
                }
    header = {
        "study_id": str(batch.study_id),
        "registration_id": str(batch.registration_id),
        "report_digest": query.report_digest,
    }
    if query.run_id:
        if selected is None:
            raise ValueError("case outside the approved report")
        return header | selected
    if not historical:
        projection = snapshot.projection
        if not projection or digest_json(projection) != snapshot.domains_digest:
            raise ValueError("domain projection mismatch")
        return (
            header
            | {"classification": snapshot.classification, "version": snapshot.version}
            | projection
        )
    domains = _domains(batch, snapshot.decisions)
    if digest_json(domains) != snapshot.domains_digest:
        raise ValueError("domain projection mismatch")
    return header | {"classification": snapshot.classification, "domains": domains}
