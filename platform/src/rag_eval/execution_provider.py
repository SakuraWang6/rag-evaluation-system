"""Provider boundary for isolated Adapter Workers.

The executor owns Wire Protocol calls and evaluation semantics. Providers own
only physical process/container lifecycle and path/endpoint resolution.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.contracts.native import ResolvedAdapterConfigV2
from rag_eval.storage.atomic import atomic_write_json
from rag_eval.worker.client import WorkerClient
from rag_eval.worker.process import WorkerCommand, WorkerProcess, reserve_loopback_port


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    command: WorkerCommand
    run_id: str
    log_path: Path
    source_dir: Path
    work_dir: Path


class WorkerHandle(Protocol):
    client: WorkerClient
    worker_pid: int | None
    handle_id: str | None
    launch_metadata: dict[str, object]

    def resolve_adapter_config(
        self, config: ResolvedAdapterConfigV2
    ) -> ResolvedAdapterConfigV2: ...

    def stop(self) -> None: ...
    def cancel(self) -> bool: ...


class ExecutionProvider(Protocol):
    name: str

    def start(self, request: ExecutionRequest) -> WorkerHandle: ...
    def terminate(self, handle_id: str) -> bool: ...


@dataclass(slots=True)
class LocalWorkerHandle:
    process: WorkerProcess
    client: WorkerClient
    worker_pid: int | None
    work_dir: Path | None = None
    handle_id: str | None = None
    launch_metadata: dict[str, object] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.launch_metadata is None:
            self.launch_metadata = {"provider": "local", "resolver_strategy": "loopback_process"}

    def resolve_adapter_config(
        self, config: ResolvedAdapterConfigV2
    ) -> ResolvedAdapterConfigV2:
        return config

    def stop(self) -> None:
        self.process.stop()

    def cancel(self) -> bool:
        confirmed = self.process.cancel()
        if self.work_dir is not None:
            record_cancelled_liveness(self.work_dir, confirmed=confirmed)
        return confirmed


class LocalProcessProvider:
    name = "local"

    def start(self, request: ExecutionRequest) -> LocalWorkerHandle:
        process = WorkerProcess(request.command, run_id=request.run_id, log_path=request.log_path)
        client = process.start()
        return LocalWorkerHandle(
            process=process,
            client=client,
            worker_pid=process.process.pid if process.process is not None else None,
            work_dir=request.work_dir,
        )

    def terminate(self, handle_id: str) -> bool:
        return False


def runtime_endpoint(logical_ref: str, provider_name: str) -> tuple[str | None, dict[str, object]]:
    """Resolve only at launch; ExperimentSpec retains no physical endpoint."""
    if logical_ref == "worker.managed":
        return None, {
            "logical_endpoint_ref": logical_ref,
            "resolver_strategy": "worker-managed",
            "effective_endpoint_identity_digest": "sha256:" + hashlib.sha256(logical_ref.encode()).hexdigest(),
        }
    if logical_ref == "ollama.local":
        endpoint = "http://host.docker.internal:11434" if provider_name == "docker" else "http://127.0.0.1:11434"
        strategy = "docker-host-bridge" if provider_name == "docker" else "local-loopback"
    else:
        key = "RAG_EVAL_LOGICAL_ENDPOINT_" + "".join(char if char.isalnum() else "_" for char in logical_ref.upper())
        endpoint = os.environ.get(key)
        if not endpoint:
            raise ValueError(f"logical endpoint {logical_ref!r} is not configured")
        strategy = "explicit-logical-endpoint"
    return endpoint, {
        "logical_endpoint_ref": logical_ref,
        "resolver_strategy": strategy,
        "effective_endpoint_identity_digest": "sha256:" + hashlib.sha256(endpoint.encode("utf-8")).hexdigest(),
    }


def runtime_service_endpoint(endpoint: str, provider_name: str) -> str:
    """Translate a configured service URL into the selected Worker network.

    Product LLM providers are configured from the host UI.  A loopback URL is
    still correct for a local Worker, but from an isolated Docker Worker it
    must address the host bridge.  No request is performed here.
    """

    if provider_name != "docker":
        return endpoint
    parsed = urlsplit(endpoint)
    host = parsed.hostname.casefold().rstrip(".") if parsed.hostname else ""
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return endpoint
    port = f":{parsed.port}" if parsed.port is not None else ""
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    return urlunsplit(
        (
            parsed.scheme,
            f"{userinfo}host.docker.internal{port}",
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


@dataclass(slots=True)
class DockerWorkerHandle:
    container_id: str
    client: WorkerClient
    worker_pid: int | None
    launch_metadata: dict[str, object]
    host_source: Path
    host_work: Path
    runtime_endpoints: tuple[str, ...] = ()

    @property
    def handle_id(self) -> str:
        return self.container_id

    def resolve_adapter_config(
        self, config: ResolvedAdapterConfigV2
    ) -> ResolvedAdapterConfigV2:
        return config.model_copy(
            update={
                "source_dir": "/rag-eval/source",
                "work_dir": "/rag-eval/work",
            }
        )

    def stop(self) -> None:
        try:
            # Give the Worker a chance to close its adapter before the
            # container is removed.  Besides graceful child shutdown this
            # lets adapters finalize and sanitize their run-scoped logs.
            self.client.close_adapter()
        except Exception:  # noqa: BLE001 - force-removal is the safe fallback
            pass
        finally:
            _docker(["rm", "--force", self.container_id], check=False)
            _redact_runtime_endpoint_logs(self.host_work, self.runtime_endpoints)
            self.client.close()

    def cancel(self) -> bool:
        result = _docker(["rm", "--force", self.container_id], check=False)
        confirmed = isinstance(result, subprocess.CompletedProcess) and result.returncode == 0
        record_cancelled_liveness(self.host_work, confirmed=confirmed)
        self.client.close()
        return confirmed


class DockerProvider:
    """Wire-compatible fresh-container provider; Docker is never imported by the executor."""

    name = "docker"

    def __init__(self, *, image_by_adapter: dict[str, str] | None = None) -> None:
        self.image_by_adapter = (
            SystemProfileRegistry().docker_images if image_by_adapter is None else image_by_adapter
        )

    def start(self, request: ExecutionRequest) -> DockerWorkerHandle:
        if shutil.which("docker") is None:
            raise RuntimeError("DockerProvider requires the docker CLI")
        uid = getattr(os, "getuid", lambda: 10001)()
        gid = getattr(os, "getgid", lambda: 10001)()
        if uid == 0:
            raise RuntimeError("DockerProvider refuses to run an Adapter Worker as root")
        image = self.image_by_adapter.get(request.command.adapter_id)
        if not image:
            raise ValueError(f"no standard Docker image is configured for {request.command.adapter_id!r}")
        # A tag is a convenient product-level reference but may be retargeted
        # between preview and launch. Resolve it once, then launch the exact
        # local content-addressed image and record both identities.
        image_id = _docker(["image", "inspect", image, "--format", "{{.Id}}"]).strip()
        if not image_id.startswith("sha256:"):
            raise RuntimeError(f"DockerProvider could not resolve an immutable image ID for {image!r}")
        request.source_dir.mkdir(parents=True, exist_ok=True)
        request.work_dir.mkdir(parents=True, exist_ok=True)
        host_port = reserve_loopback_port()
        container_port = host_port
        token = secrets.token_urlsafe(32)
        name = managed_container_name(request.run_id)
        argv = [
            "run", "--detach", "--rm", "--name", name,
            "--label", "rag-eval.managed=true",
            "--label", f"rag-eval.run_id={request.run_id}",
            "--user", f"{uid}:{gid}",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
            "--mount", f"type=bind,src={request.source_dir.resolve()},dst=/rag-eval/source,readonly",
            "--mount", f"type=bind,src={request.work_dir.resolve()},dst=/rag-eval/work",
            "-p", f"127.0.0.1:{host_port}:{container_port}",
            "-e", f"RAG_EVAL_WORKER_TOKEN={token}",
            "-e", "RAG_EVAL_WORKER_ALLOW_CONTAINER_BIND=1",
        ]
        if platform.system() != "Darwin":
            argv.extend(["--add-host", "host.docker.internal:host-gateway"])
        for key, value in sorted(request.command.environment.items()):
            argv.extend(["-e", f"{key}={value}"])
        argv.extend(
            [
                image_id,
                "--adapter-factory", request.command.adapter_factory,
                "--run-id", request.run_id,
                "--host", "0.0.0.0",
                "--port", str(container_port),
            ]
        )
        try:
            container_id = _docker(argv).strip()
        except RuntimeError as exc:
            # A worker launch can fail after Docker has created the named
            # container (for example, during an interrupted readiness check). The
            # next attempt must not blindly delete an arbitrary user
            # container that happens to share the generated name.  Inspect the
            # managed labels first and remove only the exact stale Platform
            # container before retrying once.
            message = str(exc).lower()
            if "already in use" not in message and "is already in use" not in message:
                raise
            if not _remove_managed_container(name, request.run_id):
                raise
            container_id = _docker(argv).strip()
        client = WorkerClient(
            f"http://127.0.0.1:{host_port}",
            token=token,
            run_id=request.run_id,
            timeout=request.command.request_timeout_seconds,
        )
        try:
            client.wait_until_ready()
            inspect = json.loads(_docker(["inspect", container_id, "--format", "{{json .State}}"])).get("Pid")
            return DockerWorkerHandle(
                container_id=container_id,
                client=client,
                worker_pid=int(inspect) if isinstance(inspect, int) and inspect > 0 else None,
                host_source=request.source_dir,
                host_work=request.work_dir,
                runtime_endpoints=tuple(
                    value
                    for key, value in request.command.environment.items()
                    if key.endswith("_HOST") and value
                ),
                launch_metadata={
                    "provider": "docker",
                    "image": image_id,
                    "image_reference": image,
                    "image_identity": image_id,
                    "container_id_digest": "sha256:" + hashlib.sha256(container_id.encode()).hexdigest(),
                },
            )
        except Exception:
            client.close()
            _docker(["rm", "--force", container_id], check=False)
            raise

    def terminate(self, handle_id: str) -> bool:
        return _docker(["rm", "--force", handle_id], check=False).returncode == 0


class ExecutionProviderRegistry:
    def __init__(self, *, profiles: SystemProfileRegistry | None = None) -> None:
        self._providers: dict[str, ExecutionProvider] = {
            "local": LocalProcessProvider(),
            "docker": DockerProvider(image_by_adapter=profiles.docker_images if profiles else None),
        }

    def get(self, name: str) -> ExecutionProvider:
        try:
            return self._providers[name]
        except KeyError as exc:
            raise ValueError(f"unknown execution provider {name!r}") from exc


def _docker(arguments: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str] | str:
    result = subprocess.run(["docker", *arguments], check=False, capture_output=True, text=True, timeout=60)
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(arguments[:2])} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout if check else result


def _remove_managed_container(name: str, run_id: str) -> bool:
    """Remove one stale container only when Platform ownership is proven.

    Docker's ``--rm`` cannot clean up a container when the process exits
    before the container lifecycle handle is returned.  The generated name is
    useful for retries, but it is not an ownership proof by itself.  Require
    both Platform's management label and the exact run ID before force-removal.
    """

    try:
        inspected = _docker(
            ["inspect", name, "--format", "{{json .Config.Labels}}"],
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if not isinstance(inspected, subprocess.CompletedProcess) or inspected.returncode != 0:
        return False
    try:
        labels = json.loads(inspected.stdout or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(labels, dict):
        return False
    if labels.get("rag-eval.managed") != "true" or labels.get("rag-eval.run_id") != run_id:
        return False
    try:
        removed = _docker(["rm", "--force", name], check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return isinstance(removed, subprocess.CompletedProcess) and removed.returncode == 0


def managed_container_name(run_id: str) -> str:
    """Return the bounded name used for Platform-managed Docker workers."""

    return f"rag-eval-{run_id}".replace("_", "-")[:63]


def cleanup_managed_run(run_id: str) -> bool:
    """Best-effort removal of one exact, label-verified stale worker."""

    return _remove_managed_container(managed_container_name(run_id), run_id)


def _redact_runtime_endpoint_logs(directory: Path, values: tuple[str, ...]) -> None:
    """Ensure provider-owned work logs cannot retain launch-only endpoints."""
    if not directory.exists():
        return
    for path in directory.rglob("*.log"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for value in sorted(set(values), key=len, reverse=True):
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            text = text.replace(value, f"[redacted endpoint sha256:{digest}]")
        path.write_text(text, encoding="utf-8")


def record_cancelled_liveness(work_dir: Path, *, confirmed: bool) -> None:
    """Finalize an adapter liveness record after its worker group has ended."""

    path = work_dir / "ingestion-liveness.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    now = datetime.now(UTC).isoformat()
    payload.update(
        {
            "stage": "cancelled",
            "updated_at": now,
            "terminal": True,
            "cancellation_confirmed": confirmed,
            "details": {
                "event": "worker_process_group_terminated",
                "termination_confirmed": confirmed,
            },
        }
    )
    atomic_write_json(path, payload)
