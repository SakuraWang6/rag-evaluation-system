"""Measure synthetic JobStore submissions, same-home recovery and claim latency.

    PYTHONPATH=platform/src:platform python platform/scripts/benchmark_job_queue.py

Run the same script by absolute path with PYTHONPATH pointing at the checkout
under test. All data is temporary. No Supervisor, worker or model is started.
The read counts cover Job files, excluding SQLite internals. Contended counts
include both the retry and claim. Latency times the entire claim, including
writer contention, from the first Job read inside the retry.
"""

from __future__ import annotations

import argparse
import inspect
import json
import math
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from benchmark_history_reads import measure_files

from rag_eval.contracts.run import ExperimentSpec
from rag_eval.jobs import JobRecord, JobStatus, JobStore
from rag_eval.runs.plans import ResolvedRunPlanReferenceV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


def submit(store: JobStore, index: int) -> JobRecord:
    identifier = f"experiment-{index:06d}"
    return store.create_or_get_active(
        ExperimentSpec(
            experiment_id=identifier,
            dataset_release_id="synthetic-release",
            system_id="fixture",
            adapter_id="fixture",
            case_selection_id="synthetic-selection",
        ),
        resolved_plan=ResolvedRunPlanReferenceV2(
            path=f"resolved-run-plans/{identifier}.json", digest="sha256:" + "a" * 64
        ),
        execution_provider="fixture",
    )


def elapsed_ms(start: float) -> float:
    return round(1000 * (perf_counter() - start), 3)


def quantiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        f"p{p}_ms": ordered[math.ceil(p / 100 * len(ordered)) - 1] for p in (50, 95, 99)
    }


def contended_claim(
    store: JobStore, pool: ThreadPoolExecutor, index: int
) -> tuple[float, JobRecord | None, JobRecord]:
    """Start a claim at the first job read inside another thread's retry."""
    entered = threading.Event()
    ready = threading.Event()
    open_file = Path.open

    def signal_open(path, mode="r", *args, **kwargs):
        stream = open_file(path, mode, *args, **kwargs)
        if "r" in mode and path.suffix == ".json" and not entered.is_set():
            entered.set()
            if not ready.wait(10):
                raise TimeoutError("claim thread did not start")
        return stream

    with patch.object(Path, "open", signal_open):
        retry = pool.submit(submit, store, index)
        if not entered.wait(10):
            raise TimeoutError("retry did not read the matching record")
        start = perf_counter()
        ready.set()
        claimed = store.claim_next()
        latency = elapsed_ms(start)
        retried = retry.result()
    return latency, claimed, retried


def benchmark(root: Path, size: int, rounds: int) -> dict:
    paths = PlatformPaths(root / "queue")
    jobs = PlatformService(paths, automatic_semantic_reviews=False).jobs
    identifiers = []
    durations = []
    with measure_files(paths.jobs) as enqueue:
        began = perf_counter()
        for i in range(size):
            start = perf_counter()
            job = submit(jobs, i)
            durations.append(elapsed_ms(start))
            identifiers.append(job.job_id)
        enqueue.update(total_ms=elapsed_ms(began), **quantiles(durations))

    with measure_files(paths.jobs) as restart:
        start = perf_counter()
        jobs = PlatformService(paths, automatic_semantic_reviews=False).jobs
        if jobs.recover():
            raise ValueError("queued records must survive restart untouched")
        restart.update(elapsed_ms=elapsed_ms(start))

    with measure_files(paths.jobs) as retry:
        start = perf_counter()
        if submit(jobs, 0).job_id != identifiers[0]:
            raise ValueError("retry created a duplicate")
        retry.update(elapsed_ms=elapsed_ms(start))

    restored_paths = PlatformPaths(root / "restored")
    restored = PlatformService(restored_paths, automatic_semantic_reviews=False).jobs
    for path in paths.jobs.glob("*.json"):
        shutil.copy2(path, restored_paths.jobs)
    with measure_files(restored_paths.jobs) as cold:
        start = perf_counter()
        if submit(restored, 0).job_id != identifiers[0]:
            raise ValueError("restore lost active experiment")
        cold.update(elapsed_ms=elapsed_ms(start))

    durations = []
    with measure_files(paths.jobs) as contention, ThreadPoolExecutor(1) as pool:
        for i in range(rounds):
            latency, claimed, retried = contended_claim(jobs, pool, size - 1)
            if (
                not claimed
                or claimed.job_id != identifiers[i]
                or claimed.status != JobStatus.RUNNING
            ):
                raise ValueError("queue order changed")
            if retried.job_id != identifiers[-1]:
                raise ValueError("retry returned the wrong job")
            durations.append(latency)
        contention.update(**quantiles(durations))

    durations = []
    with measure_files(paths.jobs) as serial:
        for i in range(rounds, 2 * rounds):
            start = perf_counter()
            claimed = jobs.claim_next()
            durations.append(elapsed_ms(start))
            if not claimed or claimed.job_id != identifiers[i]:
                raise ValueError("serial claim missed queue head")
        serial.update(**quantiles(durations))

    return {
        "code": inspect.getfile(JobStore),
        "size": size,
        "claim_rounds": rounds,
        "enqueue": enqueue,
        "restart": restart,
        "retry": retry,
        "restore_without_index": cold,
        "claim_during_retry": contention,
        "serial_claim": serial,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=100)
    opts = parser.parse_args()
    if opts.rounds < 1 or 2 * opts.rounds > opts.size:
        parser.error("require size >= 2 * rounds and rounds >= 1")
    with TemporaryDirectory(prefix="rag-eval-queue-") as directory:
        print(
            json.dumps(
                benchmark(Path(directory), opts.size, opts.rounds), sort_keys=True
            )
        )
