"""Append-only custodian decisions on links between already frozen families.

A rejected publication never creates members, contacts or grants. Retain the
grouping evidence by reference to verified import ledgers, including
sources with no publishable cases. Observations never assign a split.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from rag_eval.contracts.canonical import canonical_json
from rag_eval.datasets.families import FamilyEvidence, family_components
from rag_eval.datasets.public_import import (
    PublicImportResult,
    load_pinned_import,
    verify_source_checksum,
)

if TYPE_CHECKING:
    from rag_eval.datasets.formal import FormalDatasetReleaseService


REVIEW_SCHEMA = """
CREATE TABLE family_conflicts(
    conflict_digest TEXT PRIMARY KEY, payload TEXT NOT NULL,
    detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE family_reviews(
    conflict_digest TEXT PRIMARY KEY REFERENCES family_conflicts,
    decision_digest TEXT NOT NULL, payload TEXT NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE observed_links(
    grouping_digest TEXT PRIMARY KEY, import_digest TEXT NOT NULL
);
"""


def install_review_guards(db: sqlite3.Connection) -> None:
    for table in ("family_conflicts", "family_reviews", "observed_links"):
        for action in ("UPDATE", "DELETE"):
            db.execute(f"""
                CREATE TRIGGER {table}_no_{action} BEFORE {action} ON {table}
                BEGIN SELECT RAISE(ABORT, 'family history is immutable'); END
            """)


_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_json(self).encode()).hexdigest()


class _Conflict(_Record):
    kind: Literal["family_link", "development_contact"]
    families: tuple[str, ...] = Field(min_length=1)
    previous_dismissal: _Digest | None = None
    # Source grouping digest -> pinned import containing that precise observation.
    witnesses: dict[_Digest, _Digest] = Field(min_length=1)


class FamilyReview(_Record):
    conflict_digest: _Digest
    decision: Literal["false_link", "confirmed"]
    reviewer: _Text = Field(max_length=200)
    reason: _Text = Field(max_length=2000)


@dataclass(frozen=True)
class FamilyConflict:
    finding: _Conflict
    detected_at: str
    review: FamilyReview | None
    reviewed_at: str | None

    @property
    def status(self) -> str:
        return "pending" if self.review is None else self.review.decision

    def summary(self) -> dict:
        return {
            "conflict_digest": self.finding.digest,
            "kind": self.finding.kind,
            "status": self.status,
            "family_count": len(self.finding.families),
            "witness_count": len(self.finding.witnesses),
            "import_digests": sorted(set(self.finding.witnesses.values())),
            "detected_at": self.detected_at,
            "reviewed_at": self.reviewed_at,
            "decision_digest": self.review.digest if self.review else None,
        }


def conflicts(db: sqlite3.Connection) -> list[FamilyConflict]:
    entries = []
    for key, raw, detected, decision, payload, reviewed in db.execute("""
        SELECT c.conflict_digest,c.payload,c.detected_at,r.decision_digest,
               r.payload,r.reviewed_at
        FROM family_conflicts c LEFT JOIN family_reviews r USING(conflict_digest)
        ORDER BY c.detected_at,c.conflict_digest
    """):
        finding = _Conflict.model_validate_json(raw)
        review = FamilyReview.model_validate_json(payload) if payload else None
        if finding.digest != key or (
            review is not None
            and (review.digest != decision or review.conflict_digest != key)
        ):
            raise ValueError("family review history digest mismatch")
        entries.append(FamilyConflict(finding, detected, review, reviewed))
    return entries


def decide(
    db: sqlite3.Connection,
    formal: FormalDatasetReleaseService,
    review: FamilyReview,
) -> FamilyConflict:
    review = FamilyReview.model_validate(review.model_dump())
    item = next(
        (x for x in conflicts(db) if x.finding.digest == review.conflict_digest), None
    )
    if item is None:
        raise ValueError("family conflict not found")
    if item.review is not None:
        if item.review != review:
            raise ValueError("family review is immutable")
        return item
    _load_links(formal, item.finding.witnesses, verify_source=True)
    (timestamp,) = db.execute(
        "INSERT INTO family_reviews(conflict_digest,decision_digest,payload) "
        "VALUES(?,?,?) RETURNING reviewed_at",
        (review.conflict_digest, review.digest, canonical_json(review)),
    ).fetchone()
    return FamilyConflict(item.finding, item.detected_at, review, timestamp)


def require_clear(db: sqlite3.Connection, families: set[str]) -> None:
    for item in conflicts(db):
        if item.status != "false_link" and families.intersection(item.finding.families):
            raise ValueError(f"family overlap {item.status}: {item.finding.digest}")


def _observations(result: PublicImportResult) -> dict[str, FamilyEvidence]:
    result_by_digest = {}
    for doc in (*result.documents, *result.excluded_sources):
        evidence = FamilyEvidence.from_document(
            result.metadata, doc, observation_only=True
        )
        result_by_digest[evidence.grouping_digest] = evidence
    return result_by_digest


def _load_links(
    formal: FormalDatasetReleaseService,
    references: dict[str, str],
    *,
    verify_source: bool = False,
    load: Callable[[str], PublicImportResult] | None = None,
) -> tuple[FamilyEvidence, ...]:
    cache = {}
    found = []
    for grouping, digest in references.items():
        if digest not in cache:
            result = load(digest) if load else load_pinned_import(formal, digest)
            if verify_source:
                verify_source_checksum(formal, result.metadata.source_sha256)
            cache[digest] = _observations(result)
        evidence = cache[digest].get(grouping)
        if evidence is None:
            raise ValueError("family link absent from pinned import")
        found.append(evidence)
    return tuple(found)


def observed_links(
    db: sqlite3.Connection,
    formal: FormalDatasetReleaseService,
    load: Callable[[str], PublicImportResult],
) -> tuple[FamilyEvidence, ...]:
    return _load_links(
        formal, dict(db.execute("SELECT * FROM observed_links")), load=load
    )


def _remember(db: sqlite3.Connection, finding: _Conflict) -> None:
    db.execute(
        "INSERT INTO family_conflicts(conflict_digest,payload) VALUES(?,?) "
        "ON CONFLICT(conflict_digest) DO NOTHING",
        (finding.digest, canonical_json(finding)),
    )


def _direct_links(
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    incoming: set[FamilyEvidence],
) -> dict[FamilyEvidence, set[str]]:
    # Boundaries touch but never join historical components. In particular a
    # direct A--B bridge must not drag an unrelated A--new alias into its review.
    adjacent: dict[FamilyEvidence, set[str]] = {}
    if len(set(prior.values())) >= 2 and len(incoming) > 1:
        for cluster in family_components(historical, boundaries=incoming):
            families = {prior[e] for e in cluster if e in prior}
            for witness in incoming.intersection(cluster):
                adjacent.setdefault(witness, set()).update(families)
    return {e: families for e, families in adjacent.items() if len(families) > 1}


def _connecting_paths(
    cluster: list[FamilyEvidence],
    witnesses: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    quarantined: dict[FamilyEvidence, frozenset[str]],
) -> Iterator[tuple[set[FamilyEvidence], set[str]]]:
    """Isolate each independent conflict without discarding attached branches.

    Reuse the same identifier, excerpt and shingle rules as admission. Removing
    a disputed path turns its witnesses into boundaries. An independent path
    still connects the two families and requires its own decision.
    """
    remaining = set(witnesses)
    boundaries = {e: quarantined[e] for e in cluster if e in quarantined}
    stable = set(cluster) - remaining - boundaries.keys()

    def overlap(selected: set[FamilyEvidence]) -> set[str]:
        for group in family_components((*stable, *selected), boundaries=boundaries):
            if selected.isdisjoint(group):
                continue
            registered = {prior[e] for e in group if e in prior}
            # A new B--C link touches an outstanding A--B at B. It needs a
            # B--C decision, not a second decision about A.
            neighbors = {
                boundaries[e]
                for e in group
                if e in boundaries and boundaries[e].isdisjoint(registered)
            }
            if len(registered) + len(neighbors) >= 2:
                return registered.union(*neighbors)
        return set()

    while remaining and overlap(remaining):
        path = set(remaining)
        # Try groups first so a large, unrelated branch is removed in one
        # pass. Stable ordering also makes witness selection input independent.
        pending = [sorted(path, key=lambda item: item.grouping_digest)]
        while pending:
            candidates = pending.pop()
            reduced = path.difference(candidates)
            if reduced and overlap(reduced):
                path = reduced
            elif len(candidates) > 1:
                middle = len(candidates) // 2
                pending.extend((candidates[:middle], candidates[middle:]))
        families = overlap(path)
        yield path, families
        remaining -= path
        boundaries.update(dict.fromkeys(path, frozenset(families)))


@dataclass(frozen=True)
class LinkInspection:
    contacts: frozenset[FamilyEvidence]
    rejection: str | None


def _report_contact(
    db: sqlite3.Connection,
    current: dict[FamilyEvidence, str],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    incidents: list[FamilyConflict],
) -> bool:
    """An explicit report applies even to an already known, disputed or excluded source."""
    sealed = {
        key
        for (key,) in db.execute(
            "SELECT family_key FROM document_families WHERE split='sealed_test'"
        )
    }
    if not sealed:
        return False
    disputed = False
    dismissed = {
        entry.finding.digest: entry.review.digest
        for entry in incidents
        if entry.finding.kind == "development_contact"
        and entry.review
        and entry.status == "false_link"
    }
    for cluster in family_components((*historical, *current)):
        witnesses = current.keys() & set(cluster)
        if not witnesses:
            continue
        for family in {prior[e] for e in cluster if e in prior} & sealed:
            disputed = True
            finding = _Conflict(
                kind="development_contact",
                families=(family,),
                witnesses={e.grouping_digest: current[e] for e in witnesses},
            )
            # Retries of an outstanding report are idempotent. A custodian
            # reporting exposure after a dismissal is reporting a new event.
            while finding.digest in dismissed:
                finding = finding.model_copy(
                    update={"previous_dismissal": dismissed[finding.digest]}
                )
            _remember(db, finding)
    return disputed


def _contact_sources(
    results: tuple[PublicImportResult, ...],
    disputed: set[str],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    accepted: set[FamilyEvidence],
) -> set[FamilyEvidence]:
    """Retain the reported source even if its proposed aliases are dismissed."""
    originals = set()
    for result in results:
        for doc in (*result.documents, *result.excluded_sources):
            evidence = FamilyEvidence.from_document(
                result.metadata, doc, observation_only=True
            )
            if evidence.grouping_digest in disputed:
                originals.add(
                    FamilyEvidence.from_document(
                        result.metadata,
                        doc.model_copy(update={"aliases": ()}),
                        observation_only=True,
                    )
                )
    # A source can still connect registered families through its content
    # alone. Those links remain under review and must not merge the families.
    for cluster in family_components(historical | accepted | originals):
        if (
            len({prior[e] for e in cluster if e in prior}) <= 1
            and len({(e.dataset, e.synthetic) for e in cluster}) == 1
        ):
            accepted.update(originals.intersection(cluster))
    return accepted


def inspect_links(
    db: sqlite3.Connection,
    formal: FormalDatasetReleaseService,
    results: tuple[PublicImportResult, ...],
    prior: dict[FamilyEvidence, str],
    retained: tuple[FamilyEvidence, ...],
    *,
    report_contact: bool,
) -> LinkInspection:
    """Inspect verified inputs under BEGIN IMMEDIATE, before any admission writes."""
    incidents = conflicts(db)
    records = [item for item in incidents if item.finding.kind == "family_link"]
    refused = [
        item.finding.witnesses.keys() for item in records if item.status == "false_link"
    ]
    active = {
        key: digest
        for item in records
        if item.status != "false_link"
        for key, digest in item.finding.witnesses.items()
    }
    pending = {
        witness: frozenset(item.finding.families)
        for item in records
        if item.status != "false_link"
        for witness in item.finding.witnesses
    }
    quarantined = {
        evidence: pending[evidence.grouping_digest]
        for evidence in _load_links(formal, active)
    }
    restricted = {
        family
        for item in incidents
        if item.status != "false_link"
        for family in item.finding.families
    }
    current: dict[FamilyEvidence, str] = {}
    for result in sorted(results, key=lambda r: r.digest):
        for evidence in _observations(result).values():
            current.setdefault(evidence, result.digest)
    historical = set(prior).union(retained)
    sealed_contact = report_contact and _report_contact(
        db, current, prior, historical, incidents
    )

    # A corrected source can be submitted. The exact witness dismissed by a
    # custodian cannot be reintroduced under another suite or import name.
    by_digest = {e.grouping_digest: e for e in current}
    repeated = {key for group in refused if group <= by_digest.keys() for key in group}
    for key in repeated:
        del current[by_digest[key]]

    incoming = current.keys() - historical - quarantined.keys()
    blocked = not current.keys().isdisjoint(quarantined)
    unsafe: set[FamilyEvidence] = set()
    mislabeled: set[str] = set()

    direct = _direct_links(prior, historical, incoming)
    for evidence, families in direct.items():
        blocked = True
        unsafe.add(evidence)
        _remember(
            db,
            _Conflict(
                kind="family_link",
                families=tuple(sorted(families)),
                witnesses={evidence.grouping_digest: current[evidence]},
            ),
        )

    for cluster in family_components(
        (*historical, *(incoming - unsafe)), boundaries=quarantined
    ):
        if current.keys().isdisjoint(cluster):
            continue
        registered = {prior[e] for e in cluster if e in prior}
        witnesses = incoming.intersection(cluster)
        contacts = {quarantined[e] for e in cluster if e in quarantined}
        if len({(e.dataset, e.synthetic) for e in cluster if e not in quarantined}) > 1:
            # A source relabelled from synthetic to public (or vice versa)
            # cannot pin the provenance of its other, independent records.
            mislabeled.update(current[e] for e in witnesses)
            unsafe.update(witnesses)
        if (contacts or registered & restricted) and not (
            report_contact and registered
        ):
            blocked = True
        if not witnesses:
            continue

        neighbors = {group for group in contacts if group.isdisjoint(registered)}
        if len(registered) + len(neighbors) < 2:
            continue
        for path, families in _connecting_paths(cluster, witnesses, prior, quarantined):
            blocked = True
            unsafe.update(path)
            digests = {e.grouping_digest: current[e] for e in path}
            if any(digests.keys() <= group for group in refused):
                repeated.update(digests)
                continue
            _remember(
                db,
                _Conflict(
                    kind="family_link",
                    families=tuple(sorted(families)),
                    witnesses=digests,
                ),
            )

    # A usable ID, title, excerpt or alias can link two later revisions even
    # when an unrelated source prevents publication of the whole batch.
    # Retain every safe observation. Contested witnesses belong only in
    # family_conflicts so dismissing a false link really removes the edge.
    links = {
        e.grouping_digest: current[e]
        for e in incoming - unsafe
        if current[e] not in mislabeled
    }
    if links:
        db.executemany(
            "INSERT OR IGNORE INTO observed_links VALUES(?,?)", links.items()
        )
    rejection = None
    if repeated:
        rejection = "correct the dismissed family link before reimporting"
    elif blocked:
        rejection = "ambiguous overlap between registered families; review required"
    elif sealed_contact:
        rejection = "sealed family development contact reported; review required"
    if not report_contact:
        return LinkInspection(frozenset(), rejection)
    contested = unsafe | (current.keys() & quarantined.keys())
    accepted = {e for e in current.keys() - contested if current[e] not in mislabeled}
    disputed = repeated | {
        e.grouping_digest for e in contested if current[e] not in mislabeled
    }
    if disputed:
        accepted = _contact_sources(results, disputed, prior, historical, accepted)
    return LinkInspection(frozenset(accepted), rejection)
