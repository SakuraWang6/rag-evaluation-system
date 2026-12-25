"""Compare the two verified synthetic Artifacts with their Java usage ledger."""

import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/research/demo.json"
SQL = """
SELECT r.run_id, r.artifact_digest, u.phase, u.route, count(*),
       sum(u.input_tokens), sum(coalesce(u.output_tokens, 0)),
       bool_and(u.outcome='SUCCESS' AND NOT u.cache_hit AND u.input_tokens IS NOT NULL
               AND u.provider='mock' AND u.model_revision='r1'
               AND (u.route='/v1/embeddings' AND u.model='test-embed'
                    OR u.route='/v1/chat/completions' AND u.model='test-chat'
                    AND u.output_tokens IS NOT NULL))
FROM eval_runs r JOIN eval_jobs j USING(job_id)
JOIN job_admissions a USING(admission_id)
JOIN llm_usage_ledger u ON u.job_id=j.job_id AND u.run_id=r.run_id
WHERE j.grant_id IS NULL AND a.owner_id='demo-synthetic' AND a.expected->>'split'='dev'
  AND j.status='COMPLETED' AND r.record_state='completed' AND r.verified_at IS NOT NULL
GROUP BY r.run_id, r.artifact_digest, u.phase, u.route
"""


def compose(*args, source=None):
    return subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", *args],
        cwd=ROOT,
        input=source,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
        timeout=90,
    ).stdout


def combine(artifacts, ledger):
    seen = set()
    for row in ledger.splitlines():
        run, digest, phase, route, calls, inputs, outputs, valid = row.split("|")
        item = artifacts[run]
        if (
            digest != item["artifact_digest"]
            or valid != "t"
            or (run, phase, route) in seen
        ):
            raise ValueError("unverified ledger row")
        seen.add((run, phase, route))
        entry = item.setdefault("mock_usage", {}).setdefault(
            phase, {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        )
        if phase == "query" and int(calls) != 5:
            raise ValueError("missing query billing")
        if phase == "ingestion" and int(calls) != 1:
            raise ValueError("unexpected ingestion billing")
        entry["calls"] += int(calls)
        entry["input_tokens"] += int(inputs)
        entry["output_tokens"] += int(outputs)
    expected = {
        (run, phase, route)
        for run in artifacts
        for phase, route in (
            ("ingestion", "/v1/embeddings"),
            ("query", "/v1/embeddings"),
            ("query", "/v1/chat/completions"),
        )
    }
    if (
        len({entry["suite"] for entry in artifacts.values()}) != 2
        or len(artifacts) != 2
        or seen != expected
    ):
        raise ValueError("incomplete synthetic demo ledger")
    # Omit run-specific identifiers only after matching the full Artifact digests.
    return {
        item["suite"]: {
            k: v for k, v in item.items() if k not in {"artifact_digest", "suite"}
        }
        for item in artifacts.values()
    }


def collect():
    artifacts = json.loads(
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "python",
            "demo",
            "-",
            source=Path(__file__).with_name("read_artifacts.py").read_text(),
        )
    )
    ledger = compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-X",
        "-U",
        "rag_eval",
        "-Atc",
        SQL,
    )
    return combine(artifacts, ledger)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare with the published synthetic example",
    )
    args = parser.parse_args()
    report = collect()
    if args.check:
        if report != json.loads(EXAMPLE.read_text()):
            raise SystemExit(
                "Synthetic example changed. Inspect demo/summary.py output before publishing."
            )
        print("PASS · verified demo progress, evidence, metrics and ledger")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
