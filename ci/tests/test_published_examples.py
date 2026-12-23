"""Public claims must match the checked-in development records."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_synthetic_artifacts_share_the_benchmark_fixtures_and_example_values():
    demo = json.loads((ROOT / "docs/research/demo.json").read_text())
    fixtures = json.loads((ROOT / "benchmarks/measurements.json").read_text())[
        "fixtures"
    ]
    assert {k: v["manifest_digest"] for k, v in demo.items()} == {
        row["suite"]: row["manifest"] for row in fixtures
    }
    guide = (ROOT / "demo/README.md").read_text()
    for name, item in demo.items():
        progress = item["progress"]
        assert progress["visibility"] == "DEV" and progress["status"] == "COMPLETED"
        count = progress["completed"]
        assert count == progress["total"] == 5
        coverage = item["retrieval"]["candidate_evidence_coverage@20"]
        mrr = item["retrieval"]["ranked_complete_evidence_mrr@5"]
        assert coverage["observed"] == mrr["observed"] == count
        answers = item["answers"]
        assert sum(answers.values()) == count
        query = item["mock_usage"]["query"]
        assert query["calls"] == 2 * count
        assert item["mock_usage"]["ingestion"]["calls"] == 1
        assert (
            f"| {name} | {count}/{count} | {coverage['value']:.4f} | {mrr['value']:.4f} | "
            f"{answers.get('correct', 0)} / {answers['incorrect']} / {answers['needs_review']} | "
            f"{query['input_tokens'] + query['output_tokens']} |"
        ) in guide
    example = demo["quick-demo-tatqa"]["example"]
    assert example["case_id"] == "expense-increase" and example["repetition"] == 1
    for stage in ("candidate", "ranked", "context"):
        row = example["stages"][stage]
        assert row["items"] == 3 and row["rank"] == 1
        assert {
            "body_ordinal": 0,
            "row_index": 1,
            "column_index": 1,
            "text_start": 0,
            "text_end": 24,
        } in row["locations"]


def test_public_development_counts_and_pending_holdout_are_distinct():
    preview = json.loads((ROOT / "docs/research/public-dev.json").read_text())
    assert preview["scope"] == "dev_preview_only"
    for name in ("qasper", "tatqa"):
        row = preview[name]
        assert row["questions"] == row["projected_questions"] + sum(
            row["exclusions"].values()
        )
        assert (
            f"{row['questions']:,} 题中保留 {row['projected_questions']} 题"
            in (ROOT / "README.md").read_text()
        )
    assert preview["tatqa_source_candidates"]["confirmed_by_custodian"] == 0
    assert (
        preview["tatqa"]["review_flags"]["unknown_document_family"]
        == preview["tatqa"]["inputs"]
    )
    status = (ROOT / "docs/research/HOLDOUT.md").read_text()
    assert "继续封存" in status and "待登记" in status and "待核对原报告" in status


def test_reported_performance_is_recomputed_from_the_observations():
    readme = (ROOT / "README.md").read_text()
    for filename in ("measurements.json", "reproduction.json"):
        output = subprocess.check_output(
            [sys.executable, "benchmarks/report.py", f"benchmarks/{filename}"],
            cwd=ROOT,
            timeout=20,
        )
        result = json.loads(output)
        speedup = result["cold_concurrency_speedup"]
        assert f"{speedup:.3f} 倍" in (ROOT / "benchmarks/README.md").read_text()
        if filename == "measurements.json":
            for name in ("serial_cold", "parallel_cold"):
                median = result["wall_s"][name]["median"]
                assert f"{median:.3f} 秒" in readme
            assert f"{speedup:.3f} 倍" in readme
