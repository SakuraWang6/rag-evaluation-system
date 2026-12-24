"""Formal admission and the imported annotation review boundary (T01)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from rag_eval.authoring.models import AuthoringState
from rag_eval.datasets import projection_policy
from rag_eval.datasets.formal import FormalDatasetError, RuleResult
from rag_eval.datasets.public_release import PublicCase, publish_public_release
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_authoring import mini_docx
from tests.rag_eval_platform.test_formal_release_lineage import (
    _approve,
    _case_id,
    _workflow,
)


def test_projection_profile_cannot_approve_an_authoring_dataset(tmp_path: Path) -> None:
    authoring, dataset, candidate, _, formal, _ = _workflow(tmp_path)
    _approve(authoring, dataset, candidate)
    with pytest.raises(FormalDatasetError, match="formal validation failed"):
        formal.freeze(
            dataset.authoring_dataset_id,
            case_ids=(_case_id(formal, candidate),),
            actor="fixture-reviewer",
            release_version="1",
            quality_profile="public_projection",
        )
    assert formal.releases.list() == []
    # The original authoring profile and its pinned Canonical source still work.
    release = formal.freeze(
        dataset.authoring_dataset_id,
        case_ids=(_case_id(formal, candidate),),
        actor="fixture-reviewer",
        release_version="1",
    )
    assert formal.rebuild(release.release_id).reproducible
    assert (
        formal.resolve_native_benchmark(
            release.release_id
        ).original_docx_path.read_bytes()
        == mini_docx()
    )


@pytest.fixture
def projection(tmp_path: Path):
    import hashlib

    from rag_eval.authoring.canonical import DocxCanonicalizer
    from rag_eval.authoring.ledger import (
        GoldAnswer,
        GoldEvidence,
        GoldPayload,
        MsesClause,
        MsesPath,
    )
    from rag_eval.contracts.canonical import CanonicalObject
    from rag_eval.datasets._public_docx import DocxProjection

    doc = DocxProjection()
    doc.paragraph("/abstract", "The bridge cost $39 in tolls.")
    source = doc.package()
    path = tmp_path / "source.docx"
    path.write_bytes(source)
    canonical = DocxCanonicalizer().canonicalize(
        source_path=path,
        output_root=tmp_path,
        source_sha256=hashlib.sha256(source).hexdigest(),
        configuration_digest="a" * 64,
    )
    objects = [
        CanonicalObject.model_validate_json(line)
        for line in canonical.contract_objects_path.read_bytes().splitlines()
    ]
    obj = next(o for o in objects if o.gold_evidence_eligible)
    case = PublicCase(
        case_id="c1",
        question="What did the bridge cost?",
        gold=GoldPayload(
            answer=GoldAnswer(kind="text", canonical="$39"),
            evidence=(
                GoldEvidence(
                    evidence_id="a", canonical_object_id=obj.object_id, role="required"
                ),
            ),
            mses_paths=(
                MsesPath(
                    path_id="p",
                    clauses=(MsesClause(clause_id="c", alternatives=("a",)),),
                ),
            ),
        ),
    )

    def publish(formal, *, reviewer="fixture-curator", payload=source, item=case):
        return publish_public_release(
            formal,
            source=payload,
            canonical=canonical,
            cases=(item,),
            dataset_name="qasper",
            source_id="abc",
            display_name="doc1",
            release_version="1",
            reviewer=reviewer,
        )

    return publish, source, case


def test_catalog_and_rebuild_read_public_evidence_without_loading_the_importer(
    tmp_path: Path, projection
) -> None:
    publish, _, _ = projection
    service = PlatformService(PlatformPaths(tmp_path / "home")).formal_datasets
    release = publish(service)
    inspect = """
import sys
from pathlib import Path
from rag_eval.authoring.storage import AuthoringWorkspaceStore
from rag_eval.datasets.formal import FormalDatasetReleaseService

service = FormalDatasetReleaseService(
    authoring_store=AuthoringWorkspaceStore(Path(sys.argv[1])),
    release_root=Path(sys.argv[2]),
)
service.native_benchmark_catalog_readiness(sys.argv[3])
assert service.rebuild(sys.argv[3]).reproducible
assert "rag_eval.datasets.public_release" not in sys.modules
"""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            inspect,
            service.authoring_store.root,
            service.releases.root,
            release.release_id,
        ],
        check=True,
    )


def test_standalone_development_copy_refuses_a_retired_projection(
    tmp_path, projection, monkeypatch
):
    publish, _, _ = projection
    home = PlatformPaths(tmp_path / "development")
    formal = PlatformService(home).formal_datasets
    with monkeypatch.context() as previous:
        previous.setattr(projection_policy, "PUBLIC_PROJECTION_VERSION", "1")
        retired = publish(formal)
        formal.native_benchmark_catalog_readiness(retired.release_id)

    # A development catalog has Release sidecars but no private import ledger.
    reopened = PlatformService(home).formal_datasets
    assert not (reopened.releases.root / "public-imports").exists()
    for resolve in (
        reopened.native_benchmark_catalog_readiness,
        reopened.resolve_native_benchmark,
    ):
        with pytest.raises(FormalDatasetError, match="review and reimport"):
            resolve(retired.release_id)
    assert reopened.releases.get(retired.release_id) == retired
    assert reopened.lineage(retired.release_id).origins == retired.origins


def test_public_projection_replays_without_fabricating_authoring_assessments(
    tmp_path: Path, projection
) -> None:
    publish, source, case = projection
    formal = PlatformService(PlatformPaths(tmp_path / "a")).formal_datasets
    with pytest.raises(FormalDatasetError, match="independent"):
        publish(formal, reviewer=" ")
    with pytest.raises(FormalDatasetError, match="DOCX"):
        publish(formal, payload=source + b"mutated")
    assert formal.releases.list() == []
    assert formal.authoring_store.list() == []
    release = publish(formal)
    assert release == publish(formal)
    assert release.origins[0].generator_version == "public-docx-projection/6"
    formal.native_benchmark_catalog_readiness(release.release_id)
    fresh = PlatformService(PlatformPaths(tmp_path / "b")).formal_datasets
    assert publish(fresh).release_digest == release.release_digest
    assert formal.rebuild(release.release_id).reproducible
    dataset = formal.authoring_store.get(release.dataset_id)
    assert dataset.state == AuthoringState.FORMAL_RELEASED
    reviews = formal.ledger.list_reviews(release.dataset_id)
    assert len(reviews) == 2
    assert all(
        r.reviewer_identity == "fixture-curator" and r.quality_decision is None
        for r in reviews
    )

    # A stale attestation fails validation even if the other review still matches.
    review_path = (
        formal.authoring_store.workspace(release.dataset_id)
        / "ledger/reviews"
        / f"{reviews[0].review_id}.json"
    )
    contents = json.loads(review_path.read_bytes())
    contents["comments"] = "0" * 64
    review_path.write_text(json.dumps(contents), encoding="utf-8")
    rebuilt = formal.rebuild(release.release_id)
    assert not rebuilt.reproducible
    report = formal.releases.reports.get(rebuilt.validation_report_digest)
    assert any(
        f.rule_id == "case_gold.semantic_admission" and f.result == RuleResult.FAIL
        for f in report.findings
    )
    # Native resolution is bound to the frozen sidecar, never the editable ledger.
    assert (
        formal.resolve_native_benchmark(release.release_id).cases[0].question
        == case.question
    )
