"""Curator-local, transactional suite registry for formal single-DOCX Releases.

One registry spans both partitions, all names and all revisions. Published
manifest bytes include no paths, wall clock, database IDs or mutable balances.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, computed_field

from rag_eval.contracts.canonical import CanonicalObjectType, canonical_json
from rag_eval.datasets import registry_checkpoint
from rag_eval.datasets.families import (
    AliasEdge,
    FamilyAssignments,
    FamilyEvidence,
    assign_families,
    group_documents,
)
from rag_eval.datasets.family_reviews import (
    REVIEW_SCHEMA,
    FamilyReview,
    conflicts,
    decide,
    detached_aliases,
    inspect_links,
    install_review_guards,
    observed_links,
    released_contact_sources,
    require_clear,
)
from rag_eval.datasets.public_import import (
    ImportedDocument,
    ImportExclusionRecord,
    PublicImportResult,
    load_pinned_import,
    verify_public_import,
    verify_source_checksum,
)

if TYPE_CHECKING:
    from rag_eval.datasets.formal import FormalDatasetReleaseService
    from rag_eval.service import PlatformService

Split = Literal["dev", "sealed_test"]


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


_POOL_POLICY = _digest({"schema": "holdout-policy/1", "batch_limit": 1, "arm_limit": 1})


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


_DOMAIN_SOURCES = {
    "qasper": "qasper",
    "papers": "qasper",
    "science": "qasper",
    "tatqa": "tatqa",
    "finance": "tatqa",
}


def source_dataset(domain: str) -> str:
    """Resolve the reviewed aliases shared by the registry and managed metadata."""
    if domain not in _DOMAIN_SOURCES:
        raise ValueError("unmapped domain requires a reviewed source mapping")
    return _DOMAIN_SOURCES[domain]


class SuiteRequest(_Model):
    suite_key: str = Field(min_length=1)
    revision: int = Field(gt=0)
    domain: str = Field(min_length=1)
    split: Split
    imports: tuple[PublicImportResult, ...] = Field(min_length=1)
    release_ids: tuple[str, ...] | None = Field(default=None, min_length=1)
    pool_key: str | None = Field(default=None, min_length=1)


@dataclass(frozen=True)
class SuitePosition:
    suite_key: str
    revision: int
    manifest_digest: str
    ordinal: int
    member_count: int


class SuiteCounts(_Model):
    documents: int
    cases: int


class EvidenceCoverage(_Model):
    paragraph_cases: int = 0
    table_cases: int = 0
    cell_cases: int = 0
    negative_scope_cases: int = 0


class SuiteMember(_Model):
    family_key: str
    grouping_digest: str
    import_digest: str
    source_id: str
    document_id: str
    release_id: str
    release_digest: str
    source_digest: str
    canonical_digest: str
    mapping_digest: str
    conversion_digest: str
    review_digest: str
    case_count: int


class BenchmarkSuiteManifest(_Model):
    schema_version: Literal["benchmark-suite/2"] = "benchmark-suite/2"
    source_dataset: Literal["qasper", "tatqa"]
    synthetic_source: StrictBool
    suite_key: str
    revision: int
    domain: str
    split: Split
    provenance: Literal["dev", "internal_holdout", "official_test"]
    pool_key: str | None
    policy_digest: str | None
    import_digests: tuple[str, ...] = Field(min_length=1)
    source_checksums: tuple[str, ...]
    candidate_release_ids: tuple[str, ...]
    members: tuple[SuiteMember, ...] = Field(min_length=1)
    pre_partition: SuiteCounts
    post_partition: SuiteCounts
    exclusions: tuple[ImportExclusionRecord, ...]
    exclusion_counts: dict[str, int]
    coverage: EvidenceCoverage

    def payload(self) -> dict:
        return self.model_dump(mode="json", exclude={"manifest_digest"})

    @computed_field
    @property
    def manifest_digest(self) -> str:
        return _digest(self.payload())


_REGISTRY_VERSION = 5
_SCHEMA = (
    """
