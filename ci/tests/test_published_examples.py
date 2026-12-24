"""Public claims must match the checked-in development records."""

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_quick_start_reuses_each_run_revision_and_manifest():
    guide = (ROOT / "platform/docs/QUICK_START.md").read_text()
    demo = guide.split("## 先跑十道开发演示题", 1)[1].split("### 托管开发演示", 1)[0]
    assert "runs[].revision" in demo and "verified_cases" in demo
    assert 'for run in result["runs"]:' in demo
    assert '"verify-suite", run["suite_key"], str(run["revision"])' in demo
    assert '"--digest", run["manifest_digest"]' in demo
    assert '"verify-run", run["run_id"]' in demo
    assert not re.search(r"修订号(?:为)?\s*\d|quick-demo-(?:qasper|tatqa)\s+\d", demo)


def test_synthetic_artifacts_share_the_benchmark_fixtures_and_example_values():
    demo = json.loads((ROOT / "docs/research/demo.json").read_text())
    fixtures = json.loads((ROOT / "benchmarks/measurements.json").read_text())[
        "fixtures"
    ]
    pins = json.loads((ROOT / "demo/fixtures.json").read_text())
    assert {row["revision"] for row in fixtures} == {pins["revision"]}
    assert set(pins["suites"]) == {"quick-demo-qasper", "quick-demo-tatqa"}
    assert pins["suites"] == {row["suite"]: row["manifest"] for row in fixtures}
    assert pins["suites"] == {k: v["manifest_digest"] for k, v in demo.items()}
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
    guide = (ROOT / "docs/research/PUBLIC_DEV.md").read_text()
    status = (ROOT / "docs/research/HOLDOUT.md").read_text()
    for name in ("qasper", "tatqa"):
        row = preview[name]
        assert row["converter"] == "public-docx-projection/6"
        assert row["questions"] == row["projected_questions"] + sum(
            row["exclusions"].values()
        )
        claim = f"{row['questions']:,} 题中保留 {row['projected_questions']} 题"
        for text in (guide, status, (ROOT / "README.md").read_text()):
            assert claim in text
        unit = "篇" if name == "qasper" else "个上下文"
        assert (
            f"| {row['verified_projections']} {unit} | {row['projected_questions']} | "
            f"{sum(row['exclusions'].values()):,} |"
        ) in guide
    coverage = preview["tatqa"]["coverage"]
    assert (
        f"{coverage['paragraph']} 题有段落证据，{coverage['table']} 题有表级证据"
    ) in guide
    assert preview["tatqa_source_candidates"]["confirmed_by_custodian"] == 0
    assert (
        preview["tatqa"]["review_flags"]["unknown_document_family"]
        == preview["tatqa"]["inputs"]
    )
    assert "继续封存" in status and "待登记" in status and "待核对原报告" in status


def test_reported_performance_is_recomputed_from_the_observations():
    readme = (ROOT / "README.md").read_text()
    guide = (ROOT / "benchmarks/README.md").read_text()
    for filename in ("measurements.json", "reproduction.json"):
        output = subprocess.check_output(
            [sys.executable, "benchmarks/report.py", f"benchmarks/{filename}"],
            cwd=ROOT,
            timeout=20,
        )
        result = json.loads(output)
        speedup = result["cold_concurrency_speedup"]
        assert f"{speedup:.3f} 倍" in guide
        assert f"{result['parallel_cache_speedup']:.3f} 倍" in guide
        assert f"{result['resume_s']['median']:.3f} 秒" in guide
        if filename == "measurements.json":
            for name in ("serial_cold", "parallel_cold"):
                median = result["wall_s"][name]["median"]
                assert f"{median:.3f} 秒" in readme
            assert f"{speedup:.3f} 倍" in readme
            for timing in result["wall_s"].values():
                assert (
                    f"| {timing['median']:.3f} | "
                    f"{timing['min']:.3f}–{timing['max']:.3f} |"
                ) in guide
            gateway = json.loads((ROOT / "benchmarks" / filename).read_text())[
                "gateway"
            ]
            for scenario in ("quota", "burst_429", "spike_504"):
                row = gateway[scenario]
                assert (
                    f"| {row['calls']} | {row['retries']} | {row['p99_ms']:.3f} |"
                ) in guide
