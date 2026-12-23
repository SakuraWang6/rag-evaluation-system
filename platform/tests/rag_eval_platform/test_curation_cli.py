"""The standalone catalog must receive only isolated, admitted development data."""

from __future__ import annotations

import hashlib
import json
from importlib.resources import files
from pathlib import Path

import pytest

from rag_eval.cli import main
from rag_eval.datasets.curation import curation_store
from rag_eval.datasets.formal import FormalDatasetError
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


def _papers(
    tmp_path: Path, *, split: str = "train", annotated: bool = True
) -> list[str]:
    data = {}
    for subject in ("Ice floes", "Garden walls"):
        sentence = f"{subject} were studied."
        data[subject] = {
            "title": f"Studying {subject}",
            "abstract": sentence,
            "qas": [
                {
                    "question_id": "topic",
                    "question": "What was studied?",
                    "answers": [
                        {
                            "answer": {
                                "extractive_spans": [subject],
                                "evidence": [sentence],
                            }
                        }
                    ],
                },
                {"question_id": "review", "question": "How many?", "answers": []},
            ],
        }
    source = tmp_path / "source.json"
    source.write_bytes(json.dumps(data).encode())
    metadata = tmp_path / "metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "dataset": "qasper",
                "revision": "s1",
                "license": "Synthetic",
                "synthetic": True,
                "distribution_terms": "Test fixtures",
                "source_split": split,
                "annotations_available": annotated,
                "reviewer": "test-custodian",
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        )
    )
    return [
        "import-public",
        str(source),
        "--metadata",
        str(metadata),
        "--suite-key",
        "papers",
    ]


