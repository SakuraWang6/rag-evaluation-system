"""Measure standalone read amplification on generated history and verified fixtures.

Run from a development checkout with the test dependencies installed:

    PYTHONPATH=platform/src:platform python platform/scripts/benchmark_history_reads.py

For the pre-pagination measurement, run the same script with --baseline and
PYTHONPATH pointing at the baseline checkout. All writes are in temporary homes.
The ASGI client starts no server and contacts no external endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from rag_eval.api import create_app
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.jobs import JobRecord, JobStatus
from rag_eval.runs.records import RUN_RECORD_V2_FILENAME, RunRecordStateV2, RunRecordV2
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_artifact_presentation_v2 import _write_v2_run

API = "/api/v1"
DETAILS = {
    "case": "/runs/run-1/cases/case-1",
    "report": "/runs/run-1/report",
    "comparison": "/comparisons/validate",
    "health": "/health",
}
COMPARISON = {"run_ids": ["run-1", "run-2"], "tier": "task_comparable"}
FULL_POLL = (
    "/health",
    "/product/formal-datasets",
    "/systems",
    "/experiments",
    "/runs",
    "/jobs",
)


def seed(paths: PlatformPaths, size: int) -> None:
    """Seed cancelled history plus one running Job and two comparable results."""
    service = PlatformService(paths, automatic_semantic_reviews=False)
    _write_v2_run(service, "run-1")
    _write_v2_run(service, "run-2")
    source = service.run_records.get("run-1")
    experiment = ExperimentSpec(
        experiment_id=source.experiment_id,
        dataset_release_id="dataset-release-1",
        system_id="system-under-test",
        adapter_id="adapter-under-test",
        case_selection_id="synthetic-history",
    )
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    # Generate files in bulk before starting the measured service. There are no
    # workers to dispatch, score or cancel during setup or measurement.
    for index in range(size + 1):
        stamp = instant + timedelta(seconds=index)
        current = index == size
        run_id = f"history-{index:06d}"
        binding = {
            "resolved_plan_path": source.resolved_plan_path,
            "resolved_plan_digest": source.resolved_plan_digest,
        }
        run = RunRecordV2(
            run_id=run_id,
            experiment_id=source.experiment_id,
            **binding,
            state=RunRecordStateV2.RUNNING if current else RunRecordStateV2.CANCELLED,
            created_at=stamp,
            started_at=stamp,
            completed_at=None if current else stamp,
        )
        job = JobRecord(
            job_id=f"job-{index:06d}",
            status=JobStatus.RUNNING if current else JobStatus.CANCELLED,
            experiment=experiment,
            **binding,
            created_at=stamp,
            updated_at=stamp,
            run_id=run_id,
            execution_provider="fixture",
        )
        directory = paths.runs / run_id
        directory.mkdir()
        (directory / RUN_RECORD_V2_FILENAME).write_text(
            run.model_dump_json(), encoding="utf-8"
        )
        (paths.jobs / f"{job.job_id}.json").write_text(
            job.model_dump_json(), encoding="utf-8"
        )


@contextmanager
def measure_files(root: Path):
    """Count successful whole-file record and Artifact reads, excluding SQLite internals."""
    reads = {"opens": 0, "bytes": 0}
    open_file = Path.open

    def counted(path, mode="r", *args, **kwargs):
        stream = open_file(path, mode, *args, **kwargs)
        if "r" in mode and path.is_relative_to(root):
            reads["opens"] += 1
            reads["bytes"] += os.fstat(stream.fileno()).st_size
        return stream

    with patch.object(Path, "open", counted):
        yield reads


async def request(client: AsyncClient, path: str):
    url = API + path
    if path == DETAILS["comparison"]:
        response = await client.post(url, json=COMPARISON)
    else:
        response = await client.get(url)
    response.raise_for_status()
    return response


async def measure_reads(client, root, paths):
    with measure_files(root) as reads:
        responses = [await request(client, path) for path in paths]
    return {
        **reads,
        "requests": len(responses),
        "response_bytes": sum(len(r.content) for r in responses),
    }


async def latency_p95(
    client: AsyncClient, rounds: int, *, concurrent: bool
) -> dict[str, float]:
    """Include event-loop delays by timing a concurrent batch from its common release."""
    samples = {name: [] for name in DETAILS}

    async def timed(name, path, start):
        await request(client, path)
        samples[name].append((time.perf_counter() - start) * 1000)

    for _ in range(rounds):
        if concurrent:
            start = time.perf_counter()
            await asyncio.gather(
                *(timed(name, path, start) for name, path in DETAILS.items())
            )
        else:
            for name, path in DETAILS.items():
                await timed(name, path, time.perf_counter())
    if concurrent:
        samples["batch"] = [max(row) for row in zip(*samples.values(), strict=True)]
    return {
        name: round(sorted(values)[math.ceil(0.95 * rounds) - 1], 3)
        for name, values in samples.items()
    }


async def benchmark(size: int, rounds: int, *, baseline: bool) -> dict:
    with TemporaryDirectory(prefix="rag-eval-read-benchmark-") as directory:
        paths = PlatformPaths(Path(directory))
        seed(paths, size)
        with measure_files(paths.home) as startup:
            service = PlatformService(paths, automatic_semantic_reviews=False)
            app = create_app(service, start_supervisor=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://local.test"
        ) as client:
            initial = FULL_POLL if baseline else (*FULL_POLL, "/jobs/active")
            # The fixture restores JSON records without any derived positions.
            # Report the one-time repair separately from a normal page load.
            restored = await measure_reads(client, paths.home, initial)
            first = await measure_reads(client, paths.home, initial)
            poll = await measure_reads(
                client, paths.home, FULL_POLL if baseline else ("/jobs/active",)
            )
            with measure_files(paths.home) as idle:
                if service.supervisor.run_once():
                    raise RuntimeError("synthetic history must not dispatch any worker")
            details = {
                name: await measure_reads(client, paths.home, (path,))
                for name, path in DETAILS.items()
            }
            repeated = {
                name: await measure_reads(client, paths.home, (path,))
                for name, path in DETAILS.items()
            }
            isolated = await latency_p95(client, rounds, concurrent=False)
            concurrent = await latency_p95(client, rounds, concurrent=True)
        return {
            "history_records": size,
            "mode": "baseline" if baseline else "indexed",
            "startup": startup,
            "after_raw_restore": restored,
            "initial_ui": first,
            "active_poll": poll,
            "idle_claim": idle,
            "first_detail": details,
            "repeated_detail": repeated,
            "rounds_per_mode": rounds,
            "isolated_p95_ms": isolated,
            "concurrent_p95_ms": concurrent,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 10000])
    parser.add_argument("--rounds", type=int, default=40)
    options = parser.parse_args()
    if options.rounds < 1 or any(size < 1 for size in options.sizes):
        parser.error("sizes and rounds must be positive")
    for size in options.sizes:
        metrics = asyncio.run(
            benchmark(size, options.rounds, baseline=options.baseline)
        )
        print(json.dumps(metrics, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
