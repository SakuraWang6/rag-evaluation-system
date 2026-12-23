"""Validate the complete evidence matrix and recompute the checked-in summary."""

import json
import sys
from pathlib import Path
from statistics import median

from stack import require

FIXTURES = [
    (
        "quick-demo-qasper",
        2,
        "34ceea4ff73b1988d806b680ab7bfd82fbd02aca40ee8a4d74de7d5306646479",
    ),
    (
        "quick-demo-tatqa",
        2,
        "98eaabcff280281a272c6b9785fca3c1a1decf2d0e6baaa217229f8b3e517e94",
    ),
]


def check_fixtures(fixtures):
    require(
        sorted((f["suite"], f["revision"], f["manifest"]) for f in fixtures)
        == FIXTURES,
        "Expected only the two pinned public synthetic development releases",
    )


def distribution(values):
    values = list(values)
    require(values and min(values) > 0, "Missing or invalid timing")
    return {"min": min(values), "median": median(values), "max": max(values)}


def summarize(result):
    require(result["schema"] == 1, "Unknown measurement schema")
    require(
        set(result["sealed"])
        == {
            "studies",
            "registrations",
            "grants",
            "batch_slots",
            "arm_slots",
            "non_dev_jobs",
        }
        and not any(result["sealed"].values()),
        "Not an isolated development measurement",
    )
    check_fixtures(result["fixtures"])
    batches = result["throughput"]
    require(len(batches) == 12, "Incomplete throughput matrix")
    timings = {}
    for mode in ("serial", "parallel"):
        for cache in ("cold", "warm"):
            rows = [r for r in batches if r["mode"] == mode and r["cache"] == cache]
            require(len(rows) == 3, "Expected three independent batches")
            for row in rows:
                require(
                    row["verified"] == row["jobs"] == 4 and row["cases"] == 20,
                    "Missing run or invalid Artifact",
                )
                require(
                    row["peak"] == 1 if mode == "serial" else 2 <= row["peak"] <= 4,
                    "Dispatcher did not honor the intended width",
                )
                require(
                    row["calls"] == row["upstream"] + row["cache_hits"] == 44
                    and row["cache_hits"] == (44 if cache == "warm" else 0),
                    "Unexpected upstream or cache ledger",
                )
            timings[mode + "_" + cache] = distribution(row["seconds"] for row in rows)
    recovery = result["recovery"]
    require(len(recovery) == 3, "Incomplete crash trials")
    for row in recovery:
        require(
            row["signal"] == 9
            and row["preserved"] == row["verified_before_kill"] == row["recovered"] == 5
            and row["checked"] == row["completed"] == row["query_pairs"] == 10
            and row["reviewed"]
            and row["resolution"] == "NOT_DISPATCHED"
            and row["verify_run"] == "valid"
            and row["non_success"] == row["repeat_checkpoint_calls"] == 0
            and row["query_calls"] == 20
            and row["preparation_after_review"] == 2
            and row["kill_to_completed_s"] >= row["resume_to_completed_s"],
            "Unsafe or incomplete recovery",
        )
    gateway = result["gateway"]
    for key in ("quota", "burst_429", "spike_504"):
        data = gateway[key]
        require(
            data["calls"] == sum(data["http"].values())
            and data["p99_ms"] > 0
            and data["attempts"]
            == data["calls"] + data["retries"]
            == sum(data["ledger"].values()),
            "Gateway attempt reconciliation failed",
        )
    retry = gateway["burst_429"]
    require(
        retry["http"] == {"200": 100}
        and retry["ledger"] == {"UPSTREAM_429": 200, "SUCCESS": 100},
        "Unexpected retry behavior",
    )
    spike = gateway["spike_504"]
    require(
        spike["ledger"] == {"INDETERMINATE": 15, "CIRCUIT_OPEN": 3, "SUCCESS": 6}
        and spike["http"] == {"504": 15, "503": 3, "200": 6}
        and spike["retries"] == 0
        and gateway["breaker"] == ["OPEN", "HALF_OPEN", "CLOSED"] * 3,
        "Unsafe replay or unverified breaker transitions",
    )
    quota = gateway["quota"]
    bursts = quota["bursts"]
    passed = sum(b["accepted"] for b in bursts)
    ceiling = sum(b["ceiling"] for b in bursts)
    require(
        len(bursts) == 5
        and all(
            2 <= b["accepted"] <= b["ceiling"] == 2 + b["ms"] // 500 for b in bursts
        )
        and all(
            2 * (i + 1)
            <= b["initial_accepted_cumulative"]
            <= sum(x["accepted"] for x in bursts[: i + 1])
            for i, b in enumerate(bursts)
        )
        and quota["http"] == {"200": passed, "429": 120 - passed}
        and quota["ledger"]
        == {"SUCCESS": passed, "LOCAL_THROTTLE": quota["attempts"] - passed},
        "Quota envelope mismatch",
    )

    def ratio(left, right):
        return round(timings[left]["median"] / timings[right]["median"], 3)

    return {
        "wall_s": timings,
        "cold_concurrency_speedup": ratio("serial_cold", "parallel_cold"),
        "warm_concurrency_speedup": ratio("serial_warm", "parallel_warm"),
        "parallel_cache_speedup": ratio("parallel_cold", "parallel_warm"),
        "combined_speedup": ratio("serial_cold", "parallel_warm"),
        "warm_hit_fraction": sum(
            r["cache_hits"] for r in batches if r["cache"] == "warm"
        )
        / sum(r["calls"] for r in batches if r["cache"] == "warm"),
        "resume_s": distribution(r["resume_to_completed_s"] for r in recovery),
        "kill_to_completion_s": distribution(
            r["kill_to_completed_s"] for r in recovery
        ),
        "bucket_utilization": round(passed / ceiling, 4),
        "quota_violations": sum(b["accepted"] > b["ceiling"] for b in bursts),
    }


if __name__ == "__main__":
    path = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else Path(__file__).with_name("measurements.json")
    )
    data = json.loads(path.read_text())
    calculated = summarize(data)
    require(
        calculated == data["summary"], "Stored summary does not match the observations"
    )
    print(json.dumps(calculated, indent=2))
