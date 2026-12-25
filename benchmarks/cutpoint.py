"""Disposable engine only. Hold the sixth admission response until its Worker is dead."""

import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx

WORKER = "rag_eval_hybrid_rag_adapter.adapter:create_worker_definition"
CALLBACK = re.compile(r"/internal/v1/jobs/([0-9a-f-]{36})/attempts")


def kill_worker(engine_pid, run_id):
    # Pin the process before reading its identity. No name-only, host or group kills.
    expected = [
        "-P",
        "-m",
        "rag_eval.worker.main",
        "--adapter-factory",
        WORKER,
        "--run-id",
        run_id + "-rep-0002",
        "--host",
        "127.0.0.1",
        "--port",
    ]
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            fd = os.pidfd_open(int(entry.name))
        except ProcessLookupError:
            continue
        try:
            status = (entry / "status").read_text()
            if f"\nPPid:\t{engine_pid}\n" not in status:
                continue
            argv = (
                (entry / "cmdline").read_bytes().decode().rstrip("\x00").split("\x00")
            )
            if argv[1:-1] != expected or not argv[-1].isdigit():
                continue
            start = time.monotonic_ns()
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            if not select.select([fd], [], [], 3)[0]:
                raise RuntimeError("Worker failed to exit")
            return start
        except FileNotFoundError:
            continue
        finally:
            os.close(fd)
    raise RuntimeError("Expected an isolated Hybrid child for repetition two")


class Barrier(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def forward(self):
        if not self.path.startswith(("/internal/v1/jobs/", "/v1/")):
            return self.send_error(404)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in {"host", "connection"}
        }
        response = self.server.control.request(
            self.command, self.path, headers=headers, content=body
        )
        if match := CALLBACK.fullmatch(self.path):
            request = json.loads(body)
            if (
                response.is_success
                and request["repetition"] == 2
                and request["lease_epoch"] == 1
                and response.json()["permitted"]
            ):
                run_id = match[1].replace("-", "")
                if request["run_id"] != run_id or self.server.verified[run_id] != 5:
                    raise RuntimeError("Unexpected crash boundary")
                start = kill_worker(self.server.engine.pid, run_id)
                with Path("/data/benchmark-crash.json").open("x") as proof:
                    json.dump(
                        {
                            "kill_ns": start,
                            "run_id": run_id,
                            "signal": 9,
                            "attempt_id": response.json()["attempt_id"],
                        },
                        proof,
                    )
        if (
            self.path.endswith("/receipt")
            and response.is_success
            and json.loads(body)["status"] == "VERIFIED"
        ):
            self.server.verified[json.loads(body)["run_id"]] += 1
        self.send_response(response.status_code)
        for name in (
            "Content-Type",
            "X-Gateway-Token",
            "X-Trace-Id",
            "X-Call-Id",
            "Retry-After",
        ):
            if name in response.headers:
                self.send_header(name, response.headers[name])
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        self.wfile.write(response.content)

    do_POST = forward
    do_PUT = forward


if __name__ == "__main__":
    if (
        os.environ["RAG_EVAL_CONTROL_URL"] != "http://127.0.0.1:18080"
        or not Path("/.dockerenv").exists()
    ):
        raise RuntimeError("Only run in the disposable crash-test engine")
    with ThreadingHTTPServer(("127.0.0.1", 18080), Barrier) as server:
        server.verified = Counter()
        server.control = httpx.Client(
            base_url="http://127.0.0.1:8080", trust_env=False, timeout=30
        )
        server.engine = subprocess.Popen([sys.executable, "driver.py", "engine"])
        signal.signal(signal.SIGTERM, lambda *_: server.engine.terminate())
        Thread(target=server.serve_forever, daemon=True).start()
        raise SystemExit(server.engine.wait())
