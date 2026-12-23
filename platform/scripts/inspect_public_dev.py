"""Rehearse only pinned public dev projections. No suite publication or model calls."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tarfile
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from rag_eval.contracts.canonical import CanonicalObjectType
from rag_eval.datasets.curation import _private_store
from rag_eval.datasets.public_import import (
    PublicSourceMetadata,
    import_public_dataset,
    verify_public_import,
)

PINS = {
    "qasper-train-dev-v0.3.tgz": "a28fdf966db827bcee3d873107d6b6669864fb7ca8fbf73a192f5e39191bdb5a",
    "qasper-dev-v0.3.json": "2ae7ee62a65b1c4225791c70de80c2aad4e8998cf1fd4f09a53103db4f21af93",
    "tatqa_dataset_dev.json": "8da095a819af6db3c14877c6df2d4d29960e41d1a63dd1fa853507bd2a616af5",
    "tatdqa_dataset_dev.json": "07395642f317754ed22bd8330525af7c1e15b7189efdf046cd0a257fc3178fcb",
}
REVISIONS = {
    "qasper": "v0.3",
    "tatqa": "870accc41953dcde885aabeb963d94aabdc0fbc3",
    "tatdqa": "bc46208b22f0bfe47152c98fd0938d238ce868c2",
}


def pinned(name: str, payload: bytes) -> bytes:
    if hashlib.sha256(payload).hexdigest() != PINS[name]:
        raise ValueError(f"development source mismatch: {name}")
    return payload


def read_sources(directory: Path) -> tuple[bytes, bytes, bytes]:
    def load(name: str) -> bytes:
        return pinned(name, (directory / name).read_bytes())

    with tarfile.open(
        fileobj=io.BytesIO(load("qasper-train-dev-v0.3.tgz")), mode="r:gz"
    ) as archive:
        name = "qasper-dev-v0.3.json"
        member = archive.extractfile(name)
        if member is None:
            raise ValueError("QASPER dev file missing")
        paper = pinned(name, member.read())
    return paper, load("tatqa_dataset_dev.json"), load("tatdqa_dataset_dev.json")


def signature(context: dict) -> tuple[str, ...]:
    # Question order and UIDs differ across these releases. Require every question
    # and every typed answer/derivation to agree, including duplicate multiplicities.
    fields = ("question", "answer", "answer_type", "scale", "derivation")
    return tuple(
        sorted(
            json.dumps([q[k] for k in fields], sort_keys=True)
            for q in context["questions"]
        )
    )


def candidates(finance: list[dict], pages: list[dict]) -> list[dict]:
    """Suggest review pairs only. Do not assert a report ID or modify either input."""
    source_groups = defaultdict(list)
    for page in pages:
        source_groups[signature(page)].append(page["doc"])
    groups = Counter(map(signature, finance))
    links = []
    for context in finance:
        key = signature(context)
        options = source_groups.get(key, ())
        row = {"table_uid": context["table"]["uid"], "status": "unresolved"}
        if (
            len(key) == 6
            and groups[key] == 1
            and len(options) == 1
            and options[0].get("source")
        ):
            row.update(
                status="candidate",
                reference_doc=options[0]["uid"],
                source_file=options[0]["source"],
                page=options[0]["page"],
            )
        links.append(row)
    return links


def crosswalk(finance: list[dict], pages: list[dict], output: Path | None) -> dict:
    links = candidates(finance, pages)
    files = Counter(r["source_file"] for r in links if r["status"] == "candidate")
    payload = json.dumps(
        {"scope": "dev_review_only", "pins": PINS, "links": links},
        sort_keys=True,
        indent=2,
    ).encode()
    if output:
        with os.fdopen(
            os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as target:
            target.write(payload)
    return {
        "link_digest": hashlib.sha256(payload).hexdigest(),
        "reference_contexts": len(pages),
        "unique_full_matches": sum(files.values()),
        "unresolved": len(finance) - sum(files.values()),
        "candidate_files": len(files),
        "files_with_multiple_contexts": sum(n > 1 for n in files.values()),
        "confirmed_by_custodian": 0,
    }


def project(dataset: str, data: bytes) -> dict:
    metadata = PublicSourceMetadata(
        dataset=dataset,
        revision=REVISIONS[dataset],
        source_sha256=hashlib.sha256(data).hexdigest(),
        license="CC BY 4.0 (dataset)",
        distribution_terms="Local development preview only. Do not redistribute article or report content.",
        source_split="dev",
        annotations_available=True,
        synthetic=False,
        reviewer="automated-dev-preview-only",
    )
    with TemporaryDirectory() as root:
        service = _private_store(Path(root))
        print(f"Projecting {dataset} dev", file=sys.stderr, flush=True)
        result = import_public_dataset(service, source=data, metadata=metadata)
        print(
            f"Verifying {len(result.documents)} {dataset} projections",
            file=sys.stderr,
            flush=True,
        )
        checked = verify_public_import(service, result.digest)
        coverage: Counter[str] = Counter()
        for doc in checked.documents:
            for case in service.resolve_native_benchmark(doc.release_id).cases:
                types = {e.canonical_object_type for e in case.gold.evidence}
                coverage["paragraph"] += CanonicalObjectType.PARAGRAPH in types
                coverage["table"] += CanonicalObjectType.TABLE in types
                coverage["logical_cell"] += CanonicalObjectType.LOGICAL_CELL in types
                coverage["negative_scope"] += bool(case.gold.negative_scope_object_ids)
        return {
            "inputs": checked.document_count,
            "questions": checked.case_count,
            "verified_projections": len(checked.documents),
            "projected_questions": sum(d.case_count for d in checked.documents),
            "exclusions": checked.exclusion_counts,
            "review_flags": dict(Counter(e.reason for e in checked.needs_review)),
            "coverage": dict(coverage),
            "import_digest": checked.digest,
            "converter": checked.converter,
        }


def main(directory: Path, links: Path | None) -> None:
    paper, finance, reference = read_sources(directory)
    print(
        json.dumps(
            {
                "scope": "dev_preview_only",
                "pins": PINS,
                "versions": REVISIONS,
                "tatqa_source_candidates": crosswalk(
                    json.loads(finance), json.loads(reference), links
                ),
                "tatqa": project("tatqa", finance),
                "qasper": project("qasper", paper),
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--review-links", type=Path, help="new private file for a custodian's review"
    )
    args = parser.parse_args()
    main(args.directory, args.review_links)
