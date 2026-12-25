"""Local custodian commands. Only verified dev members enter the standalone catalog."""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from rag_eval.authoring.storage import AuthoringWorkspaceStore
from rag_eval.datasets._public_batch import publication_lock
from rag_eval.datasets.family_reviews import FamilyReview
from rag_eval.datasets.formal import FormalDatasetReleaseService
from rag_eval.datasets.public_import import PublicSourceMetadata, import_public_dataset
from rag_eval.datasets.suites import (
    BenchmarkSuiteManifest,
    BenchmarkSuiteStore,
    SuiteRequest,
)
from rag_eval.service import PlatformService


def _private_store(root: Path) -> FormalDatasetReleaseService:
    # Raw files can contain both partitions. Keep even their development
    # imports, review workspaces and crosswalks outside the product catalog.
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError("curation storage must be a private directory")
    return FormalDatasetReleaseService(
        authoring_store=AuthoringWorkspaceStore(root / "workspaces"),
        release_root=root / "releases",
    )


def curation_store(service: PlatformService) -> BenchmarkSuiteStore:
    """Open the common private family registry and its isolated Release catalog."""
    curator = _private_store(service.paths.product / "curation")
    return BenchmarkSuiteStore(service, formal=curator)


def _publish_development(
    suite: BenchmarkSuiteManifest,
    curator: FormalDatasetReleaseService,
    development: FormalDatasetReleaseService,
) -> None:
    if suite.split != "dev" or suite.pool_key is not None:
        raise ValueError("only development suites can be published locally")
    with publication_lock(development):
        target = development.releases
        for member in suite.members:
            release = curator.releases.get(member.release_id)
            if release.release_digest != member.release_digest:
                raise ValueError("development Release digest mismatch")
            benchmark = curator.resolve_native_benchmark(member.release_id)
            payload = curator._load_pinned_payload_snapshot(release)
            target.reports.put(
                curator.releases.reports.get(release.validation_report_digest)
            )
            target.put_source_snapshot(release, benchmark.original_docx_path)
            target.put_canonical_snapshot(release, benchmark.canonical_snapshot)
            target.put_payload_snapshots(
                release,
                **{
                    **payload,
                    "cases": tuple(payload["cases"].values()),
                    "gold": tuple(payload["gold"].values()),
                },
            )
            # Workspaces are per document. Never copy the full raw source, the
            # split-wide import ledger or any of its other family members.
            destination = development.authoring_store.workspace(release.dataset_id)
            if not destination.exists():
                with TemporaryDirectory(dir=destination.parent) as temp:
                    workspace = curator.authoring_store.workspace(release.dataset_id)
                    shutil.copytree(workspace, Path(temp) / "dev").rename(destination)
            target.put(release)
            development.resolve_native_benchmark(member.release_id)


def _summary(suite: BenchmarkSuiteManifest) -> dict:
    # Sealed CLI output is safe to hand to the future access-policy service.
    summary = suite.model_dump(
        mode="json",
        include={
            "schema_version",
            "suite_key",
            "revision",
            "domain",
            "split",
            "provenance",
            "source_dataset",
            "synthetic_source",
            "manifest_digest",
            "pool_key",
            "policy_digest",
            "pre_partition",
            "post_partition",
            "exclusion_counts",
            "coverage",
        },
    )
    if suite.split == "dev":
        summary["release_ids"] = [item.release_id for item in suite.members]
    return summary


def _write_private(output: Path, report: object) -> None:
    with os.fdopen(
        os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
        "w",
        encoding="utf-8",
    ) as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)


def _preview(source: bytes, metadata: PublicSourceMetadata, output: Path) -> dict:
    with TemporaryDirectory() as temp:
        store = _private_store(Path(temp))
        result = import_public_dataset(store, source=source, metadata=metadata)
        report = {
            "preview": True,
            "import": result.model_dump(mode="json"),
            "cases_by_release": {
                doc.release_id: [
                    case.model_dump(mode="json")
                    for case in store.resolve_native_benchmark(doc.release_id).cases
                ]
                for doc in result.documents
            },
        }
        _write_private(output, report)
        return {
            "preview": str(output),
            "import_digest": result.digest,
            "exclusion_counts": result.exclusion_counts,
            "documents_needing_review": len({e.source_id for e in result.needs_review}),
        }


def run_dataset_command(service: PlatformService, args: argparse.Namespace) -> object:
    if service.formal_datasets is None:
        raise ValueError("dataset commands require the platform product layer")
    if args.command == "quick-demo":
        from rag_eval.datasets.quick_demo import build_quick_demo, run_quick_demo

        if args.build_only:
            return [
                suite.model_dump(mode="json") for suite in build_quick_demo(service)
            ]
        return run_quick_demo(service)

    if args.command == "suite-conflicts":
        store = curation_store(service)
        records = store.family_conflicts(audit=bool(args.audit_output))
        if args.audit_output:
            _write_private(args.audit_output, records)
            for record in records:
                del record["finding"], record["review"]
        return records

    if args.command == "review-conflict":
        return curation_store(service).review_conflict(
            FamilyReview(
                conflict_digest=args.conflict_digest,
                decision=args.decision,
                reviewer=args.reviewer,
                reason=args.reason,
            )
        )

    if args.command == "verify-suite":
        if args.history_only:
            return curation_store(service).history(
                args.suite_key, args.revision, args.digest
            )
        suite = curation_store(service).verify(
            args.suite_key, args.revision, args.digest
        )
        if suite.split == "dev":
            for member in suite.members:
                bench = service.formal_datasets.resolve_native_benchmark(
                    member.release_id
                )
                if bench.release_digest != member.release_digest:
                    raise ValueError("published development Release digest mismatch")
        return _summary(suite)

    metadata = PublicSourceMetadata.model_validate_json(args.metadata.read_bytes())
    source = args.source.read_bytes()
    if args.review_output is not None:
        return _preview(source, metadata, args.review_output)
    store = curation_store(service)
    curator = store.formal
    result = import_public_dataset(
        curator, source=source, metadata=metadata, review_digest=args.review_digest
    )
    if not result.documents and not args.record_development_contact:
        store.observe_rejected(result)
        raise ValueError(
            f"no admitted documents for import {result.digest}: {result.exclusion_counts}"
        )
    if args.record_development_contact:
        store.record_development_contact(result)
        return {"import_digest": result.digest, "development_contact": True}

    identity = {
        "suite_key": args.suite_key or metadata.dataset,
        "revision": args.revision,
        "domain": metadata.dataset,
    }
    if args.holdout_families is not None:
        requests = store.partition(
            result, **identity, holdout_families=args.holdout_families
        )
    else:
        requests = (SuiteRequest(**identity, split=args.split, imports=(result,)),)
    suites = store.freeze(*requests)
    for suite in suites:
        if suite.split == "dev":
            _publish_development(suite, curator, service.formal_datasets)
    return {
        "import_digest": result.digest,
        "suites": [_summary(suite) for suite in suites],
    }
