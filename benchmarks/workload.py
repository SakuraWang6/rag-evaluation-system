"""Internal dev-only client. Only the CLI and public HTTP endpoints change job state."""

import hashlib
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import driver

PLANS = Path("/data/benchmark-plans.json")
PROOF = Path("/data/benchmark-crash.json")
REASON = "Isolated synthetic benchmark, verified worker exit before dispatch"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def prepare():
    suites, digest = driver.prepare()
    plans = [
        driver.plan_suite(s, digest, seed=seed) for seed in (17, 18) for s in suites
    ]
    crash = driver.plan_suite(suites[0], digest, seed=19, repetitions=2)
    PLANS.write_text(json.dumps({"batch": plans, "crash": crash}))
    return [
        {
            "suite": s["suite_key"],
            "revision": s["revision"],
            "manifest": s["manifest_digest"],
        }
        for s in suites
    ]


def post(client, resource, body, etag=None):
    headers = {"Idempotency-Key": uuid.uuid4().hex}
    if etag:
        headers["If-Match"] = etag
    response = client.post(resource, json=body, headers=headers)
    response.raise_for_status()
    return response.json()


def wait(client, job, expected="COMPLETED"):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        response = client.get("jobs/" + job["job_id"]).raise_for_status()
        row = response.json()
        if row["status"] == expected:
            return response
        if row["status"] in {"COMPLETED", "CANCELLED", "NEEDS_REVIEW", "FAILED"}:
            raise RuntimeError(f"Unexpected {row['status']} ({row.get('reason_code')})")
        time.sleep(0.06)
    raise TimeoutError("Benchmark job did not reach " + expected)


def batch(client, plans, width):
    def admit(plan):
        return post(
            client, "development-admissions", {**plan, "cache_policy": "OPT_IN_ENABLED"}
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        admissions = list(pool.map(admit, plans))
    jobs = []
    started = time.monotonic_ns()
    for start in range(0, len(plans), width):
        selected = admissions[start : start + width]
        if width == 1:
            group = [post(client, "jobs", selected[0])]
        else:
            with ThreadPoolExecutor(max_workers=width) as pool:
                group = list(
                    pool.map(lambda body: post(client, "jobs", body), selected)
                )
        for job in group:
            row = wait(client, job).json()
            require(row["completed"] == row["total"] == 5, "Incomplete development run")
        jobs.extend(group)
    wall = (time.monotonic_ns() - started) / 1e9
    for job in jobs:
        driver.verify(job["run_id"])
    return {
        "seconds": round(wall, 3),
        "verified": len(jobs),
        "ids": [j["job_id"] for j in jobs],
    }


def crash(client, plan):
    # The control-plane ETag, gateway evidence, injector proof and receipt store must agree.
    PROOF.unlink(missing_ok=True)
    admission = post(client, "development-admissions", plan)
    job = post(client, "jobs", admission)
    resource = "jobs/" + job["job_id"]
    paused = wait(client, job, "NEEDS_REVIEW").json()
    require(paused["completed"] == 5 and paused["total"] == 10, "Wrong crash position")
    proof = PROOF.read_bytes()
    info = json.loads(proof)
    require(info["run_id"] == job["run_id"] and info["signal"] == 9, "Wrong victim")
    with driver.client() as reviewer:
        reviewer.headers.update(
            {"X-Principal-Id": "synthetic-reviewer", "X-Role": "approver"}
        )
        review = reviewer.get(resource + "/review").raise_for_status()
        [attempt] = review.json()["attempts"]
        require(
            attempt["attempt_id"] == info["attempt_id"]
            and attempt["dispatch_evidence"] is False
            and attempt["receipt_state"] == "MISSING"
            and attempt["previously_attested"] is False,
            "Non-dispatch unproven, refusing to resume",
        )
        post(
            reviewer,
            resource + "/resolve",
            {
                "attempt_id": attempt["attempt_id"],
                "reason": REASON,
                "disposition": "NOT_DISPATCHED",
                "evidence_digest": "sha256:" + hashlib.sha256(proof).hexdigest(),
            },
            review.headers["ETag"],
        )
    ready = client.get(resource).raise_for_status()
    require(ready.json()["status"] == "INTERRUPTED", "Resolution failed")
    resume = time.monotonic_ns()
    post(client, resource + "/resume", {"reason": REASON}, ready.headers["ETag"])
    completed = wait(client, job).json()
    end = time.monotonic_ns()
    require(completed["completed"] == 10, "Recovery omitted cases")
    driver.verify(job["run_id"])
    return {
        "ids": [job["job_id"]],
        "verified_before_kill": 5,
        "completed": 10,
        "signal": info["signal"],
        "resolution": "NOT_DISPATCHED",
        "verify_run": "valid",
        "kill_to_completed_s": round((end - info["kill_ns"]) / 1e9, 3),
        "resume_to_completed_s": round((end - resume) / 1e9, 3),
    }


def main(action):
    os.environ["RAG_EVAL_SERVICE_SECRET"] = Path("/run/worker/handoff").read_text()
    if action == "prepare":
        return prepare()
    plans = json.loads(PLANS.read_text())
    with driver.client() as client:
        if action == "crash":
            return crash(client, plans["crash"])
        if action == "warmup":
            return batch(client, plans["batch"][:1], 1)
        return batch(client, plans["batch"], {"serial": 1, "parallel": 4}[action])


if __name__ == "__main__":
    print("BENCH_JSON " + json.dumps(main(sys.argv[1])))
