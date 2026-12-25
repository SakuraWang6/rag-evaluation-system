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
from rag_eval.datasets.contact_links import (
    contact_boundaries,
    independent_bodies,
    independent_sources,
    quoted_originals,
    separate_observations,
)
from rag_eval.datasets.families import AliasEdge, FamilyEvidence, family_components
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
CREATE TABLE quoted_contacts(
    grouping_digest TEXT PRIMARY KEY, import_digest TEXT NOT NULL,
    original_digest TEXT NOT NULL REFERENCES family_evidence
);
"""


def install_review_guards(db: sqlite3.Connection) -> None:
    for table in (
        "family_conflicts",
        "family_reviews",
        "observed_links",
        "quoted_contacts",
    ):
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
    alias_edges: tuple[AliasEdge, ...] = ()
    # A bridge cannot merge already registered families while its
    # independent original remains subject to development contact.
    isolated: bool = False
    # Source grouping digest -> pinned import containing that precise observation.
    witnesses: dict[_Digest, _Digest] = Field(min_length=1)
    # Only the verified subset which independently extends a single
    # registration. Never replay the whole disputed witness as a link.
    retained_aliases: dict[_Digest, tuple[str, ...]] = Field(default_factory=dict)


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
    incidents: list[FamilyConflict],
) -> tuple[FamilyEvidence, ...]:
    # A report can follow an ordinary observation of the same bytes.
    # Keep both records auditable. Only the independent original may join
    # families once the full witness has been identified as a quotation.
    rows = db.execute("""
        SELECT c.grouping_digest,c.import_digest,e.payload
        FROM quoted_contacts c JOIN family_evidence e
        ON e.grouping_digest=c.original_digest
    """).fetchall()
    quotes = {key: pin for key, pin, _ in rows}
    bodies = {key: FamilyEvidence.model_validate_json(raw) for key, _, raw in rows}
    separated = {
        item: bodies[item.grouping_digest]
        for item in _load_links(formal, quotes, load=load)
    }
    observations = _load_links(
        formal, dict(db.execute("SELECT * FROM observed_links")), load=load
    )
    projections = {
        key: (item.finding.witnesses[key], aliases)
        for item in incidents
        for key, aliases in item.finding.retained_aliases.items()
        if key not in quotes
    }
    if not projections:
        return separate_observations(observations, separated)
    references = {key: pin for key, (pin, _) in projections.items()}
    branches = []
    detached = detached_aliases(incidents)
    for item in _load_links(formal, references, load=load):
        _, aliases = projections[item.grouping_digest]
        if not aliases or not set(aliases).issubset(item.aliases or ()):
            raise ValueError("family branch absent from pinned import")
        # Evaluate each edge under its *original* witness digest. Rewriting
        # the aliases first would give a dismissed edge a new identity.
        active = tuple(a for a in aliases if (item.grouping_digest, a) not in detached)
        if active:
            branches.append(item.model_copy(update={"aliases": active}))
    return separate_observations((*observations, *branches), separated)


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
    detached: frozenset[AliasEdge],
) -> dict[FamilyEvidence, set[str]]:
    # Boundaries touch but never join historical components. In particular a
    # direct A--B bridge must not drag an unrelated A--new alias into its review.
    adjacent: dict[FamilyEvidence, set[str]] = {}
    if len(set(prior.values())) >= 2 and len(incoming) > 1:
        for cluster in family_components(
            historical, boundaries=incoming, detached=detached
        ):
            families = {prior[e] for e in cluster if e in prior}
            for witness in incoming.intersection(cluster):
                adjacent.setdefault(witness, set()).update(families)
    return {e: families for e, families in adjacent.items() if len(families) > 1}


def _connecting_paths(
    cluster: list[FamilyEvidence],
    witnesses: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    quarantined: dict[FamilyEvidence, frozenset[str]],
    detached: frozenset[AliasEdge],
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
        for group in family_components(
            (*stable, *selected), boundaries=boundaries, detached=detached
        ):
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
    detached: frozenset[AliasEdge]
    quotes: dict[FamilyEvidence, tuple[str, FamilyEvidence]]
    retained: tuple[FamilyEvidence, ...]


def detached_aliases(incidents: list[FamilyConflict]) -> frozenset[AliasEdge]:
    # A witness of an inter-family dispute cannot participate in grouping
    # even before adjudication. Its original content can still be exposed.
    return frozenset(
        edge
        for item in incidents
        if item.status == "false_link" or item.finding.isolated
        for edge in item.finding.alias_edges
    )


def _report_contact(
    db: sqlite3.Connection,
    current: dict[FamilyEvidence, str],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    incidents: list[FamilyConflict],
    detached: frozenset[AliasEdge],
    contested: set[FamilyEvidence],
    quotes: dict[FamilyEvidence, FamilyEvidence] | None = None,
) -> bool:
    """Only explicit contact reports can open development incidents."""
    sealed = {
        key
        for (key,) in db.execute(
            "SELECT family_key FROM document_families WHERE split='sealed_test'"
        )
    }
    if not sealed:
        return False
    dismissed = {
        entry.finding.digest: entry.review.digest
        for entry in incidents
        if entry.finding.kind == "development_contact"
        and entry.review
        and entry.status == "false_link"
    }
    # Previously isolated witnesses may now form a new development family.
    # Their pending incident remains authoritative on an identical retry.
    supplied = {e.grouping_digest for e in current}
    disputed = any(
        entry.finding.kind == "development_contact"
        and entry.status != "false_link"
        and not entry.finding.witnesses.keys().isdisjoint(supplied)
        for entry in incidents
    )
    for contact in contact_boundaries(
        set(current), prior, historical, sealed, detached, contested, quotes or {}
    ):
        disputed = True
        finding = _Conflict(
            kind="development_contact",
            families=(contact.family,),
            alias_edges=contact.edges,
            isolated=contact.isolated,
            witnesses={e.grouping_digest: current[e] for e in contact.sources},
        )
        # A second pass may have cut some of this very report's
        # disputed edges. A narrower explanation of the same exposure
        # does not create another obligation. Never suppress a new pin,
        # a newly discovered path or a report after dismissal.
        if any(
            entry.status != "false_link"
            and entry.finding.kind == finding.kind
            and entry.finding.families == finding.families
            and entry.finding.witnesses == finding.witnesses
            and set(finding.alias_edges) <= set(entry.finding.alias_edges)
            for entry in incidents
        ):
            continue
        while finding.digest in dismissed:
            finding = finding.model_copy(
                update={"previous_dismissal": dismissed[finding.digest]}
            )
        _remember(db, finding)
    return disputed


def released_contact_sources(
    db: sqlite3.Connection,
    formal: FormalDatasetReleaseService,
    item: FamilyConflict,
    prior: dict[FamilyEvidence, str],
    retained: tuple[FamilyEvidence, ...],
    incidents: list[FamilyConflict],
) -> frozenset[FamilyEvidence]:
    """Check links observed since filing before releasing an alias boundary."""
    evidence = _load_links(formal, item.finding.witnesses)
    current = {e: item.finding.witnesses[e.grouping_digest] for e in evidence}
    _report_contact(
        db,
        current,
        prior,
        set(prior).union(retained),
        incidents,
        detached_aliases(incidents),
        set(),
    )
    return frozenset(evidence)


def inspect_links(
    db: sqlite3.Connection,
    formal: FormalDatasetReleaseService,
    results: tuple[PublicImportResult, ...],
    prior: dict[FamilyEvidence, str],
    retained: tuple[FamilyEvidence, ...],
    *,
    report_contact: bool,
    incidents: list[FamilyConflict],
    detached: frozenset[AliasEdge],
) -> LinkInspection:
    """Inspect verified inputs under BEGIN IMMEDIATE, before any admission writes."""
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
    reported = current.copy() if report_contact else {}
    originals = {}
    bodies = {}
    if report_contact:
        # An older development copy of the reporting source is not a
        # citation target. Its presence must not hide a new quotation or
        # prevent the new revision from contributing additional aliases.
        subjects = {e.primary for e in reported}
        developed = {
            row[0] for row in db.execute("SELECT family_key FROM development_contacts")
        }
        background = {
            e for e in prior if e.primary not in subjects or prior[e] not in developed
        }
        background.update(e for e in retained if e.primary not in subjects)
        originals = quoted_originals(set(reported), prior, background, detached)
        bodies = independent_bodies(originals, background, detached)
        if bodies:
            retained = separate_observations(retained, bodies)
            historical = set(prior).union(retained)
        # Re-evaluate actual contact after a decision, without presenting
        # our own isolated witness as a new bridge on a retry.
        known = {
            key for (key,) in db.execute("SELECT grouping_digest FROM quoted_contacts")
        }
        for item in reported:
            if item.grouping_digest in known:
                del current[item]

    # A corrected source can be submitted. The exact witness dismissed by a
    # custodian cannot be reintroduced under another suite or import name.
    by_digest = {e.grouping_digest: e for e in current}
    repeated = {key for group in refused if group <= by_digest.keys() for key in group}
    for key in repeated:
        del current[by_digest[key]]

    incoming = current.keys() - historical - quarantined.keys()
    disputed_witnesses = current.keys() & quarantined.keys()
    blocked = bool(disputed_witnesses)
    # An exposed original already belongs to its separate component.
    # Touching that component cannot establish a new path between the old
    # registrations merely by touching the original witness again.
    isolated = {
        digest
        for item in incidents
        if item.finding.isolated
        for digest in item.finding.witnesses
    }
    quarantined = {
        e: groups
        for e, groups in quarantined.items()
        if e.grouping_digest not in isolated
    }
    unsafe: set[FamilyEvidence] = set()
    mislabeled: set[FamilyEvidence] = set()

    disputes = []
    direct = _direct_links(prior, historical, incoming, detached)
    for evidence, families in direct.items():
        blocked = True
        unsafe.add(evidence)
        disputes.append(({evidence.grouping_digest: current[evidence]}, families))

    for cluster in family_components(
        (*historical, *(incoming - unsafe)), boundaries=quarantined, detached=detached
    ):
        if current.keys().isdisjoint(cluster):
            continue
        registered = {prior[e] for e in cluster if e in prior}
        witnesses = incoming.intersection(cluster)
        contacts = {quarantined[e] for e in cluster if e in quarantined}
        if len({(e.dataset, e.synthetic) for e in cluster if e not in quarantined}) > 1:
            # A source relabelled from synthetic to public (or vice versa)
            # cannot pin the provenance of its other, independent records.
            mislabeled.update(witnesses)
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
        for path, families in _connecting_paths(
            cluster, witnesses, prior, quarantined, detached
        ):
            blocked = True
            unsafe.update(path)
            digests = {e.grouping_digest: current[e] for e in path}
            if any(digests.keys() <= group for group in refused):
                repeated.update(digests)
                continue
            disputes.append((digests, families))

    # A usable ID, title, excerpt or alias can link two later revisions even
    # when an unrelated source prevents publication of the whole batch.
    # Retain every safe observation. Contested witnesses belong only in
    # family_conflicts so dismissing a false link really removes the edge.
    # A provenance conflict invalidates an import as a source of new aliases.
    # Independent reports of actual contact still survive below.
    suspect_imports = {current[e] for e in mislabeled}
    safe = {
        e
        for e in incoming - unsafe - originals.keys()
        if current[e] not in suspect_imports
    }
    links = {e.grouping_digest: current[e] for e in safe}
    if disputes:
        candidates = {
            e
            for e in unsafe - originals.keys()
            if e.aliases and current[e] not in suspect_imports
        }
        branches = independent_sources(
            candidates, prior, historical, safe, detached, registered_only=True
        )
        retained_aliases = {
            e.grouping_digest: source.aliases for e, source in branches.items()
        }
        for witnesses, families in disputes:
            _remember(
                db,
                _Conflict(
                    kind="family_link",
                    families=tuple(sorted(families)),
                    witnesses=witnesses,
                    retained_aliases={
                        k: retained_aliases[k]
                        for k in witnesses.keys() & retained_aliases.keys()
                    },
                ),
            )
    if links:
        db.executemany(
            "INSERT OR IGNORE INTO observed_links VALUES(?,?)", links.items()
        )
    contested = (
        unsafe
        | disputed_witnesses
        | (reported.keys() - current.keys())
        | originals.keys()
    )
    sealed_contact = report_contact and _report_contact(
        db, reported, prior, historical, incidents, detached, contested, originals
    )
    rejection = None
    if repeated:
        rejection = "correct the dismissed family link before reimporting"
    elif blocked:
        rejection = "ambiguous overlap between registered families; review required"
    elif sealed_contact:
        rejection = "sealed family development contact reported; review required"
    if not report_contact:
        return LinkInspection(frozenset(), rejection, detached, {}, retained)
    accepted = current.keys() - contested - originals.keys()
    disputed = (contested - mislabeled - originals.keys()) | set(bodies.values())
    quotes = {}
    if disputed:
        detached = detached_aliases(conflicts(db))
        sources = independent_sources(disputed, prior, historical, accepted, detached)
        accepted.update(sources.values())
        quotes = {
            item: (reported[item], sources[source])
            for item, source in bodies.items()
            if source in sources
        }
    return LinkInspection(
        frozenset(accepted),
        rejection,
        detached,
        quotes,
        retained,
    )
