"""A managed store stays private before, during and after engine restarts."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.cli import main
from rag_eval.managed.admission import resolve
from rag_eval.service import PlatformService
from rag_eval.storage.home_access import ManagedHomeError
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.managed_fixture import fixture

SECRET = "synthetic-controller-key-" * 2


def _managed(service, secret=SECRET):
    return create_app(
        service, managed=True, control_url="http://127.0.0.1:1", hmac_secret=secret
    )


def test_controlled_home_requires_explicit_mode_and_key_on_restart(tmp_path):
    home = tmp_path / "private"
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    service = PlatformService(PlatformPaths(home))
    with TestClient(_managed(service)) as client:
        assert client.get("/api/v1/runs").status_code == 404
        with pytest.raises(ManagedHomeError):
            create_app(service, start_supervisor=False)
    for path in (home, alias, alias / "runs"):
        with pytest.raises(ManagedHomeError):
            PlatformService(PlatformPaths(path), product_enabled=False)
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "runs").symlink_to(alias / "runs", target_is_directory=True)
    with pytest.raises(ManagedHomeError):
        PlatformService(PlatformPaths(mixed))
    with pytest.raises(ManagedHomeError):
        PlatformService(PlatformPaths(home), managed_secret="different-key" * 3)
    restarted = PlatformService(PlatformPaths(alias), managed_secret=SECRET)
    with pytest.raises(ManagedHomeError):
        _managed(restarted, "different-key" * 3)
    with pytest.raises(ManagedHomeError):
        create_app(restarted)
    with TestClient(_managed(restarted)) as client:
        assert client.post("/internal/v1/plans/resolve").status_code == 401
    assert SECRET.encode() not in (home / ".rag-eval-managed-v1").read_bytes()


def test_standalone_owner_prevents_managed_mount(tmp_path):
    paths = PlatformPaths(tmp_path)
    first = PlatformService(paths)
    public = create_app(first, start_supervisor=False)
    with TestClient(public) as client:
        with pytest.raises(ManagedHomeError):
            _managed(first)
        with pytest.raises(ManagedHomeError):
            _managed(PlatformService(paths))
        assert client.get("/api/v1/health").status_code == 200
        assert not (tmp_path / ".rag-eval-managed-v1").exists()


def test_managed_cli_does_not_grant_product_commands_even_with_key(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "private"
    _managed(PlatformService(PlatformPaths(home)))
    output = tmp_path / "schemas"
    monkeypatch.setenv("RAG_EVAL_HOME", str(home))
    monkeypatch.setenv("RAG_EVAL_SERVICE_SECRET", SECRET)
    commands = [
        ["serve"],
        ["run", "private-id"],
        ["verify-suite", "private-id", "1"],
        ["compare", "exploratory", "private-id"],
        ["export-schemas", str(output)],
    ]
    for command in commands:
        assert main(command) == 2
    monkeypatch.delenv("RAG_EVAL_SERVICE_SECRET")
    assert main(["verify-run", "private-id"]) == 2
    monkeypatch.setenv("RAG_EVAL_SERVICE_SECRET", "a" * 32)
    assert main(["verify-run", "private-id"]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "private-id" not in captured.err and SECRET not in captured.err
    assert not output.exists()


def test_managed_marker_corruption_cannot_be_rebound(tmp_path):
    paths = PlatformPaths(tmp_path)
    _managed(PlatformService(paths))
    marker = tmp_path / ".rag-eval-managed-v1"
    marker.write_bytes(b"broken")
    with pytest.raises(ManagedHomeError):
        PlatformService(paths, managed_secret=SECRET)
    marker.unlink()
    (tmp_path / "managed").mkdir()
    with pytest.raises(ManagedHomeError):
        PlatformService(paths)


def test_arm_metadata_binds_configuration_independently_of_document_and_name(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    service = fixture(tmp_path)
    original = resolve(service, "A")
    plan = original.plan
    a = original.metadata()
    b = resolve(service, "B").metadata()
    drift = resolve(service, "drift").metadata()
    assert a["release_id"] == plan.benchmark_release.release_id
    assert a["source_sha256"] == plan.original_document.source_sha256
    assert (
        a["context_policy"] == "native" and b["context_policy"] == "protected_text_kg"
    )
    assert a["query_mode"] == b["query_mode"] == "mix"
    assert a["config_digest"] != b["config_digest"]
    assert (
        a["comparison_digest"] == b["comparison_digest"] != drift["comparison_digest"]
    )
    assert a["system_digest"] == b["system_digest"] == drift["system_digest"]
    assert "adapter_config" not in json.dumps(a)
    plain = resolve(service, "one").metadata()
    assert plain["context_policy"] is None and plain["query_mode"] is None

    def changed(**updates):
        return replace(original, plan=plan.model_copy(update=updates)).metadata()

    another = changed(
        experiment_id="renamed",
        experiment_digest="sha256:" + "1" * 64,
        original_document=plan.original_document.model_copy(
            update={"source_sha256": "f" * 64}
        ),
        benchmark_release=plan.benchmark_release.model_copy(
            update={"release_id": "different"}
        ),
        case_ids=("another-case",),
    )
    for key in ("system_digest", "config_digest", "comparison_digest"):
        assert another[key] == a[key]
    for altered in (
        changed(system=plan.system.model_copy(update={"worker_profile_version": "v2"})),
        changed(
            query_config=plan.query_config.model_copy(update={"final_context_k": 4})
        ),
        changed(metric_descriptors=plan.metric_descriptors[:-1]),
    ):
        assert altered["comparison_digest"] != a["comparison_digest"]
        assert altered["config_digest"] != a["config_digest"]
