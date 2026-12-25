import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRY = "scripts/build-adapters"
PUBLISHED = ("lightrag", "rag-anything")


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "docker.log"
    command = tmp_path / "docker"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        'with open(os.environ["BUILDS"], "a") as stream:\n'
        "    print(json.dumps(sys.argv[1:]), file=stream)\n"
    )
    command.chmod(0o755)
    monkeypatch.setenv("BUILDS", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return log


def test_build_context_is_independent_of_working_directory(docker: Path) -> None:
    for cwd in (ROOT, ROOT.parent):
        subprocess.run([ROOT / ENTRY, "--tag", "test-build"], cwd=cwd, check=True)
    commands = [json.loads(line) for line in docker.read_text().splitlines()]
    assert commands[:2] == commands[2:]
    for worker, args in zip(PUBLISHED, commands[:2], strict=True):
        assert args[0] == "build"
        assert args[-1] == str(ROOT)
        assert args[args.index("--file") + 1] == str(
            ROOT / "adapters" / worker / "Dockerfile"
        )
        assert args[args.index("--tag") + 1] == f"rag-eval-adapter-{worker}:test-build"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    tree = tmp_path / "isolated checkout"
    (tree / ENTRY).parent.mkdir(parents=True)
    shutil.copy2(ROOT / ENTRY, tree / ENTRY)
    shutil.copy2(ROOT / ".dockerignore", tree)
    for package in ("platform", "adapters/lightrag", "adapters/rag-anything"):
        for path in (ROOT / package).iterdir():
            target = tree / package / path.name
            if path.name == "src":
                shutil.copytree(
                    path, target, ignore=shutil.ignore_patterns("__pycache__")
                )
            if path.name in {
                "README.md",
                "pyproject.toml",
                "requirements-worker.txt",
                "Dockerfile",
            }:
                target.parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(path, target)
    return tree


@pytest.mark.parametrize(
    "missing",
    [
        "platform/src/rag_eval/worker/main.py",
        "adapters/lightrag/requirements-worker.txt",
        "adapters/rag-anything/src/rag_eval_rag_anything_adapter/adapter.py",
        ".dockerignore",
    ],
)
def test_incomplete_inputs_fail_before_any_build(
    checkout: Path, docker: Path, missing: str
) -> None:
    (checkout / missing).unlink()
    failed = subprocess.run(
        [checkout / ENTRY], text=True, capture_output=True, check=False
    )
    assert failed.returncode != 0
    assert missing in failed.stderr
    assert not docker.exists()


def test_preflight_lists_both_images_and_needs_no_docker(
    checkout: Path, docker: Path
) -> None:
    result = subprocess.run(
        [checkout / ENTRY, "--check"], text=True, capture_output=True, check=True
    )
    assert not docker.exists()
    assert str(checkout) in result.stdout
    for worker in PUBLISHED:
        assert f"rag-eval-adapter-{worker}:0.1.0" in result.stdout