def test_partition_cli_keeps_holdout_out_of_development_catalog(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = ["--home", str(tmp_path / "home")]
    args = base + _papers(tmp_path)
    preview = tmp_path / "review.json"
    assert main([*args, "--review-output", str(preview)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    report = json.loads(preview.read_bytes())
    assert report["import"]["digest"] == receipt["import_digest"]
    assert report["import"]["exclusion_counts"] == {"missing_gold": 2}
    assert all(doc["mapping"] for doc in report["import"]["documents"])
    assert len(report["cases_by_release"]) == 2
    assert preview.stat().st_mode & 0o077 == 0
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    assert service.formal_datasets.releases.list() == []
    assert not (service.paths.product / "curation").exists()

    partition = [*args, "--holdout-families", "1", "--review-digest"]
    assert main([*partition, "0" * 64]) == 2
    assert "review digest mismatch" in capsys.readouterr().err
    store = curation_store(service)
    with pytest.raises(ValueError, match="not found"):
        store.verify("papers-dev", 1)
    assert service.formal_datasets.releases.list() == []
    assert main([*partition, receipt["import_digest"]]) == 0
    output = capsys.readouterr().out
    dev, sealed = json.loads(output)["suites"]
    assert dev["post_partition"] == {"documents": 1, "cases": 1}
    assert sealed["pre_partition"] == {"documents": 2, "cases": 4}
    assert sealed["provenance"] == "internal_holdout"
    assert sealed["source_dataset"] == dev["source_dataset"] == "qasper"
    assert sealed["synthetic_source"] is dev["synthetic_source"] is True
    assert sealed["policy_digest"] and sealed["pool_key"]
    assert (
        not {"members", "exclusions", "release_ids", "candidate_release_ids"}
        & sealed.keys()
    )
    private = store.verify(
        "papers-internal-holdout", 1, sealed["manifest_digest"]
    ).members[0]
    assert private.release_id not in output and private.source_id not in output
    with pytest.raises(FormalDatasetError):
        service.formal_datasets.resolve_native_benchmark(private.release_id)
    assert len(service.authoring.store.list()) == 1
    (public,) = service.formal_datasets.releases.list()
    assert dev["release_ids"] == [public.release_id]
    assert service.formal_datasets.rebuild(public.release_id).reproducible
    for path in service.paths.product.rglob("*"):
        if path.is_file() and not path.is_relative_to(store.path.parent):
            assert private.source_id.encode() not in path.read_bytes()

    for summary in (dev, sealed):
        verify = [*base, "verify-suite", summary["suite_key"], "1", "--digest"]
        assert main([*verify, summary["manifest_digest"]]) == 0
        assert json.loads(capsys.readouterr().out) == summary
        assert main([*verify, "0" * 64]) == 2
        assert "digest" in capsys.readouterr().err
    # Re-importing the same source into an unpartitioned development suite
    # cannot expose the held-out sibling through the standalone CLI.
    assert main(args) == 2
    assert "family" in capsys.readouterr().err
    assert service.formal_datasets.releases.list() == [public]
    service.formal_datasets.releases.source_snapshot(public.release_id).write_bytes(
        b"bad"
    )
    assert main([*base, "verify-suite", "papers-dev", "1"]) == 2
    assert "digest" in capsys.readouterr().err


def test_cli_refuses_unlabeled_and_mutated_sources(tmp_path: Path, capsys) -> None:
    base = ["--home", str(tmp_path / "home")]
    args = [
        *base,
        *_papers(tmp_path, split="test", annotated=False),
        "--split",
        "sealed_test",
    ]
    assert main(args) == 2
    assert "missing_gold" in capsys.readouterr().err
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    store = curation_store(service)
    assert not store.formal.releases.list()
    assert not service.formal_datasets.releases.list()
    (tmp_path / "source.json").write_bytes(b"{}")
    assert main(args) == 2
    assert "checksum mismatch" in capsys.readouterr().err
    with pytest.raises(ValueError, match="not found"):
        store.verify("papers", 1)


def test_cli_registers_contact_without_publishing_a_suite(
    tmp_path: Path, capsys
) -> None:
    base = ["--home", str(tmp_path / "home")]
    # Even a source that had no usable labels at the time of exposure
    # must block holding out the same material after labels are supplied.
    assert (
        main(
            [*base, *_papers(tmp_path, annotated=False), "--record-development-contact"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["development_contact"]
    args = [*base, *_papers(tmp_path)]
    assert main([*args, "--split", "sealed_test"]) == 2
    assert "development contact" in capsys.readouterr().err
    service = PlatformService(PlatformPaths(tmp_path / "home"))
    assert not service.formal_datasets.releases.list()
    assert main(args) == 0
    assert len(service.formal_datasets.releases.list()) == 2


def test_financial_preview_quarantines_context_until_provenance_is_reviewed(
    tmp_path: Path, capsys
) -> None:
    home = tmp_path / "home"
    source = tmp_path / "finance.json"
    meta = tmp_path / "tatqa-metadata.json"
    review = tmp_path / "private-review.json"
    args = ["--home", str(home), "import-public", str(source), "--metadata", str(meta)]
    raw = (
        files("rag_eval").joinpath("resources", "quick-demo", "tatqa.json").read_bytes()
    )
    records = json.loads(raw)
    original_report = records[0].pop("report_id")

    def pin():
        source.write_bytes(json.dumps(records).encode())
        meta.write_text(
            json.dumps(
                {
                    "dataset": "tatqa",
                    "revision": "finance-s1",
                    "license": "Synthetic",
                    "synthetic": True,
                    "distribution_terms": "Test fixtures",
                    "source_split": "train",
                    "annotations_available": True,
                    "reviewer": "test-custodian",
                    "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                }
            )
        )

    pin()
    assert main([*args, "--review-output", str(review)]) == 0
    assert json.loads(capsys.readouterr().out)["documents_needing_review"] == 1
    assert (
        json.loads(review.read_bytes())["import"]["needs_review"][0]["reason"]
        == "unknown_document_family"
    )
    assert main([*args, "--split", "sealed_test"]) == 2
    assert "unknown_document_family" in capsys.readouterr().err
    service = PlatformService(PlatformPaths(home))
    assert not service.formal_datasets.releases.list()
    records[0]["report_id"] = original_report
    pin()
    assert main([*args, "--split", "sealed_test"]) == 0
    (sealed,) = json.loads(capsys.readouterr().out)["suites"]
    assert (
        sealed["provenance"] == "internal_holdout"
        and sealed["post_partition"]["cases"] == 5
    )
    assert not service.formal_datasets.releases.list()
