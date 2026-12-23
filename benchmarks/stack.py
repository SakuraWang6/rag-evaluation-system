"""Host-side orchestration. Always a new Compose project, always loopback-only."""

import json
import os
import platform
import re
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, timeout=60, env=None):
    result = subprocess.run(
        args,
        cwd=ROOT,
        check=False,
        text=True,
        env=env,
        timeout=timeout,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode:
        raise RuntimeError(
            f"{args[0]} failed ({result.returncode})\n{result.stdout[-3000:]}"
        )
    return result.stdout.strip()


class Stack:
    def __init__(self):
        self.name = "rag-dev-bench-" + uuid.uuid4().hex[:12]
        self.env = dict(os.environ, COMPOSE_PROJECT_NAME=self.name, DEMO_PORT="0")

    def dc(self, *args, timeout=90):
        return command(
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-p",
            self.name,
            "-f",
            "compose.yaml",
            "-f",
            "benchmarks/compose.yaml",
            *args,
            timeout=timeout,
            env=self.env,
        )

    def start(self):
        print("Starting disposable development project", self.name, flush=True)
        self.dc("build", timeout=1200)
        self.dc(
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "150",
            "webui",
            "control",
            timeout=190,
        )
        self.dc("exec", "-T", "engine", "ps", "-axo", "pid=,ppid=,pgid=,stat=")
        require(
            self.db("SELECT count(*) FROM eval_jobs") == 0,
            "Expected empty development database",
        )

    def close(self):
        self.dc("down", "--volumes", "--remove-orphans", timeout=180)

    def environment(self):
        def version(service, *args):
            return self.dc("exec", "-T", service, *args).splitlines()[-1]

        cpu = platform.processor() or platform.machine()
        if platform.system() == "Darwin":
            cpu = command("sysctl", "-n", "machdep.cpu.brand_string")
        else:
            info = Path("/proc/cpuinfo")
            if info.is_file():
                cpu = next(
                    (
                        item.split(":")[-1].strip()
                        for item in info.read_text().splitlines()
                        if item.startswith("model name")
                    ),
                    cpu,
                )
        docker = json.loads(
            command(
                "docker",
                "info",
                "--format",
                "[{{json .ServerVersion}},{{json .Architecture}},{{.NCPU}},{{.MemTotal}},{{json .KernelVersion}}]",
            )
        )
        return {
            "host": platform.platform(),
            "cpu": cpu,
            "python_host": platform.python_version(),
            "docker": docker[0],
            "arch": docker[1],
            "vcpus": docker[2],
            "docker_memory_gib": round(docker[3] / 2**30, 2),
            "kernel": docker[4],
            "compose": command("docker", "compose", "version", "--short"),
            "engine": version("engine", "python", "-V"),
            "postgres": version("postgres", "postgres", "-V"),
            "redis": version("redis", "redis-cli", "-v"),
        }

    def enable_crash(self):
        self.dc(
            "-f",
            "benchmarks/crash.yaml",
            "up",
            "-d",
            "--no-build",
            "--no-deps",
            "--wait",
            "--wait-timeout",
            "60",
            "engine",
        )

    def task(self, action):
        args = ["probe"] if action == "probe" else ["demo", action]
        text = self.dc("run", "--rm", "--no-deps", "-T", *args, timeout=420)
        [result] = [
            line.removeprefix("BENCH_JSON ")
            for line in text.splitlines()
            if line.startswith("BENCH_JSON ")
        ]
        return json.loads(result)

    def clear_responses(self):
        # This project has only its own temporary Redis. Never clear quota or event state.
        def redis(*args):
            return self.dc("exec", "-T", "redis", "redis-cli", "--raw", *args)

        keys = set(redis("--scan", "--pattern", "gateway:cache:*").splitlines())
        require(
            all(re.fullmatch("gateway:cache:[0-9a-f]{64}", k) for k in keys),
            "Unexpected cache namespace",
        )
        if keys:
            redis("UNLINK", *sorted(keys))
        require(
            not redis("--scan", "--pattern", "gateway:cache:*"),
            "Response cache not cold",
        )
        time.sleep(1.1)  # full request bucket before each cold/warm pair

    def db(self, sql):
        output = self.dc(
            "exec",
            "-T",
            "-e",
            "PGOPTIONS=-c default_transaction_read_only=on",
            "postgres",
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "rag_eval",
            "-c",
            sql,
        )
        return json.loads(output)

    def budget(self):
        return self.db("""
            SELECT json_build_object(
                'studies', (SELECT count(*) FROM eval_studies),
                'registrations', (SELECT count(*) FROM experiment_registrations),
                'grants', (SELECT count(*) FROM job_grants),
                'batch_slots', (SELECT count(*) FROM sealed_test_grants),
                'arm_slots', (SELECT count(*) FROM grant_arms),
                'non_dev_jobs', (SELECT count(*) FROM job_admissions WHERE expected->>'split' IS DISTINCT FROM 'dev')
            )
        """)
