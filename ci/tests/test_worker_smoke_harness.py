from __future__ import annotations

import importlib.util
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.requirements import Requirement

SCRIPT = Path(__file__).resolve().parents[1] / "run_worker_smoke.py"
SPEC = importlib.util.spec_from_file_location("run_worker_smoke", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeDocker:
    def __init__(self, logs: str = "") -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.log_output = logs

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))

    def start(self, spec: Any, image: str, token: str, run_id: str) -> str:
        self.calls.append(("start", spec.name, image, token, run_id))
        return "container-id"

    def published_port(self, container_id: str) -> int:
        self.calls.append(("port", container_id))
        return 45123

    def logs(self, container_id: str) -> str:
        self.calls.append(("logs", container_id))
        return self.log_output

    def remove(self, container_id: str) -> None:
        self.calls.append(("remove", container_id))


class FakeClient:
    def __init__(
        self,
        spec: Any,
        *,
        identity_override: Mapping[str, Any] | None = None,
    ) -> None:
        self.spec = spec
        self.identity_override = dict(identity_override or {})
        self.calls: list[str] = []

    def wait_until_ready(self, timeout: float) -> Mapping[str, Any]:
        del timeout
        self.calls.append("health")
        identity = {
            "protocol_version": "2.0",
            "adapter_id": self.spec.adapter_id,
            "adapter_version": "0.2.0",
            "system_id": self.spec.system_id,
            "system_version": self.spec.system_version,
            **self.identity_override,
        }
        return {
            "protocol_version": "2.0",
            "identity": identity,
            "status": "initialized",
            "ready": True,
            "details": {"prepared": False},
        }

    def health(self, timeout: float = 5.0) -> Mapping[str, Any]:
        return self.wait_until_ready(timeout)

    def assert_retired_routes_absent(self, timeout: float = 5.0) -> None:
        del timeout
        self.calls.append("retired-routes")

    def close(self, timeout: float = 10.0) -> Mapping[str, Any]:
        self.calls.append("close")
        return {"closed": True}


@pytest.fixture
def lock_path() -> Path:
    return Path(__file__).resolve().parents[1] / "worker-runtime-lock.yaml"


class FakeClock:
    now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


@pytest.fixture
def readiness(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, FakeClock]:
    clock = FakeClock()
    monkeypatch.setattr(MODULE, "time", clock)
    return MODULE.WorkerHttpClient("http://127.0.0.1", "token", "run"), clock


def test_readiness_allows_one_cold_capability_probe(readiness, monkeypatch) -> None:
    client, clock = readiness
    calls = []

    def probe(timeout: float):
        assert 0 < timeout <= 60
        calls.append(timeout)
        clock.sleep(min(timeout, 9.5))
        if timeout < 9.5:
            raise MODULE.SmokeError("capability import still in progress")
        return {"ready": True}

    monkeypatch.setattr(client, "health", probe)
    assert client.wait_until_ready(60)["ready"]
    assert len(calls) == 1


def test_readiness_limits_requests_and_backoff_to_remaining_time(
    readiness, monkeypatch
) -> None:
    client, clock = readiness
    deadline = clock.monotonic() + 0.25
    requests = []

    def starting(timeout: float):
        assert len(requests) < 10, "polling without backoff"
        requests.append((timeout, deadline - clock.monotonic()))
        return {"ready": False, "status": "starting"}

    monkeypatch.setattr(client, "health", starting)
    with pytest.raises(MODULE.SmokeError, match="timed out"):
        client.wait_until_ready(0.25)
    assert len(requests) >= 2
    assert all(0 < timeout <= remaining for timeout, remaining in requests)
    assert clock.monotonic() <= deadline


def test_readiness_retries_connection_error_then_starting(
    readiness, monkeypatch
) -> None:
    client, clock = readiness
    replies = iter([None, {"ready": False, "status": "starting"}, {"ready": True}])

    def probe(timeout: float):
        assert timeout > 0
        reply = next(replies)
        if reply is None:
            raise MODULE.SmokeError("connection refused")
        return reply

    monkeypatch.setattr(client, "health", probe)
    start = clock.monotonic()
    assert client.wait_until_ready(1)["ready"]
    assert 0 < clock.monotonic() - start < 1


