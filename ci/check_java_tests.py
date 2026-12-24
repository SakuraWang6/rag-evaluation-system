"""Check the JUnit reports produced by the required clean Maven test run."""

from pathlib import Path
from xml.etree import ElementTree

MODULE = Path("control-plane")
IT_CLASS = "io.rageval.controlplane.StudyCancellationIT"
IT_METHOD = "concurrentSweepsKeepEachStudyCursorContiguous"


def expected_suites() -> set[str]:
    sources = MODULE / "src/test/java"
    suites = {
        ".".join(path.relative_to(sources).with_suffix("").parts)
        for path in sources.rglob("*Test.java")
    }
    if not suites:
        raise SystemExit("No Java tests found")
    return suites | {IT_CLASS}


def validate_suite(
    suite: ElementTree.Element, cases: list[ElementTree.Element]
) -> None:
    name = suite.attrib["name"]
    if not cases or len(cases) != int(suite.attrib["tests"]):
        raise SystemExit(f"Empty or incomplete Surefire report for {name}")
    if any(int(suite.attrib[key]) for key in ("errors", "failures", "skipped")):
        raise SystemExit(f"Skipped or unsuccessful tests in {name}")
    if any(
        child.tag in {"skipped", "error", "failure"} for case in cases for child in case
    ):
        raise SystemExit(f"Skipped or unsuccessful tests in {name}")
    if name == IT_CLASS and IT_METHOD not in {case.get("name") for case in cases}:
        raise SystemExit(f"Missing {IT_CLASS}#{IT_METHOD}")


def main() -> None:
    reports = MODULE / "target/surefire-reports"
    missing = expected_suites()
    total = 0
    for report in sorted(reports.glob("TEST-*.xml")):
        suite = ElementTree.parse(report).getroot()
        name = suite.attrib["name"]
        cases = suite.findall("testcase")
        validate_suite(suite, cases)
        missing.discard(name)
        print(f"- {name}: {len(cases)}")
        total += len(cases)
    print(f"\n{total} tests")
    if missing:
        raise SystemExit(f"Missing Surefire reports for {', '.join(sorted(missing))}")


if __name__ == "__main__":
    main()