CREATE TABLE holdout_pools(
    pool_key TEXT PRIMARY KEY, policy_digest TEXT NOT NULL,
    batch_limit INTEGER NOT NULL DEFAULT 1 CHECK(batch_limit > 0),
    arm_limit INTEGER NOT NULL DEFAULT 1 CHECK(arm_limit > 0)
);
CREATE TABLE document_families(
    family_key TEXT PRIMARY KEY, split TEXT NOT NULL, pool_key TEXT REFERENCES holdout_pools,
    grouping_digest TEXT NOT NULL,
    CHECK ((split='dev' AND pool_key IS NULL) OR (split='sealed_test' AND pool_key IS NOT NULL))
);
CREATE TABLE family_evidence(
    grouping_digest TEXT PRIMARY KEY, family_key TEXT NOT NULL REFERENCES document_families,
    payload TEXT NOT NULL
);
CREATE TABLE development_contacts(
    family_key TEXT PRIMARY KEY REFERENCES document_families,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE benchmark_suites(
    suite_key TEXT, revision INTEGER CHECK(revision > 0), domain TEXT NOT NULL,
    split TEXT NOT NULL, pool_key TEXT REFERENCES holdout_pools,
    manifest_digest TEXT UNIQUE NOT NULL, manifest BLOB NOT NULL,
    frozen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(suite_key, revision),
    CHECK ((split='dev' AND pool_key IS NULL) OR (split='sealed_test' AND pool_key IS NOT NULL))
);
CREATE TABLE suite_members(
    manifest_digest TEXT REFERENCES benchmark_suites(manifest_digest),
    family_key TEXT REFERENCES document_families, document_id TEXT NOT NULL,
    release_id TEXT NOT NULL, release_digest TEXT NOT NULL,
    source_digest TEXT NOT NULL, mapping_digest TEXT NOT NULL,
    PRIMARY KEY(manifest_digest, family_key), UNIQUE(manifest_digest, release_id)
);
"""
    + REVIEW_SCHEMA
    + registry_checkpoint.CHECKPOINT_SCHEMA
)


def _provenance(request: SuiteRequest) -> str:
    sources = {item.metadata.dataset for item in request.imports}
    if len({item.metadata.synthetic for item in request.imports}) != 1:
        raise ValueError("synthetic and public material cannot share one suite")
    if len(sources) != 1:
        raise ValueError("one source domain per suite is required")
    if sources != {source_dataset(request.domain)}:
        raise ValueError("suite domain conflicts with the pinned source dataset")
    provenance = set()
    for result in request.imports:
        if not result.metadata.annotations_available:
            raise ValueError("unlabeled source cannot enter a suite")
        split = re.sub("[^a-z]", "", result.metadata.source_split.casefold())
        reserved = any(label in split for label in ("test", "holdout", "sealed"))
        if request.split == "dev":
            if reserved or request.pool_key is not None:
                raise ValueError("development cannot use test data or holdout pools")
            provenance.add("dev")
        else:
            provenance.add("official_test" if "test" in split else "internal_holdout")
    if len(provenance) != 1:
        raise ValueError("official test and internal holdout must be named separately")
    return provenance.pop()


def _lineage(db: sqlite3.Connection) -> dict[str, tuple[str, str | None]]:
    rows = db.execute("SELECT family_key, split, pool_key FROM document_families")
    return {key: (split, pool) for key, split, pool in rows}


def _require_complete(results: tuple[PublicImportResult, ...]) -> None:
    for result in results:
        sources = (*result.documents, *result.excluded_sources)
        if (
            len({source.source_id for source in sources}) != result.document_count
            or len(sources) != result.document_count
            or any(not source.content.strip() for source in sources)
        ):
            raise ValueError(
                "incomplete source provenance; review and reimport before grouping"
            )


def _registered(db: sqlite3.Connection) -> dict[FamilyEvidence, str]:
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("missing historical family, suite or holdout pool")
    history = {}
    for digest, family, payload in db.execute("SELECT * FROM family_evidence"):
        evidence = FamilyEvidence.model_validate_json(payload)
        if evidence.grouping_digest != digest:
            raise ValueError("historical grouping digest mismatch")
        history[evidence] = family
    if (
        db.execute("""
        SELECT 1 FROM document_families f
        LEFT JOIN family_evidence e ON e.grouping_digest=f.grouping_digest
        LEFT JOIN development_contacts d ON d.family_key=f.family_key
        WHERE e.family_key IS NOT f.family_key OR (f.split='dev') != (d.family_key IS NOT NULL)
    """).fetchone()
        or db.execute("""
        SELECT 1 FROM suite_members m JOIN document_families f USING(family_key)
        JOIN benchmark_suites s USING(manifest_digest)
        WHERE f.split != s.split OR f.pool_key IS NOT s.pool_key
    """).fetchone()
    ):
        raise ValueError("family lineage or prior development contact mismatch")
    return history


def _bind(
    db: sqlite3.Connection,
    family: str,
    split: Split,
    pool: str | None,
    evidence: tuple[FamilyEvidence, ...],
) -> None:
    db.execute(
        "INSERT OR IGNORE INTO document_families VALUES(?,?,?,?)",
        (family, split, pool, min(item.grouping_digest for item in evidence)),
    )
    existing = db.execute(
        "SELECT split, pool_key FROM document_families WHERE family_key=?", (family,)
    ).fetchone()
    if existing != (split, pool):
        raise ValueError(
            "family crosses splits or conflicts with historical holdout pool"
        )
    if split == "dev":
        db.execute(
            "INSERT OR IGNORE INTO development_contacts(family_key) VALUES(?)",
            (family,),
        )
    db.executemany(
        "INSERT OR IGNORE INTO family_evidence VALUES(?,?,?)",
        ((item.grouping_digest, family, canonical_json(item)) for item in evidence),
    )


def _bind_contacts(
    db: sqlite3.Connection,
    evidence: frozenset[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    retained: tuple[FamilyEvidence, ...],
    detached: frozenset[AliasEdge],
) -> None:
    if not evidence:
        return
    contacts = assign_families(evidence, prior, retained, detached=detached)
    history = _lineage(db)
    by_family: dict[str, list[FamilyEvidence]] = {}
    for item in sorted(evidence, key=lambda e: e.grouping_digest):
        family = contacts[item]
        if family not in history or history[family][0] == "dev":
            by_family.setdefault(family, []).append(item)
    for family, items in by_family.items():
        _bind(db, family, "dev", None, tuple(items))


def _pool(
    db: sqlite3.Connection, request: SuiteRequest, families: set[str]
) -> str | None:
    history = _lineage(db)
    assigned = set()
    for family in families & history.keys():
        split, pool = history[family]
        if request.split != split:
            raise ValueError(
                "family crosses splits or has historical development contact"
            )
        assigned.add(pool)
    if request.split == "dev":
        return None
    if len(assigned) > 1 or (request.pool_key and request.pool_key not in assigned):
        raise ValueError("cannot change or combine holdout pools")
    return assigned.pop() if assigned else "pool-" + _digest(sorted(families))


def _member_rows(manifest: BenchmarkSuiteManifest) -> list[tuple]:
    digest = manifest.manifest_digest
    return sorted(
        (
            digest,
            m.family_key,
            m.document_id,
            m.release_id,
            m.release_digest,
            m.source_digest,
            m.mapping_digest,
        )
        for m in manifest.members
    )


class ReleaseIndex:
    """Verified membership for a single operation, never reused by later requests."""

    def __init__(
        self,
        store: BenchmarkSuiteStore,
        db: sqlite3.Connection,
        identity: os.stat_result,
    ) -> None:
        self.store = store
        self._db = db
        self._identity = identity
        self._checkpoint = store.checkpoint.lstat()
        self._version = db.execute("PRAGMA data_version").fetchone()
        self._releases: dict[str, tuple[Split, str | None, str, str]] = {}
        self._positions: dict[tuple[str, str], SuitePosition] = {}
        self._manifests: set[str] = set()
        self._blocked: dict[str, str] = {}
        for item in conflicts(db):
            if item.status != "false_link":
                reason = f"family overlap {item.status}: {item.finding.digest}"
                self._blocked.update(dict.fromkeys(item.finding.families, reason))
        self._blocked_releases: dict[str, str] = {}
        self._blocked_suites: dict[str, str] = {}
        self._dev_sources: dict[str, tuple[str, ...]] = {}
        self._files: dict[Path, os.stat_result] = {}

    def _track_import(self, digest: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid public import digest")
        path = self.store.formal.releases.root / "public-imports" / f"{digest}.json"
        if path.is_symlink():
            raise ValueError("unsafe public import")
        self._files[path] = path.stat()

    def _register(self, digest: str, manifest: BenchmarkSuiteManifest) -> None:
        # _registered has already verified the family split/pool joins. The
        # whole manifest and its member index have been matched to their ledger.
        self._manifests.add(digest)
        if manifest.split == "dev":
            self._dev_sources[digest] = manifest.source_checksums
        for ordinal, member in enumerate(manifest.members):
            key = member.release_id
            pin = (
                manifest.split,
                manifest.pool_key,
                member.release_digest,
                member.source_digest,
            )
            if self._releases.setdefault(key, pin) != pin:
                raise ValueError("release membership drift")
            self._positions[key, digest] = SuitePosition(
                manifest.suite_key,
                manifest.revision,
                digest,
                ordinal,
                len(manifest.members),
            )
            if reason := self._blocked.get(member.family_key):
                self._blocked_releases[key] = reason
                self._blocked_suites[digest] = reason

    def _check_registry(self) -> None:
        path = self.store.path
        if (
            path.parent.is_symlink()
            or not os.path.samestat(self._identity, path.lstat())
            or not os.path.samestat(self._checkpoint, self.store.checkpoint.lstat())
            or self._db.execute("PRAGMA data_version").fetchone() != self._version
        ):
            raise ValueError("suite registry changed during verification")

    def require_manifests(self, digests: set[str]) -> None:
        """Check the entire study on every page, including suites outside this page."""
        self._check_registry()
        for digest in digests:
            self._require_manifest(digest)

    def _require_manifest(self, digest: str) -> None:
        if digest not in self._manifests:
            raise ValueError("unregistered suite manifest")
        if reason := self._blocked_suites.get(digest):
            raise ValueError(reason)
        if digest in self._dev_sources:
            root = self.store.formal.releases.root / "public-imports" / "sources"
            for checksum in self._dev_sources[digest]:
                path = root / f"{checksum}.json"
                if path not in self._files:
                    before = path.lstat()
                    verify_source_checksum(self.store.formal, checksum)
                    self._files[path] = before
            del self._dev_sources[digest]

    def release_split(
        self,
        release_id: str,
        release_digest: str,
        source_digest: str,
        *,
        expected: SuitePosition | None = None,
    ) -> Split | None:
        self._check_registry()
        if reason := self._blocked_releases.get(release_id):
            raise ValueError(reason)
        pin = self._releases.get(release_id)
        if pin and pin[2:] != (release_digest, source_digest):
            raise ValueError("release membership drift")
        if expected:
            digest = expected.manifest_digest
            if self._positions.get((release_id, digest)) != expected:
                raise ValueError("member position differs from frozen batch")
            self._require_manifest(digest)
        return pin[0] if pin else None

    @contextmanager
    def publication_guard(self) -> Iterator[None]:
        # No locks during qualification, inference or serialization. A short
        # writer reservation prevents a conflict landing between this last
        # check and atomic publication, including when SQLite uses WAL.
        self._check_registry()
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._check_registry()
            for path, before in self._files.items():
                current = path.lstat()
                if (
                    not os.path.samestat(before, current)
                    or current.st_mtime_ns != before.st_mtime_ns
                    or current.st_ctime_ns != before.st_ctime_ns
                    or current.st_size != before.st_size
                ):
                    raise ValueError("pinned import changed during verification")
            yield


class BenchmarkSuiteStore:
    def __init__(
        self,
        service: PlatformService,
        *,
        formal: FormalDatasetReleaseService | None = None,
    ) -> None:
        self.formal = formal or service.formal_datasets
        if self.formal is None:
            raise ValueError("suite freezing requires formal dataset storage")
        self.path = service.paths.product / "curation" / "benchmark-suites.sqlite3"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.parent.is_symlink() or self.path.parent.stat().st_mode & 0o077:
            raise ValueError("curation storage must be a private directory")
        self._paths = service.paths
        self.checkpoint = registry_checkpoint.checkpoint_path(service.paths)
        fresh = not self.path.exists()
        if fresh and registry_checkpoint.has_history(service.paths):
            raise ValueError("suite registry missing in an existing custody home")
        with closing(self._connect(initialize=fresh)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            if fresh and not version and not tables:
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                install_review_guards(db)
                db.execute(f"PRAGMA user_version={_REGISTRY_VERSION}")
                registry_checkpoint.install(db)
            elif version != _REGISTRY_VERSION or tables != set(
                re.findall(r"CREATE TABLE (\w+)", _SCHEMA)
            ):
                raise ValueError(
                    "unsupported or incomplete suite registry schema; preserve the "
                    "archive and rebuild from reviewed sources and contact history"
                )
            registry_checkpoint.check_generation(db)

    def _group(
        self,
        db: sqlite3.Connection,
        results: tuple[PublicImportResult, ...],
        *,
        admission: bool = False,
        report_contact: bool = False,
        index: ReleaseIndex | None = None,
    ) -> FamilyAssignments:
        prior = _registered(db)
        cache = {result.digest: result for result in results}

        def load(digest: str) -> PublicImportResult:
            if digest not in cache:
                if index is not None:
                    index._track_import(digest)
                cache[digest] = load_pinned_import(self.formal, digest)
            return cache[digest]

        incidents = conflicts(db)
        retained = (
            *self._history(db, results, load, index),
            *observed_links(db, self.formal, load, incidents),
        )
        detached = detached_aliases(incidents)
        if admission:
            # No admission writes have occurred. A new overlap must survive
            # rejection even though the entire publication rolls back.
            inspection = inspect_links(
                db,
                self.formal,
                results,
                prior,
                retained,
                report_contact=report_contact,
                incidents=incidents,
                detached=detached,
            )
            # Exposure is an independent fact even if a sibling is rejected.
            _bind_contacts(
                db,
                inspection.contacts,
                prior,
                inspection.retained,
                inspection.detached,
            )
            for item, (pin, original) in inspection.quotes.items():
                db.execute(
                    "INSERT OR IGNORE INTO quoted_contacts VALUES(?,?,?)",
                    (item.grouping_digest, pin, original.grouping_digest),
                )
            if inspection.rejection:
                raise ValueError(inspection.rejection)
            unresolved = {
                e.reason
                for result in results
                for e in result.needs_review
                if e.question_id is None
            }
            if unresolved:
                raise ValueError(
                    f"{', '.join(sorted(unresolved))} requires source review; "
                    "context-level exploration only"
                )
        _require_complete(results)
        return group_documents(
            ((r.metadata, doc) for r in results for doc in r.documents),
            ((family, item) for item, family in prior.items()),
            ((r.metadata, doc) for r in results for doc in r.excluded_sources),
            retained=retained,
            detached=detached,
        )

    def _history(
        self,
        db: sqlite3.Connection,
        results: tuple[PublicImportResult, ...],
        load: Callable[[str], PublicImportResult],
        index: ReleaseIndex | None,
    ) -> Iterator[FamilyEvidence]:
        """Check every historical member and derive omitted evidence from pinned ledgers."""
        frozen: set[str] = set()
        origins: dict[str, tuple[str, bool]] = {}

        def check_origin(result: PublicImportResult) -> None:
            metadata = result.metadata
            origin = metadata.dataset, metadata.synthetic
            if origins.setdefault(metadata.source_sha256, origin) != origin:
                raise ValueError(
                    "one public source cannot represent two datasets or material kinds"
                )

        for result in results:
            check_origin(result)
        for key, raw in db.execute(
            "SELECT manifest_digest, manifest FROM benchmark_suites"
        ):
            manifest = BenchmarkSuiteManifest.model_validate_json(raw)
            if key != manifest.manifest_digest:
                raise ValueError("historical suite manifest digest mismatch")
            self._check_registration(db, manifest)
            for digest in manifest.import_digests:
                if digest not in frozen:
                    check_origin(load(digest))
                    frozen.add(digest)
            pinned = tuple(load(digest) for digest in manifest.import_digests)
            _require_complete(pinned)
            provenance = _provenance(
                SuiteRequest(
                    suite_key=manifest.suite_key,
                    revision=manifest.revision,
                    domain=manifest.domain,
                    split=manifest.split,
                    imports=pinned,
                )
            )
            if (
                provenance != manifest.provenance
                or manifest.source_dataset != pinned[0].metadata.dataset
                or manifest.synthetic_source != pinned[0].metadata.synthetic
                or manifest.source_checksums
                != tuple(item.metadata.source_sha256 for item in pinned)
            ):
                raise ValueError("historical suite source provenance mismatch")
            self._check_sources(manifest, pinned)
            if index is not None:
                index._register(key, manifest)
        # Every source contributes to connectivity, including an unselected
        # candidate or a damaged record with no admitted questions. The pinned
        # ledgers are authoritative; never maintain a second copy of their text.
        for digest in sorted(frozen):
            result = load(digest)
            for doc in (*result.documents, *result.excluded_sources):
                yield FamilyEvidence.from_document(result.metadata, doc)

    @staticmethod
    def _check_sources(
        manifest: BenchmarkSuiteManifest, pinned: tuple[PublicImportResult, ...]
    ) -> None:
        # Checking the manifest and ledger digests independently is insufficient:
        # a different, valid ledger might omit the bridge from a member's batch.
        documents = {
            doc.release_id: (result, doc)
            for result in pinned
            for doc in result.documents
        }
        selected = set(manifest.candidate_release_ids)
        if (
            len(documents) != sum(len(item.documents) for item in pinned)
            or len(selected) != len(manifest.candidate_release_ids)
            or not selected <= documents.keys()
        ):
            raise ValueError("historical suite candidates differ from pinned imports")
        for member in manifest.members:
            if member.release_id not in selected:
                raise ValueError("historical suite member absent from pinned imports")
            result, doc = documents[member.release_id]
            if (
                member.import_digest != result.digest
                or member.source_id != doc.source_id
                or member.document_id != doc.document_id
                or member.release_digest != doc.release_digest
                or member.source_digest != doc.source_digest
                or member.canonical_digest != doc.canonical_digest
                or member.mapping_digest != doc.mapping_digest
                or member.conversion_digest != doc.conversion_digest
                or member.case_count != doc.case_count
                or member.grouping_digest
                != FamilyEvidence.from_document(result.metadata, doc).grouping_digest
            ):
                raise ValueError("historical suite member differs from pinned import")

    def _connect(self, *, initialize: bool = False) -> sqlite3.Connection:
        return registry_checkpoint.connect(
            self.path, self.checkpoint, paths=self._paths, initialize=initialize
        )

    def _verified(
        self, results: tuple[PublicImportResult, ...]
    ) -> tuple[PublicImportResult, ...]:
        verified = {}
        for result in results:
            if result.digest not in verified:
                verified[result.digest] = verify_public_import(
                    self.formal, result.digest
                )
            if result != verified[result.digest]:
                raise ValueError("import digest or pinned document mismatch")
        return tuple(verified.values())

    @contextmanager
    def _admission(
        self, results: tuple[PublicImportResult, ...], *, report_contact: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, FamilyAssignments]]:
        """Keep incident evidence while rolling back every publication write."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            verified = self._verified(results)
            if not verified:
                raise ValueError("incomplete development contact provenance")
            try:
                groups = self._group(
                    db, verified, admission=True, report_contact=report_contact
                )
            except ValueError:
                # Keep verified observations and explicit contacts, never a publication.
                registry_checkpoint.advance(db, 0)
                db.commit()
                raise
            registry_checkpoint.advance(db, 0)
            before = db.total_changes
            db.execute("SAVEPOINT publication")
            try:
                yield db, groups
            except ValueError:
                db.execute("ROLLBACK TO publication")
                db.commit()
                raise
            registry_checkpoint.advance(db, before)

    def observe_rejected(self, result: PublicImportResult) -> None:
        """Check even a verified import with no publishable cases for late links."""
        with self._admission((result,)):
            pass

    def record_development_contact(self, *results: PublicImportResult) -> None:
        """Register pre-existing exposure even when no dev suite was frozen."""
        with self._admission(results, report_contact=True):
            pass

    def partition(
        self,
        result: PublicImportResult,
        *,
        suite_key: str,
        revision: int,
        domain: str,
        holdout_families: int,
    ) -> tuple[SuiteRequest, SuiteRequest]:
        """Reserve untouched families by stable ID, rechecking history on freeze."""
        with self._admission((result,)) as (db, groups):
            prior = _lineage(db)
        all_keys = set(groups.by_release.values())
        held = {
            key for key in all_keys & prior.keys() if prior[key][0] == "sealed_test"
        }
        available = sorted(all_keys - prior.keys())
        if not 0 < holdout_families < len(all_keys) or not (
            len(held) <= holdout_families <= len(held) + len(available)
        ):
            raise ValueError(
                "insufficient independent, untouched families for the requested partition"
            )
        held.update(available[: holdout_families - len(held)])

        def request(suffix: str, split: Split, keys: set[str]) -> SuiteRequest:
            selection = sorted(
                rid for rid, family in groups.by_release.items() if family in keys
            )
            return SuiteRequest(
                suite_key=f"{suite_key}-{suffix}",
                revision=revision,
                domain=domain,
                split=split,
                imports=(result,),
                release_ids=tuple(selection),
            )

        dev = request("dev", "dev", all_keys - held)
        _provenance(dev)
        return dev, request("internal-holdout", "sealed_test", held)

    def freeze(self, *requests: SuiteRequest) -> tuple[BenchmarkSuiteManifest, ...]:
        """Serialize competing writers and publish the complete batch or nothing."""
        if not requests:
            raise ValueError("at least one suite is required")
        results = tuple(item for r in requests for item in r.imports)
        with self._admission(results) as (db, groups):
            manifests = []
            for request in requests:
                manifest = self._build(db, request, groups)
                self._persist(db, manifest, groups)
                manifests.append(manifest)
            return tuple(manifests)

    def _build(
        self,
        db: sqlite3.Connection,
        request: SuiteRequest,
        groups: FamilyAssignments,
    ) -> BenchmarkSuiteManifest:
        provenance = _provenance(request)
        results = sorted(request.imports, key=lambda item: item.digest)
        docs = {
            doc.release_id: (result, doc)
            for result in results
            for doc in result.documents
        }
        selected = (
            set(docs) if request.release_ids is None else set(request.release_ids)
        )
        if not selected or not selected <= docs.keys():
            raise ValueError("missing or unknown candidate release")
        if len(docs) != sum(len(result.documents) for result in results) or (
            request.release_ids and len(selected) != len(request.release_ids)
        ):
            raise ValueError("duplicate candidate release")
        exclusions = [item for result in results for item in result.exclusions]
        representatives: dict[str, tuple[PublicImportResult, ImportedDocument]] = {}
        # A suite admits only one Release per family. Keep the largest verified
        # case set and retain the remaining source IDs in the exclusion ledger.
        for rid in sorted(selected, key=lambda rid: (-docs[rid][1].case_count, rid)):
            family = groups.by_release[rid]
            if family in representatives:
                exclusions.append(
                    ImportExclusionRecord(
                        source_id=docs[rid][1].source_id,
                        question_id=None,
                        reason="duplicate_family",
                    )
                )
            else:
                representatives[family] = docs[rid]
        pool = _pool(db, request, set(representatives))
        members = []
        counts = Counter()
        for family, (result, doc) in sorted(representatives.items()):
            benchmark = self.formal.resolve_native_benchmark(doc.release_id)
            source = benchmark.source_identity
            if (
                benchmark.release_id != doc.release_id
                or benchmark.release_digest != doc.release_digest
                or source.document_id != doc.document_id
                or source.source_sha256 != doc.source_digest
                or len(benchmark.cases) != doc.case_count
            ):
                raise ValueError("suite member differs from formal Release")
            release = self.formal.releases.get(doc.release_id)
            evidence = FamilyEvidence.from_document(result.metadata, doc)
            members.append(
                SuiteMember(
                    family_key=family,
                    grouping_digest=evidence.grouping_digest,
                    import_digest=result.digest,
                    source_id=doc.source_id,
                    document_id=doc.document_id,
                    release_id=doc.release_id,
                    release_digest=doc.release_digest,
                    source_digest=doc.source_digest,
                    canonical_digest=source.canonical_digest,
                    mapping_digest=doc.mapping_digest,
                    conversion_digest=doc.conversion_digest,
                    case_count=doc.case_count,
                    review_digest=_digest(
                        {
                            # The snapshot also binds complete review comments,
                            # approval reasons, and adjudications behind the IDs.
                            "payload_snapshot_digest": release.payload_snapshot_digest,
                            "pins": [
                                item.model_dump(mode="json")
                                for item in (*release.reviews, *release.approvals)
                            ],
                        }
                    ),
                )
            )
            for case in benchmark.cases:
                types = {e.canonical_object_type for e in case.gold.evidence}
                counts["paragraph_cases"] += CanonicalObjectType.PARAGRAPH in types
                counts["table_cases"] += CanonicalObjectType.TABLE in types
                counts["cell_cases"] += CanonicalObjectType.LOGICAL_CELL in types
                counts["negative_scope_cases"] += bool(
                    case.gold.negative_scope_object_ids
                )
        return BenchmarkSuiteManifest(
            suite_key=request.suite_key,
            revision=request.revision,
            domain=request.domain,
            source_dataset=results[0].metadata.dataset,
            synthetic_source=results[0].metadata.synthetic,
            split=request.split,
            provenance=provenance,
            pool_key=pool,
            policy_digest=_POOL_POLICY if pool else None,
            import_digests=tuple(item.digest for item in results),
            source_checksums=tuple(item.metadata.source_sha256 for item in results),
            candidate_release_ids=tuple(sorted(selected)),
            members=tuple(members),
            pre_partition=SuiteCounts(
                documents=sum(item.document_count for item in results),
                cases=sum(item.case_count for item in results),
            ),
            post_partition=SuiteCounts(
                documents=len(members), cases=sum(item.case_count for item in members)
            ),
            exclusions=tuple(exclusions),
            exclusion_counts=dict(Counter(item.reason for item in exclusions)),
            coverage=EvidenceCoverage(**counts),
        )

    @staticmethod
    def _persist(
        db: sqlite3.Connection,
        manifest: BenchmarkSuiteManifest,
        groups: FamilyAssignments,
    ) -> None:
        if manifest.pool_key:
            db.execute(
                "INSERT OR IGNORE INTO holdout_pools(pool_key,policy_digest) VALUES(?,?)",
                (manifest.pool_key, manifest.policy_digest),
            )
        for member in manifest.members:
            _bind(
                db,
                member.family_key,
                manifest.split,
                manifest.pool_key,
                groups.evidence[member.family_key],
            )
        cursor = db.execute(
            """INSERT INTO benchmark_suites(
                suite_key, revision, domain, split, pool_key, manifest_digest, manifest
            ) VALUES(?,?,?,?,?,?,?) ON CONFLICT(suite_key,revision) DO NOTHING""",
            (
                manifest.suite_key,
                manifest.revision,
                manifest.domain,
                manifest.split,
                manifest.pool_key,
                manifest.manifest_digest,
                canonical_json(manifest.payload()).encode(),
            ),
        )
        if cursor.rowcount:
            db.executemany(
                "INSERT INTO suite_members VALUES(?,?,?,?,?,?,?)",
                _member_rows(manifest),
            )
        BenchmarkSuiteStore._check_registration(db, manifest)

    @staticmethod
    def _check_registration(
        db: sqlite3.Connection, manifest: BenchmarkSuiteManifest
    ) -> None:
        stored = db.execute(
            """SELECT domain,split,pool_key,manifest_digest,manifest FROM benchmark_suites
            WHERE suite_key=? AND revision=?""",
            (manifest.suite_key, manifest.revision),
        ).fetchone()
        if stored != (
            manifest.domain,
            manifest.split,
            manifest.pool_key,
            manifest.manifest_digest,
            canonical_json(manifest.payload()).encode(),
        ):
            raise ValueError("suite revision is immutable or manifest digest mismatch")
        if manifest.pool_key and db.execute(
            "SELECT policy_digest,batch_limit,arm_limit FROM holdout_pools WHERE pool_key=?",
            (manifest.pool_key,),
        ).fetchone() != (_POOL_POLICY, 1, 1):
            raise ValueError("holdout pool policy mismatch")
        rows = db.execute(
            "SELECT * FROM suite_members WHERE manifest_digest=? ORDER BY family_key",
            (manifest.manifest_digest,),
        ).fetchall()
        if rows != _member_rows(manifest):
            raise ValueError("suite member index mismatch")
        for member in manifest.members:
            if not db.execute(
                "SELECT 1 FROM family_evidence WHERE grouping_digest=? AND family_key=?",
                (member.grouping_digest, member.family_key),
            ).fetchone():
                raise ValueError("suite member family registration mismatch")

    def family_conflicts(self, *, audit: bool = False) -> list[dict]:
        """List incidents. The custodian can also export the private decision log."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            result = []
            for item in conflicts(db):
                record = item.summary()
                if audit:
                    record["finding"] = item.finding.model_dump(mode="json")
                    record["review"] = (
                        item.review.model_dump(mode="json") if item.review else None
                    )
                result.append(record)
            return result

    def review_conflict(self, review: FamilyReview) -> dict:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            decision = decide(db, self.formal, review)
            # If the link to a sealed family was false, keep the source's
            # own contact in the same transaction as the custodian decision.
            if (
                db.total_changes
                and decision.status == "false_link"
                and decision.finding.alias_edges
                and not decision.finding.isolated
            ):

                def load(digest: str) -> PublicImportResult:
                    return load_pinned_import(self.formal, digest)

                prior = _registered(db)
                incidents = conflicts(db)
                retained = (
                    *self._history(db, (), load, None),
                    *observed_links(db, self.formal, load, incidents),
                )
                exposed = released_contact_sources(
                    db, self.formal, decision, prior, retained, incidents
                )
                _bind_contacts(
                    db, exposed, prior, retained, detached_aliases(incidents)
                )
            registry_checkpoint.advance(db, 0)
            return decision.summary()

    def require_active_release(self, release_id: str) -> None:
        """Recheck published development copies before standalone experiments."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            rows = db.execute(
                """SELECT m.family_key,f.split FROM suite_members m
                LEFT JOIN document_families f USING(family_key) WHERE m.release_id=?""",
                (release_id,),
            ).fetchall()
            if not rows and registry_checkpoint.is_projection(self.formal, release_id):
                raise ValueError("public projection missing from suite registry")
            if any(split != "dev" for _, split in rows):
                raise ValueError("release is not available for development")
            require_clear(db, {family for family, _ in rows})

    @contextmanager
    def release_index(self) -> Iterator[ReleaseIndex]:
        """Build one checked view of membership without reading any question or Gold."""
        identity = self.path.lstat()
        with closing(self._connect()) as db:
            with db:
                db.execute("BEGIN")
                index = ReleaseIndex(self, db, identity)
                self._group(db, (), index=index)
            yield index

    def release_split(
        self,
        release_id: str,
        release_digest: str,
        source_digest: str,
        *,
        expected: SuitePosition | None = None,
    ) -> Split | None:
        with self.release_index() as index:
            return index.release_split(
                release_id, release_digest, source_digest, expected=expected
            )

    def _stored(
        self,
        db: sqlite3.Connection,
        suite_key: str,
        revision: int,
        expected_digest: str | None,
    ) -> BenchmarkSuiteManifest:
        row = db.execute(
            "SELECT manifest FROM benchmark_suites WHERE suite_key=? AND revision=?",
            (suite_key, revision),
        ).fetchone()
        if row is None:
            raise ValueError("suite revision not found")
        manifest = BenchmarkSuiteManifest.model_validate_json(row[0])
        if (suite_key, revision) != (manifest.suite_key, manifest.revision) or (
            expected_digest is not None and manifest.manifest_digest != expected_digest
        ):
            raise ValueError("unexpected suite manifest digest")
        self._check_registration(db, manifest)
        return manifest

    def history(
        self, suite_key: str, revision: int, expected_digest: str | None = None
    ) -> dict:
        """Read an archival receipt only. Never return executable member pins."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            manifest = self._stored(db, suite_key, revision, expected_digest)
            families = {m.family_key for m in manifest.members}
            return {
                "history_only": True,
                "suite_key": suite_key,
                "revision": revision,
                "manifest_digest": manifest.manifest_digest,
                "conflicts": [
                    {"conflict_digest": item.finding.digest, "status": item.status}
                    for item in conflicts(db)
                    if families.intersection(item.finding.families)
                ],
            }

    def verify(
        self, suite_key: str, revision: int, expected_digest: str | None = None
    ) -> BenchmarkSuiteManifest:
        """Rebuild from pinned imports, Releases and current isolation history."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            manifest = self._stored(db, suite_key, revision, expected_digest)
            require_clear(db, {m.family_key for m in manifest.members})
            results = tuple(
                verify_public_import(self.formal, digest)
                for digest in manifest.import_digests
            )
            request = SuiteRequest(
                suite_key=suite_key,
                revision=revision,
                domain=manifest.domain,
                split=manifest.split,
                imports=results,
                release_ids=manifest.candidate_release_ids,
            )
            if self._build(db, request, self._group(db, results)) != manifest:
                raise ValueError("suite lineage or rebuilt manifest digest mismatch")
            return manifest
