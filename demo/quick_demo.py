"""Start the isolated development stack, wait for readiness and verify both Artifacts."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "-f", "compose.yaml"]
SERVICES = ["control", "webui"]  # pulls in the private engine, database, cache and mock


def compose(*args: str, timeout: int = 30) -> None:
    subprocess.run([*COMPOSE, *args], cwd=ROOT, timeout=timeout, check=True)


def start() -> None:
    stage = "Docker Engine and Compose"
    try:
        compose("version")
        subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15, check=True
        )
        stage = "building images (Docker Hub, Maven Central, npm and PyPI)"
        compose("build", timeout=1200)
        stage = "service readiness (inspect ports, health checks and available memory)"
        compose(
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "150",
            *SERVICES,
            timeout=190,
        )
        stage = "synthetic development run and Artifact verification"
        compose("run", "--rm", "--no-deps", "-T", "demo", timeout=360)
        compose("port", "webui", "8088")
    except (subprocess.SubprocessError, OSError) as error:
        print(f"Demo failed during {stage}: {error}", file=sys.stderr)
        print(
            "Run docker compose ps -a and docker compose logs --tail 40. "
            "Fix the dependency, then rerun with the same project name.",
            file=sys.stderr,
        )
        raise SystemExit(1) from error


if __name__ == "__main__":
    start()