def test_readiness_rejects_late_success(readiness, monkeypatch) -> None:
    client, clock = readiness

    def late(timeout: float):
        clock.sleep(1.01)
        return {"ready": True}

    monkeypatch.setattr(client, "health", late)
    with pytest.raises(MODULE.SmokeError, match="timed out"):
        client.wait_until_ready(1)


@pytest.mark.parametrize("worker", ["lightrag", "rag-anything"])
def test_runtime_lock_uses_full_source_and_image_pins(
    lock_path: Path, worker: str
) -> None:
    spec = MODULE.load_worker_spec(lock_path, worker)
    assert len(spec.source_revision) == 40
    assert spec.locked_image == f"{spec.image_repository}@{spec.image_digest}"
    assert spec.image_platform == "linux/arm64"
    assert spec.source_repository.startswith("https://github.com/")
    assert spec.source_tag


@pytest.mark.parametrize("worker", ["lightrag", "rag-anything"])
def test_adapter_can_be_installed_with_locked_runtime(
    lock_path: Path, worker: str
) -> None:
    source = yaml.safe_load(lock_path.read_text())["workers"][worker]["source"]
    project = lock_path.parents[1] / "adapters" / worker / "pyproject.toml"
    requirements = [
        Requirement(item)
        for item in tomllib.loads(project.read_text())["project"]["dependencies"]
    ]
    runtime = Requirement(source["expected_package"])
    dependency = next(item for item in requirements if item.name == runtime.name)
    assert source["package_version"] in dependency.specifier


