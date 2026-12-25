from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/required.yml").read_text())
JOBS = WORKFLOW["jobs"]


def run_required(**results: str) -> int:
    summary = JOBS["required"]
    assert summary["if"] == "always()"
    (step,) = summary["steps"]
    statuses = {
        "${{ needs." + name + ".result }}": results.get(name, "success")
        for name in summary["needs"]
    }
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        env={key: statuses[value] for key, value in step["env"].items()},
        check=False,
    ).returncode


def test_required_runs_java_21_with_the_shared_protocol_and_rejects_failure() -> None:
    assert run_required() == 0
    assert run_required(**{"control-plane": "failure"}) != 0
    steps = JOBS["control-plane"]["steps"]
    assert any(
        step.get("uses", "").startswith("actions/setup-java@")
        and str(step["with"]["java-version"]) == "21"
        for step in steps
    )
    command = next(step["run"] for step in steps if "./mvnw " in step.get("run", ""))
    assert "clean test" in command
    assert "*Test" in command
    assert (
        "StudyCancellationIT#concurrentSweepsKeepEachStudyCursorContiguous" in command
    )


def test_webui_builds_both_modes_independently_of_java() -> None:
    steps = JOBS["webui"]["steps"]
    commands = [step.get("run") for step in steps]
    assert "npm run build" in commands
    assert "npm run build:managed" in commands
    for name in ("webui", "worker-smoke"):
        assert "control-plane" not in JOBS[name].get("needs", [])
    assert not any(step.get("continue-on-error") for step in steps)


@pytest.mark.parametrize("status", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("name", ["control-plane", "webui", "worker-smoke"])
def test_required_rejects_missing_or_failed_signals(name: str, status: str) -> None:
    assert run_required(**{name: status}) != 0


def verify_report(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "ci/check_java_tests.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def java_reports(tmp_path: Path) -> Path:
    module = tmp_path / "control-plane"
    tests = module / "src/test/java/io/rageval/controlplane"
    tests.mkdir(parents=True)
    reports = module / "target/surefire-reports"
    reports.mkdir(parents=True)
    for suite, case in [
        ("ExampleTest", "checksPermit"),
        ("StudyCancellationIT", "concurrentSweepsKeepEachStudyCursorContiguous"),
    ]:
        (tests / f"{suite}.java").touch()
        name = f"io.rageval.controlplane.{suite}"
        (reports / f"TEST-{name}.xml").write_text(
            f'<testsuite name="{name}" tests="1" skipped="0" errors="0" failures="0">'
            f'<testcase name="{case}" classname="{name}"/></testsuite>'
        )
    return reports


def test_workflow_reports_actual_test_counts(
    java_reports: Path, tmp_path: Path
) -> None:
    result = verify_report(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "ExampleTest" in result.stdout
    assert "StudyCancellationIT" in result.stdout
    assert "2 tests" in result.stdout
    assert any(
        "python ci/check_java_tests.py" in step.get("run", "")
        for step in JOBS["control-plane"]["steps"]
    )


@pytest.mark.parametrize("missing", ["ExampleTest", "StudyCancellationIT"])
def test_omitted_suites_fail_the_gate(
    java_reports: Path, tmp_path: Path, missing: str
) -> None:
    next(java_reports.glob(f"*.{missing}.xml")).unlink()
    result = verify_report(tmp_path)
    assert result.returncode != 0
    assert missing in result.stderr


def test_selecting_the_wrong_integration_case_fails_the_gate(
    java_reports: Path, tmp_path: Path
) -> None:
    report = next(java_reports.glob("*.StudyCancellationIT.xml"))
    report.write_text(report.read_text().replace("concurrentSweeps", "other"))
    result = verify_report(tmp_path)
    assert result.returncode != 0
    assert "concurrentSweepsKeepEachStudyCursorContiguous" in result.stderr


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('tests="1"', 'tests="0"'),
        ('skipped="0"', 'skipped="1"'),
        ('failures="0"', 'failures="1"'),
        ('errors="0"', 'errors="1"'),
        ("/>", "><skipped/></testcase>"),
    ],
)
def test_empty_skipped_or_failing_suites_cannot_pass(
    java_reports: Path, tmp_path: Path, before: str, after: str
) -> None:
    report = next(java_reports.glob("*.ExampleTest.xml"))
    report.write_text(report.read_text().replace(before, after))
    result = verify_report(tmp_path)
    assert result.returncode != 0
    assert "ExampleTest" in result.stderr


def test_changed_protocol_must_match_compiled_resources(tmp_path: Path) -> None:
    module = tmp_path / "control-plane"
    source = tmp_path / "platform/src/rag_eval/managed/protocols.json"
    target = module / "target/classes/protocols.json"
    source.parent.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    source.write_bytes(b"current")
    target.write_bytes(b"old")
    commands = [
        step["run"]
        for step in JOBS["control-plane"]["steps"]
        if "protocols.json" in step.get("run", "")
    ]
    assert len(commands) == 1

    def compare() -> int:
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", commands[0]], cwd=tmp_path, check=False
        ).returncode

    assert compare() != 0
    target.write_bytes(source.read_bytes())
    assert compare() == 0
