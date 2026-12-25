"""Replay reviewed external annotations through the formal Release publisher."""

from __future__ import annotations

import hashlib
import itertools
import shutil
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.authoring.canonical import CanonicalizationResult
from rag_eval.authoring.ledger import (
    AuthoringLedger,
    AuthoringOrigin,
    CaseDraft,
    CaseRevision,
    GoldPayload,
    OriginKind,
    ReviewDecision,
    TargetKind,
    TrustLevel,
)
from rag_eval.authoring.models import AuthoringDataset, AuthoringState, SourceManifest
from rag_eval.authoring.quality import canonical_digest
from rag_eval.authoring.storage import (
    WORKSPACE_DIRECTORIES,
    AuthoringWorkspaceStore,
    inspect_docx_package,
)
from rag_eval.contracts.canonical import CanonicalDocumentManifest
from rag_eval.datasets import projection_policy
from rag_eval.datasets.formal import (
    DatasetRelease,
    FormalDatasetError,
    FormalDatasetReleaseService,
)
from rag_eval.storage.atomic import atomic_write_bytes, atomic_write_json

# Imported source records have no authoring event time. The normalization epoch
# is part of the replay format. DatasetRelease.created_at records publication.
_EPOCH = datetime(1980, 1, 1, tzinfo=UTC)


class PublicCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    question: str = Field(min_length=1)
    gold: GoldPayload
    language: str = Field(default="en", min_length=1)


def projection_dataset_id(
    dataset: str, conversion_digest: str, cases: tuple[PublicCase, ...]
) -> str:
    """Any change to a reviewed question, answer or evidence starts a new lineage."""
    digest = canonical_digest(
        [conversion_digest, [case.model_dump(mode="json") for case in cases]]
    )
    return f"{dataset}-{digest[:24]}"


def _replay_case(
    ledger: AuthoringLedger,
    dataset: AuthoringDataset,
    origin: AuthoringOrigin,
    case: PublicCase,
    reviewer: str,
) -> None:
    draft = CaseDraft(
        case_id=case.case_id,
        target_id=f"target-{case.case_id}",
        question=case.question,
        language=case.language,
        source_digest=dataset.source.sha256,
        canonical_contract_digest=dataset.canonical_contract_digest,
        source_object_ids=tuple(
            dict.fromkeys(e.canonical_object_id for e in case.gold.evidence)
        ),
        origin=origin,
    )
    reason = "project external annotation onto Canonical source coordinates"
    ledger.create_case(dataset, draft=draft, actor=projection_policy.IMPORTER, reason=reason)
    proposed = ledger.propose_case(
        dataset, case_id=case.case_id, actor=projection_policy.IMPORTER, reason=reason
    )
    gold_id = f"gold-{case.case_id}"
    ledger.create_gold(
        dataset,
        gold_id=gold_id,
        case_revision=proposed,
        payload=case.gold,
        origin=origin,
        actor=projection_policy.IMPORTER,
        reason=reason,
    )
    gold = ledger.propose_gold(dataset, gold_id=gold_id, actor=projection_policy.IMPORTER, reason=reason)
    binding = projection_policy.attestation(draft, case.gold, reviewer)
    for kind, revision_id in (
        (TargetKind.CASE, proposed.case_revision_id),
        (TargetKind.GOLD, gold.gold_revision_id),
    ):
        ledger.record_review(
            dataset.authoring_dataset_id,
            target_kind=kind,
            reviewed_revision_id=revision_id,
            reviewer=reviewer,
            decision=ReviewDecision.APPROVE,
            comments=binding,
        )
        reviewed = ledger.mark_reviewed(
            dataset,
            target_kind=kind,
            revision_id=revision_id,
            actor=projection_policy.IMPORTER,
            reason=binding,
        )
        ledger.approve(
            dataset,
            target_kind=kind,
            approver=reviewer,
            reason=binding,
            revision_id=(
                reviewed.case_revision_id
                if isinstance(reviewed, CaseRevision)
                else reviewed.gold_revision_id
            ),
        )