def test_worker_installs_and_publish_matrix_match_runtime_lock(lock_path: Path) -> None:
    root = lock_path.parents[1]
    workflow = root / ".github" / "workflows" / "publish-worker-images.yml"
    publish = yaml.safe_load(workflow.read_text())["jobs"]["publish"]
    images = {
        row["worker"]: row["image"] for row in publish["strategy"]["matrix"]["include"]
    }
    workers = yaml.safe_load(lock_path.read_text())["workers"]
    assert images == {
        key: value["image"]["repository"] for key, value in workers.items()
    }
    for name, worker in workers.items():
        spec = MODULE.load_worker_spec(lock_path, name)
        runtime = Requirement(worker["source"]["expected_package"])
        adapter = root / "adapters" / name
        pins = [
            Requirement(line)
            for line in (adapter / "requirements-worker.txt").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        target = next(pin for pin in pins if pin.name == runtime.name)
        assert target.url == f"git+{spec.source_repository}@{spec.source_revision}"
        assert spec.system_version in runtime.specifier
        assert (adapter / "Dockerfile").resolve() == (
            root / worker["image"]["build_source"]
        ).resolve()
        assert "adapter/requirements-worker.txt" in (adapter / "Dockerfile").read_text()


def test_worker_provenance_accepts_only_the_locked_git_commit(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "lightrag")
    for revision in (spec.source_revision, "0" * 40):
        client = FakeClient(
            spec,
            identity_override={
                "system_version": f"{spec.system_version}+git.{revision}"
            },
        )
        if revision == spec.source_revision:
            MODULE._validate_health(spec, client.health())
        else:
            with pytest.raises(MODULE.SmokeError, match="system_version mismatch"):
                MODULE._validate_health(spec, client.health())


def test_mutable_image_reference_is_rejected(tmp_path: Path, lock_path: Path) -> None:
    value = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    value["workers"]["lightrag"]["image"]["repository"] += ":latest"
    candidate = tmp_path / "worker-lock.yaml"
    candidate.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    with pytest.raises(MODULE.SmokeError, match="mutable tag"):
        MODULE.load_worker_spec(candidate, "lightrag")


def test_docker_command_has_ephemeral_loopback_and_tmpfs(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "lightrag")
    arguments = MODULE.docker_run_arguments(
        spec, "candidate:local", "secret-token", "run-id", "safe-name"
    )
    assert "--pull=never" in arguments
    assert f"127.0.0.1::{MODULE.CONTAINER_PORT}" in arguments
    assert arguments.count("--tmpfs") == 2
    assert "RAG_EVAL_WORKER_ALLOW_CONTAINER_BIND=1" in arguments
    assert "RAG_EVAL_WORKER_TOKEN=secret-token" in arguments
    assert "--adapter-factory" in arguments
    assert "OLLAMA_HOST" not in " ".join(arguments)


def test_lifecycle_passes_and_always_removes_container(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "lightrag")
    docker = FakeDocker()
    client = FakeClient(spec)
    result = MODULE.run_smoke(
        spec,
        image="candidate:local",
        pull=False,
        startup_timeout=1,
        docker=docker,
        client_factory=lambda *_: client,
    )
    assert result["result"] == "PASS"
    assert client.calls == ["health", "retired-routes", "close"]
    assert docker.calls[-1] == ("remove", "container-id")


def test_identity_mismatch_fails_with_stage_and_cleanup(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "lightrag")
    docker = FakeDocker()
    client = FakeClient(spec, identity_override={"system_version": "drifted"})
    with pytest.raises(MODULE.SmokeError, match="during health"):
        MODULE.run_smoke(
            spec,
            image="candidate:local",
            pull=False,
            startup_timeout=1,
            docker=docker,
            client_factory=lambda *_: client,
        )
    assert docker.calls[-1] == ("remove", "container-id")


def test_failure_log_redacts_token(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "lightrag")
    docker = FakeDocker()

    class FailingClient(FakeClient):
        def wait_until_ready(self, timeout: float) -> Mapping[str, Any]:
            del timeout
            token = next(call[3] for call in docker.calls if call[0] == "start")
            docker.log_output = f"Authorization: Bearer {token}"
            raise MODULE.SmokeError("unavailable")

    with pytest.raises(MODULE.SmokeError) as captured:
        MODULE.run_smoke(
            spec,
            image="candidate:local",
            pull=False,
            startup_timeout=1,
            docker=docker,
            client_factory=lambda *_: FailingClient(spec),
        )
    assert "<redacted>" in str(captured.value)
    token = next(call[3] for call in docker.calls if call[0] == "start")
    assert token not in str(captured.value)


def test_pull_is_explicit_and_precedes_start(lock_path: Path) -> None:
    spec = MODULE.load_worker_spec(lock_path, "rag-anything")
    docker = FakeDocker()
    client = FakeClient(spec)
    MODULE.run_smoke(
        spec,
        image=spec.locked_image,
        pull=True,
        startup_timeout=1,
        docker=docker,
        client_factory=lambda *_: client,
    )
    assert docker.calls[0] == ("pull", spec.locked_image)
    assert docker.calls[1][0] == "start"


def test_print_locked_image_does_not_invoke_docker(
    lock_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = MODULE.main(
        [
            "--worker",
            "lightrag",
            "--lock",
            str(lock_path),
            "--print-locked-image",
            "--docker",
            "definitely-not-a-real-docker-command",
        ]
    )
    assert result == 0
    assert (
        capsys.readouterr()
        .out.strip()
        .endswith(
            "@sha256:c1b5391b0a113a54a9c9773b70fcab466ae295da97f3866a74b4e66de5c93a94"
        )
    )


@pytest.mark.parametrize("worker", ["hybrid-rag", "closed-book"])
def test_project_worker_requires_an_explicit_image_and_checks_identity(
    lock_path: Path, worker: str, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = MODULE.load_worker_spec(lock_path, worker)
    assert spec.adapter_id == spec.system_id == worker
    assert MODULE.main(["--worker", worker, "--print-locked-image"]) == 1
    assert "--image" in capsys.readouterr().err
    options = {
        "image": "candidate:local",
        "pull": False,
        "startup_timeout": 10,
        "docker": FakeDocker(),
    }
    result = MODULE.run_smoke(
        spec, client_factory=lambda *_: FakeClient(spec), **options
    )
    assert result["result"] == "PASS"
    if worker == "hybrid-rag":
        version, digest = result["system_version"].split("+src.")
        assert len(digest) == 64
    else:
        version = result["system_version"]
    metadata = SCRIPT.parents[1] / "adapters" / worker / "pyproject.toml"
    assert version == tomllib.loads(metadata.read_text())["project"]["version"]
    stale = FakeClient(spec, identity_override={"system_version": "stale"})
    with pytest.raises(MODULE.SmokeError, match="system_version mismatch"):
        MODULE.run_smoke(spec, client_factory=lambda *_: stale, **options)
