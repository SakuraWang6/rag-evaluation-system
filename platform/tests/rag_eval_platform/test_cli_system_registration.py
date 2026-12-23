from __future__ import annotations

import json
import sys

import pytest

from rag_eval.cli import main
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import SystemRegistration


@pytest.fixture(params=["0", "1"], ids=["product-off", "product-on"])
def home(request, monkeypatch, tmp_path):
    monkeypatch.setenv("RAG_EVAL_PRODUCT_LAYER_ENABLED", request.param)
    return tmp_path / "home"


@pytest.fixture(
    params=[
        ("lightrag", "custom", "example.adapter:worker"),
        ("demo", "hybrid-rag", "example.adapter:worker"),
        ("demo", "custom", "rag_eval_lightrag_adapter:create_worker_definition"),
        (
            "demo",
            "custom",
            "rag_eval_closed_book_adapter.adapter:create_worker_definition",
        ),
        (
            "rag-anything",
            "rag-anything",
            "rag_eval_rag_anything_adapter.adapter:create_worker_definition",
        ),
    ],
    ids=["system-id", "adapter-id", "package-root", "factory", "all-fields"],
)
def reserved(request):
    return request.param


def test_register_system_requires_product_profile_for_bundled_adapter(home, reserved):
    with pytest.raises(ValueError, match="product profile"):
        main(["--home", str(home), "register-system", *reserved])
    assert not (home / "systems" / f"{reserved[0]}.json").exists()


def test_saved_registration_cannot_bypass_product_profile(home, reserved):
    system_id, adapter_id, factory = reserved
    path = home / "systems" / f"{system_id}.json"
    path.parent.mkdir(parents=True)
    original = json.dumps(
        {
            "system_id": system_id,
            "adapter_id": adapter_id,
            "adapter_factory": factory,
            "python_executable": sys.executable,
        }
    )
    path.write_text(original)
    service = PlatformService(PlatformPaths(home))
    assert service.systems.list() == []
    resolver = service.system_resolver
    with pytest.raises(ValueError, match="product profile"):
        resolver.plan_identity(system_id, expected_adapter_id=adapter_id)
    with pytest.raises(ValueError, match="product profile"):
        resolver.resolve(system_id)
    with pytest.raises(ValueError, match="product profile"):
        SystemRegistration.model_validate_json(original).worker_command()
    assert path.read_text() == original


def test_custom_and_fake_systems_still_resolve_without_product_profiles(home):
    cli = ["--home", str(home)]
    assert (
        main([*cli, "register-system", "demo", "custom", "example.adapter:worker"]) == 0
    )
    assert main([*cli, "register-fake"]) == 0
    service = PlatformService(PlatformPaths(home))
    assert {item.system_id for item in service.systems.list()} == {"demo", "fake-rag"}
    resolver = service.system_resolver
    for system_id, adapter_id, factory in (
        ("demo", "custom", "example.adapter:worker"),
        ("fake-rag", "fake", "rag_eval.adapters.fake:create_worker_definition"),
    ):
        plan = resolver.plan_identity(system_id, expected_adapter_id=adapter_id)
        assert plan.adapter_factory == factory
        assert resolver.resolve(system_id).command.adapter_factory == factory


def test_register_system_preserves_virtual_environment_interpreter_symlink(
    tmp_path,
) -> None:
    worker_python = tmp_path / "worker-venv" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    worker_python.symlink_to(sys.executable)

    assert (
        main(
            [
                "--home",
                str(tmp_path / "home"),
                "register-system",
                "symlinked-worker",
                "fake",
                "rag_eval.adapters.fake:create_worker_definition",
                "--python",
                str(worker_python),
            ]
        )
        == 0
    )

    registration = json.loads(
        (tmp_path / "home" / "systems" / "symlinked-worker.json").read_text()
    )
    assert registration["python_executable"] == str(worker_python.absolute())


def test_register_fake_keeps_the_worker_environment(tmp_path) -> None:
    worker_python = tmp_path / "worker" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    worker_python.symlink_to(sys.executable)
    home = tmp_path / "home"
    assert (
        main(["--home", str(home), "register-fake", "--python", str(worker_python)])
        == 0
    )
    registration = json.loads((home / "systems/fake-rag.json").read_text())
    assert registration["python_executable"] == str(worker_python.absolute())