def publish_public_release(
    service: FormalDatasetReleaseService,
    *,
    source: bytes,
    canonical: CanonicalizationResult,
    cases: tuple[PublicCase, ...],
    dataset_name: Literal["qasper", "tatqa"],
    source_id: str,
    display_name: str,
    release_version: str,
    reviewer: str,
) -> DatasetRelease:
    """Freeze an isolated replay without changing the live Authoring clock or ledger."""
    if not projection_policy.independent_reviewer(reviewer):
        raise FormalDatasetError(
            "public projections require independent custodian review"
        )
    manifest = CanonicalDocumentManifest.model_validate_json(
        canonical.contract_manifest_path.read_bytes()
    )
    source_sha256 = hashlib.sha256(source).hexdigest()
    if manifest.source_sha256 != source_sha256:
        raise FormalDatasetError("public DOCX differs from its Canonical source")
    dataset_id = projection_dataset_id(
        dataset_name, manifest.configuration_digest, cases
    )
    origin = AuthoringOrigin(
        kind=OriginKind.IMPORTED,
        trust_level=TrustLevel.REVIEW_REQUIRED,
        generator_identity=projection_policy.IMPORTER,
        generator_version=projection_policy.PUBLIC_PROJECTION_VERSION,
        configuration_digest=manifest.configuration_digest,
        source_world=dataset_name,
        source_document_ids=(source_id,),
    )
    canonical_root = canonical.evidence_records_path.parent.parent
    view = canonical.view(root=canonical_root, source_sha256=source_sha256)
    now = datetime.now(UTC)
    dataset = AuthoringDataset(
        authoring_dataset_id=dataset_id,
        state=AuthoringState.ANALYZED,
        created_at=now,
        updated_at=now,
        source=SourceManifest(
            original_filename=f"{dataset_id}.docx",
            sha256=source_sha256,
            size_bytes=len(source),
            ingested_at=now,
            parser_identity=manifest.parser_identity,
            canonicalizer_identity=manifest.canonicalizer_identity,
            configuration_digest=manifest.configuration_digest,
            package_inventory=inspect_docx_package(source),
        ),
        document_id=canonical.document_id,
        canonical_digest=canonical.canonical_digest,
        canonical_contract_digest=canonical.canonical_contract_digest,
        analysis={"canonical_view": view.model_dump(mode="json")},
    )
    destination = service.authoring_store.workspace(dataset_id)
    with (
        service.authoring_store.mutation(dataset_id),
        TemporaryDirectory(dir=destination.parent) as temp,
    ):
        store = AuthoringWorkspaceStore(Path(temp))
        workspace = store.workspace(dataset_id)
        for name in WORKSPACE_DIRECTORIES:
            (workspace / name).mkdir(parents=True)
        for name in ("canonical", "diagnostics"):
            shutil.copytree(canonical_root / name, workspace / name, dirs_exist_ok=True)
        atomic_write_bytes(store.source_path(dataset_id), source)
        atomic_write_json(
            workspace / "source/manifest.json", dataset.source.model_dump(mode="json")
        )
        store.save(dataset)
        publisher = FormalDatasetReleaseService(
            authoring_store=store, release_root=service.releases.root
        )
        sequence = itertools.count()
        publisher.ledger = AuthoringLedger(
            store,
            clock=lambda: _EPOCH,
            new_id=lambda: canonical_digest([dataset_id, next(sequence)])[:32],
        )
        for case in sorted(cases, key=lambda item: item.case_id):
            _replay_case(publisher.ledger, dataset, origin, case, reviewer)
        release = publisher.freeze(
            dataset_id,
            case_ids=tuple(case.case_id for case in cases),
            release_version=release_version,
            actor=reviewer,
            display_name=display_name[:200],
            quality_profile="public_projection",
        )
        service.resolve_native_benchmark(release.release_id)
        if not destination.exists():
            store.save(
                dataset.model_copy(
                    update={
                        "state": AuthoringState.FORMAL_RELEASED,
                        "formal_release_ids": [release.release_id],
                    }
                )
            )
            workspace.rename(destination)
        elif (
            release.release_id
            not in service.authoring_store.get(dataset_id).formal_release_ids
        ):
            raise FormalDatasetError("public Authoring workspace identity conflict")
        return release
