"""CLI and public HTTP orchestration for exactly the two bundled development suites."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

FIXTURES = json.loads(Path(__file__).with_name("fixtures.json").read_bytes())
REVISION = FIXTURES["revision"]
SUITES = FIXTURES["suites"]

HOME = Path("/data")
OWNER = "demo-synthetic"
CLI = ["rag-eval", "--home", str(HOME)]
CONTROL = "http://127.0.0.1:8080/api/v1/"
UI = "http://127.0.0.1:8088/api/v1/"


def cli(*args):
    result = subprocess.run(
        [*CLI, *map(str, args)], capture_output=True, timeout=90, check=False
    )
    if result.returncode:
        raise RuntimeError(
            f"rag-eval {args[0]} failed (exit {result.returncode}). Check the engine and its volume."
        )
    return json.loads(result.stdout)


def plan_suite(suite, deployment, seed=17, repetitions=1):
    if (
        suite["split"] != "dev"
        or suite.get("pool_key") is not None
        or suite["post_partition"]["cases"] != 5
        or suite["revision"] != REVISION
        or suite["synthetic_source"] is not True
        or suite["source_dataset"] != suite["domain"]
        or suite["suite_key"] != "quick-demo-" + suite["domain"]
        or suite["suite_key"] not in SUITES
        or suite["manifest_digest"] != SUITES[suite["suite_key"]]
    ):
        raise ValueError("expected a five-case, synthetic development suite")
    result = cli(
        "create-suite-plans",
        suite["suite_key"],
        suite["revision"],
        "--digest",
        suite["manifest_digest"],
        "--owner",
        OWNER,
        "--seed",
        seed,
        "--deployment",
        deployment,
        "--repetitions",
        repetitions,
    )
    [plan] = result["plans"]
    return plan


def prepare():
    suites = cli("quick-demo", "--managed", "--build-only")
    if sorted(s["domain"] for s in suites) != ["qasper", "tatqa"]:
        raise ValueError("quick-demo did not provide the two expected fixtures")
    digest = cli("managed-deploy", "deployment.json")["deployment_digest"]
    return suites, digest


def submit(client, plan):
    def create(resource, body):
        response = client.post(
            resource,
            json=body,
            headers={"Idempotency-Key": "demo-" + resource + "-" + plan["plan_digest"]},
        )
        response.raise_for_status()
        return response.json()

    admission = create("development-admissions", plan)
    return create("jobs", {"admission_id": admission["admission_id"]})


def wait_for(client, job_id, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get("jobs/" + job_id)
        response.raise_for_status()
        row = response.json()
        if row["status"] == "COMPLETED":
            return row
        if row["status"] in {"FAILED", "CANCELLED", "NEEDS_REVIEW"}:
            raise RuntimeError(
                f"Job {job_id}: {row['status']} ({row.get('reason_code')}). Inspect control logs."
            )
        time.sleep(0.4)
    raise TimeoutError(
        f"Job {job_id} did not finish in {timeout}s. Inspect engine and control health."
    )


def client():
    return httpx.Client(
        base_url=CONTROL,
        trust_env=False,
        timeout=45,
        headers={
            "X-Principal-Id": OWNER,
            "X-Role": "researcher",
            "X-Proxy-Secret": Path("/run/identity/proxy").read_text(),
        },
    )


def verify(run_id):
    if cli("verify-run", run_id)["valid"] is not True:
        raise RuntimeError(f"Invalid Artifact for {run_id}")


def run():
    print(
        "Synthetic development only · Hybrid Worker · deterministic mock · no quality claims"
    )
    suites, digest = prepare()
    with (
        client() as control,
        httpx.Client(base_url=UI, trust_env=False, timeout=10) as ui,
    ):
        plans = {s["domain"]: plan_suite(s, digest) for s in suites}
        jobs = {domain: submit(control, plan) for domain, plan in plans.items()}
        if len({job["run_id"] for job in jobs.values()}) != 2:
            raise RuntimeError("expected two distinct runs")
        for domain, job in jobs.items():
            run_id = job["run_id"]
            result = wait_for(control, job["job_id"])
            view = ui.get("runs/" + run_id + "/progress").raise_for_status().json()
            if (
                result["run_id"] != run_id
                or view["run_id"] != run_id
                or view["visibility"] != "DEV"
                or view["status"] != "COMPLETED"
                or view["completed"] != 5
                or view["total"] != 5
            ):
                raise RuntimeError("unexpected progress at the WebUI boundary")
            verify(run_id)
            print(
                json.dumps(
                    {
                        "domain": domain,
                        "run_id": run_id,
                        "cases": 5,
                        "verify-run": "valid",
                    }
                )
            )
        listed = ui.get("jobs").raise_for_status().json()["items"]
        if not {job["run_id"] for job in jobs.values()} <= {
            j["run_id"] for j in listed
        }:
            raise RuntimeError("published runs missing from the WebUI list")
    print("PASS · 10/10 synthetic cases · 2 verified Artifacts")


def main():
    command = sys.argv[1]
    os.environ["RAG_EVAL_SERVICE_SECRET"] = Path("/run/worker/handoff").read_text()
    if command == "engine":
        cli("init", "--managed")
        cli("managed-deploy", "deployment.json")
        os.execvp(CLI[0], [*CLI, "serve", "--managed-worker"])
    elif command == "run":
        run()
    elif command == "verify":
        verify(sys.argv[2])
        print("rag-eval verify-run: valid")
    else:
        raise ValueError("unsupported demo action")


if __name__ == "__main__":
    main()
