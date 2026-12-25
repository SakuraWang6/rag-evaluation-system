"""Exercise a fresh disposable Compose project, dependency failure and restart."""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(value, message):
    if not value:
        raise RuntimeError(message)


def main():
    name = "rag-demo-test-" + uuid.uuid4().hex[:12]
    env = dict(os.environ, COMPOSE_PROJECT_NAME=name, DEMO_PORT="0")
    print("Testing disposable project", name, flush=True)

    def compose(*args, capture=False, timeout=90):
        result = subprocess.run(
            ["docker", "compose", "-f", "compose.yaml", "-p", name, *args],
            cwd=ROOT,
            env=env,
            timeout=timeout,
            check=True,
            stdout=subprocess.PIPE if capture else None,
            text=True,
        )
        return (result.stdout or "").strip()

    def run():
        subprocess.run(
            [sys.executable, "demo/quick_demo.py"],
            cwd=ROOT,
            env=env,
            timeout=1800,
            check=True,
        )

    def db():
        query = """
        SELECT (SELECT count(*) FROM eval_jobs WHERE status='COMPLETED'),
               (SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'),
               (SELECT count(*) FROM llm_usage_ledger WHERE outcome='SUCCESS'),
               (SELECT count(*) FROM llm_usage_ledger),
               (SELECT count(*) FROM job_grants), (SELECT count(*) FROM experiment_registrations)
        """
        return compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "rag_eval",
            "-Atc",
            query,
            capture=True,
        )

    def view():
        address = compose("port", "webui", "8088", capture=True)
        require(address.startswith("127.0.0.1:"), "demo must stay on loopback")
        url = f"http://{address}/api/v1/"
        forged = {
            "X-Role": "approver",
            "X-Principal-Id": "other",
            "X-Proxy-Secret": "fake",
        }
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            request = urllib.request.Request(url + path, headers=forged)
            with opener.open(request, timeout=5) as response:
                return json.load(response)

        require(
            get("session") == {"role": "researcher", "subject_id": "demo-synthetic"},
            "identity was not fixed",
        )
        require(
            get("studies")["items"] == [],
            "unexpected study in development-only project",
        )
        for path in (
            "registration-history",
            "disclosures",
            "jobs/foreign/review",
            "reports",
        ):
            try:
                get(path)
            except urllib.error.HTTPError as error:
                require(error.code == 404, "unexpected demo edge status")
            else:
                raise RuntimeError(f"unexpected route: {path}")
        return {item["run_id"] for item in get("jobs")["items"]}

    try:
        run()
        before = view()
        require(
            len(before) == 2 and db() == "2|10|22|22|0|0",
            "unexpected counts after first run",
        )
        subprocess.run(
            [sys.executable, "demo/summary.py", "--check"],
            cwd=ROOT,
            env=env,
            timeout=180,
            check=True,
        )
        compose("stop", "redis")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            try:
                compose(
                    "exec",
                    "-T",
                    "control",
                    "curl",
                    "-s",
                    "-f",
                    "http://127.0.0.1:8080/actuator/health",
                    timeout=8,
                    capture=True,
                )
            except subprocess.CalledProcessError as error:
                require(error.returncode == 22, "expected unhealthy HTTP response")
                print("PASS · unavailable Redis fails readiness", flush=True)
                break
            time.sleep(1)
        else:
            raise RuntimeError("expected loss of readiness after dependency failure")
        compose("stop", "control", "engine")
        run()
        require(
            before == view() and db() == "2|10|22|22|0|0",
            "restart created a duplicate job or inference",
        )
        print(
            "PASS · restart, replay, identity boundaries and zero sealed budget",
            flush=True,
        )
    finally:
        compose("down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    main()
