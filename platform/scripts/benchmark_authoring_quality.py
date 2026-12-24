"""Measure the public semantic quality workflow on synthetic DOCX candidates.

Run from a checkout with the platform and its test helpers on PYTHONPATH:

    PYTHONPATH=platform/src:platform python platform/scripts/benchmark_authoring_quality.py

Use the matching fixture contract in each checkout. See docs/audit/REVIEW_68_86.md
for the two editor arguments introduced after 683a419. The source guard checks
that both implementation and fixture come from the selected checkout.
Each measurement starts with a fresh copy of the same pre-job dataset. HTTP
requests stop at a local httpx stub. No model, listener or API key is needed.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import inspect
import json
import os
import shutil
import time
import tracemalloc
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from rag_eval.authoring.models import (
    AnswerEvidenceCandidate,
    CandidateEvidence,
    DiscoveryMethod,
)
from rag_eval.authoring.quality import REQUIRED_QUALITY_DIMENSIONS, AuditMethod
from rag_eval.authoring.service import AuthoringService
from rag_eval.authoring.workflow import AuthoringWorkflow
from tests.rag_eval_platform.test_authoring import mini_docx


def seed(root: Path, size: int):
    service = AuthoringService(root)
    dataset_id = service.upload_docx(
        filename="synthetic.docx", payload=mini_docx()
    ).authoring_dataset_id
    workflow = service.workflow
    targets = workflow.discover_targets(
        service.analyze(dataset_id), provider=DiscoveryMethod.RULE
    )
    eligible = {t.capability: t for t in targets if t.generation_eligible}
    # Different answers and capabilities expose a peer copied from the wrong Case.
    examples = (
        (eligible["table_lookup"], "延迟指标对应的数值是多少？", "42 ms"),
        (
            eligible["single_document_retrieval"],
            "概述中关于受控延迟的原句是什么？",
            "受控延迟为 42 ms。",
        ),
    )
    # Submit in reverse order to distinguish job order from the sorted peer list.
    expected, revisions = {}, {}
    for index in reversed(range(size)):
        target, question, answer = examples[index % len(examples)]
        identifier = f"candidate-{index:04d}"
        candidate = workflow.create_question(
            service.get(dataset_id),
            editor="load-generator",
            candidate_id=identifier,
            target_id=target.target_id,
            question=f"核验 Q{index:04d} 时，{question}",
        )
        workflow.resolve_answer_evidence(
            service.get(dataset_id),
            editor="load-generator",
            candidate_id=identifier,
            expected_candidate_version=candidate.version,
            resolution=AnswerEvidenceCandidate(
                answer_kind="text",
                canonical_answer=answer,
                evidence=[
                    CandidateEvidence(source_object_id=target.primary_object_ids[0])
                ],
            ),
        )
        ledger = workflow.ledger
        case_id = ledger.case_id_for_candidate(identifier)
        history = ledger.gold_history(dataset_id, ledger.gold_id_for_case(case_id))
        if len(history) != 2:
            raise ValueError(f"{identifier} expected draft and proposed Gold revisions")
        revisions[identifier] = history[-1].gold_revision_id
        expected[identifier] = {
            "candidate_id": identifier,
            "question": candidate.question,
            "expected_answer": history[-1].payload.answer.model_dump(mode="json"),
            "required_evidence_capability": target.capability,
        }
    return dataset_id, expected, revisions


@contextmanager
def count_json_reads(root: Path, reads):
    """Count successful whole JSON reads, excluding SQLite and directory walks."""
    original = Path.open

    def measured(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        if "r" in mode and path.suffix == ".json" and path.is_relative_to(root):
            size = os.fstat(stream.fileno()).st_size
            reads["json_reads"] += 1
            reads["json_bytes"] += size
            if path.parts[-4:-2] == ("ledger", "gold"):
                reads["gold_reads"] += 1
                reads["gold_bytes"] += size
            if path.parts[-2:] == ("targets", "targets.json"):
                reads["target_reads"] += 1
                reads["target_bytes"] += size
        return stream

    with patch.object(Path, "open", measured):
        yield


class OllamaFixture:
    """Validate actual serialized SOURCE JSON, preserving request and peer order."""

    def __init__(self, expected, reads):
        self.expected = expected
        self.reads = reads
        self.requests = []
        self.before_first = self.before_last = None

    def __call__(self, url, **kwargs):
        if self.reads is not None:
            self.before_last = dict(self.reads)
            if not self.requests:
                self.before_first = self.before_last
        payload = kwargs["json"]
        if payload["stream"] or not isinstance(payload["format"], dict):
            raise ValueError("expected a structured Ollama quality request")
        (source,) = json.loads(payload["prompt"].split("\n\nSOURCE JSON:\n", 1)[1])
        current = source["current_candidate"]
        identifier = current["candidate_id"]
        submitted = {
            "candidate_id": identifier,
            "question": current["question"],
            "expected_answer": current["answer_evidence"]["answer"],
            "required_evidence_capability": current["target_capability"],
        }
        peers = source["duplicate_candidates"]
        ordered = [key for key in sorted(self.expected) if key != identifier]
        if submitted != self.expected[identifier] or peers != [
            self.expected[k] for k in ordered
        ]:
            raise ValueError(
                f"unexpected semantic input or peer order for {identifier}"
            )
        # Reuse verified candidate details in the audit output instead of recording
        # another copy of each peer's answer and question for every single request.
        self.requests.append(
            {**submitted, "peers": [item["candidate_id"] for item in peers]}
        )
        finding = {
            "judgment": "PASS",
            "reason": "fixture",
            "confidence": "MEDIUM",
            "needs_human_review": True,
        }
        result = {
            "overall_reason": "synthetic advisory assessment",
            "gold_completeness": "HUMAN_REVIEW_REQUIRED",
            "findings": {
                dimension.value: finding for dimension in REQUIRED_QUALITY_DIMENSIONS
            },
            "alternative_screenings": {
                item["alternative_id"]: {**finding, "judgment": "UNCERTAIN"}
                for item in source["alternative_candidates"]
            },
        }
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"response": json.dumps(result)},
        )


def conclusions(workflow, dataset, completed, revisions):
    if completed.state != "completed":
        errors = [
            (item.candidate_id, item.error_detail)
            for item in completed.items
            if not item.assessment_id
        ]
        raise RuntimeError(f"semantic job failed: {errors}")
    results = {
        item.assessment_id: item
        for item in workflow.list_quality_assessments(dataset)
        if item.audit_method == AuditMethod.LLM_ASSISTED_SEMANTIC
    }
    if len(results) != len(revisions):
        raise ValueError("expected one persisted semantic assessment per candidate")
    summary = []
    for item in completed.items:
        assessment = results[item.assessment_id]
        if (
            assessment.candidate_id != item.candidate_id
            or assessment.binding.gold_revision_id != revisions[item.candidate_id]
            or assessment.human_release_eligible
            or not assessment.needs_human_review
            or assessment.assessment_result != "PASS"
            or assessment.gold_completeness != "HUMAN_REVIEW_REQUIRED"
        ):
            raise ValueError(
                "assessment is stale, misattributed or improperly authoritative"
            )
        summary.append(
            {
                "candidate_id": item.candidate_id,
                "result": assessment.assessment_result.value,
                "completeness": assessment.gold_completeness.value,
                "needs_human_review": assessment.needs_human_review,
                "findings": {
                    f.dimension.value: f.judgment.value for f in assessment.findings
                },
                "alternative_screenings": [
                    s.judgment for s in assessment.alternative_screenings
                ],
            }
        )
    return summary


def measure_job(workflow, dataset, candidate_ids, *, trace_memory):
    if trace_memory:
        tracemalloc.start()
    try:
        start = time.perf_counter()
        job = workflow.create_quality_assessment_job(
            dataset, candidate_ids=candidate_ids, provider=DiscoveryMethod.OLLAMA
        )
        completed = workflow.run_quality_assessment_job(dataset, job_id=job.job_id)
        milliseconds = (time.perf_counter() - start) * 1000
        peak = tracemalloc.get_traced_memory()[1] if trace_memory else None
        return completed, round(milliseconds, 3), peak
    finally:
        if trace_memory:
            tracemalloc.stop()


def benchmark(home: Path, size: int, rounds: int):
    template = home / "seed"
    dataset_id, expected, revisions = seed(template, size)

    def execute(mode):
        with TemporaryDirectory(dir=home) as workspace:
            root = shutil.copytree(template, Path(workspace) / "authoring")
            service = AuthoringService(root)
            dataset = service.get(dataset_id)
            workflow = service.workflow
            reads = Counter() if mode == "audit" else None
            provider = OllamaFixture(expected, reads)
            meter = (
                count_json_reads(root, reads) if reads is not None else nullcontext()
            )
            gc.collect()
            with meter, patch.object(httpx, "post", provider):
                completed, milliseconds, peak = measure_job(
                    workflow, dataset, list(expected), trace_memory=mode == "memory"
                )
            assessments = conclusions(workflow, dataset, completed, revisions)
            if [item["candidate_id"] for item in provider.requests] != list(expected):
                raise ValueError("unexpected request count or submission order")
            semantics = {"requests": provider.requests, "assessments": assessments}
            return {
                "milliseconds": milliseconds,
                "peak": peak,
                "total": reads,
                "before_first": provider.before_first,
                "before_last": provider.before_last,
                "semantics": semantics,
            }

    # The read audit, timing and Python allocation sample are separate passes.
    audited = execute("audit")
    timed = [execute("time") for _ in range(rounds)]
    memory = execute("memory")
    if any(sample["semantics"] != audited["semantics"] for sample in [*timed, memory]):
        raise ValueError("semantic inputs or assessment outcomes varied between passes")
    samples = [sample["milliseconds"] for sample in timed]
    encoded = json.dumps(audited["semantics"], sort_keys=True).encode()
    return {
        "candidates": size,
        "gold_revisions": size * 2,
        "median_ms": median(samples),
        "samples_ms": samples,
        "tracemalloc_peak_bytes": memory["peak"],
        "reads": {
            key: audited[key] for key in ("before_first", "before_last", "total")
        },
        "semantic_sha256": hashlib.sha256(encoded).hexdigest(),
        **audited["semantics"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform-root", type=Path, default=Path("platform"))
    parser.add_argument("--sizes", type=int, nargs="+", default=[2, 4, 8, 16])
    parser.add_argument("--rounds", type=int, default=3)
    options = parser.parse_args()
    if options.rounds < 1 or min(options.sizes) < 2:
        parser.error("rounds must be positive and each size at least two")
    platform = options.platform_root.resolve()
    for component in (AuthoringService, AuthoringWorkflow, mini_docx):
        path = Path(inspect.getfile(component)).resolve()
        if not path.is_relative_to(platform):
            parser.error(f"unexpected implementation or fixture checkout: {path}")
    for size in options.sizes:
        with TemporaryDirectory(prefix="rag-quality-benchmark-") as home:
            result = benchmark(Path(home).resolve(), size, options.rounds)
            if not result["reads"]["total"].get("gold_reads"):
                raise ValueError("no ledger reads detected, check the fixture root")
            print(
                json.dumps({"platform": str(platform), **result}, ensure_ascii=False),
                flush=True,
            )


if __name__ == "__main__":
    main()
