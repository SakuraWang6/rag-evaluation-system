"""Determine which claims about previously exposed material need separate review.

Keep each complete witness for review. A claim about an alias or a quoted
passage must not carry the reporting document's own exposure into another
family. Admission and exposure use the same family matching rules.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from rag_eval.datasets.families import (
    AliasEdge,
    FamilyEvidence,
    ShingleIndex,
    family_components,
)


@dataclass(frozen=True)
class ContactBoundary:
    family: str
    sources: set[FamilyEvidence]
    edges: tuple[AliasEdge, ...] = ()
    isolated: bool = False


def contact_groups(
    cluster: list[FamilyEvidence],
    witnesses: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    sealed: set[str],
    detached: frozenset[AliasEdge],
    contested: set[FamilyEvidence],
) -> Iterator[ContactBoundary]:
    """Separate reported originals from all registered families in one pass.

    Intrinsic IDs and content never detach. An alias may point in either
    direction or arrive through an older observation. A branch touching two
    families has two reviewable boundaries, with the branch itself intact.
    """
    links = {edge: e for e in cluster for edge in e.alias_edges(detached)}
    cores: dict[str, set[FamilyEvidence]] = {}
    for group in family_components(cluster, detached=detached.union(links)):
        for family in {prior[e] for e in group if e in prior}:
            cores.setdefault(family, set()).update(group)

    # A registered paper may itself supply the disputed alias. Its own
    # identity is already known, but contact with a different sealed paper
    # still needs a decision, even if the registration link is dismissed.
    bridges = witnesses & contested & set().union(*cores.values())
    if bridges:
        for group in family_components(
            set(cluster) - contested, boundaries=bridges, detached=detached
        ):
            for family in {prior[e] for e in group if e in prior} & sealed:
                if exposed := bridges.intersection(group) - cores[family]:
                    yield ContactBoundary(family, exposed)

    cuts: dict[AliasEdge, set[str]] = {}
    for family, core in cores.items():
        if family in sealed and (direct := witnesses & core):
            yield ContactBoundary(family, direct)
        named = {key for e in core for key in e.identifiers}
        named.update(edge[1] for edge, e in links.items() if e in core)
        outside = {key for e in cluster if e not in core for key in e.identifiers}
        for edge, e in links.items():
            targets = outside if e in core else named
            if edge[1] in targets:
                cuts.setdefault(edge, set()).add(family)

    for branch in family_components(cluster, detached=detached.union(cuts)):
        sources = witnesses.intersection(branch)
        if not sources or any(e in prior for e in branch):
            continue
        keys = {key for e in branch for key in e.identifiers}
        edges: dict[str, list[AliasEdge]] = {}
        for edge, families in cuts.items():
            if links[edge] in branch or edge[1] in keys:
                for family in families:
                    edges.setdefault(family, []).append(edge)
        for family in edges.keys() & sealed:
            yield ContactBoundary(
                family,
                sources,
                tuple(sorted(edges[family])),
                not contested.isdisjoint(branch),
            )


def contact_boundaries(
    current: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    sealed: set[str],
    detached: frozenset[AliasEdge],
    contested: set[FamilyEvidence],
    quotes: dict[FamilyEvidence, FamilyEvidence],
) -> Iterator[ContactBoundary]:
    """Review both the full document and its independent body.

    A shared passage can hide an alias in either direction. Removing it can
    also uncover a content match with a third family. Attribute every such
    contact to the original witness, never to a generated document.
    """
    groups: dict[tuple[str, frozenset[FamilyEvidence]], set[AliasEdge]] = {}
    isolated = set()
    views = [current]
    owners = {v: k for k, v in quotes.items()}
    digests = {v.grouping_digest: k.grouping_digest for k, v in quotes.items()}
    if quotes:
        views.append((current - quotes.keys()) | owners.keys())
    for view in views:
        for cluster in family_components(historical | view, detached=detached):
            witnesses = view.intersection(cluster)
            if not witnesses or not any(prior.get(e) in sealed for e in cluster):
                continue
            for contact in contact_groups(
                cluster, witnesses, prior, sealed, detached, contested | owners.keys()
            ):
                sources = frozenset(owners.get(e, e) for e in contact.sources)
                key = contact.family, sources
                if contact.isolated or not sources.isdisjoint(quotes):
                    isolated.add(key)
                groups.setdefault(key, set()).update(
                    (digests.get(digest, digest), name)
                    for digest, name in contact.edges
                )
    for (family, sources), edges in groups.items():
        yield ContactBoundary(
            family, set(sources), tuple(sorted(edges)), (family, sources) in isolated
        )


def quoted_originals(
    reported: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    detached: frozenset[AliasEdge],
) -> dict[FamilyEvidence, FamilyEvidence]:
    """Preserve the reporting document independently of borrowed evidence.

    A quotation can connect one or more frozen originals. Review the complete
    witness against those families, but never use the quotation to assign
    the reporting document to their pool. Previously observed copies of the
    witness itself must not count as an independent source of the quote.
    """
    if not reported or not prior:
        return {}
    registered = {
        item
        for cluster in family_components(historical, detached=detached)
        if any(item in prior for item in cluster)
        for item in cluster
    }
    ids = {key for item in registered for key in item.identifiers}
    passages = {paragraph for item in registered for paragraph in item.excerpts()}
    contents = {(item.dataset, item.paragraphs) for item in registered}
    index = ShingleIndex()
    for position, source in enumerate(registered):
        index.add(position, set(source.shingles()))
    originals = {}
    for item in reported:
        # A second observation of the very same original is a direct contact,
        # including when only its material label has changed.
        if item.primary in ids or (item.dataset, item.paragraphs) in contents:
            continue
        shared = {i for i, p in enumerate(item.paragraphs) if p in passages}
        # The same long quote can be reflowed or lightly edited. Use exactly
        # the near-duplicate evidence accepted by family_components, retaining
        # independent lines such as the reporting paper's short abstract.
        near = False
        for _, overlap in index.matches(set(item.shingles())):
            near = True
            shared.update(item.matching_lines(overlap))
        uids = {k for k in item.identifiers if k.startswith("tatqa:paragraph:")}
        shared_ids = uids & ids
        # Even if no single line can be isolated, preserve the source ID.
        # independent_bodies verifies the remaining content separately.
        if not (shared or shared_ids or near):
            continue
        originals[item] = item.model_copy(
            update={
                "identifiers": tuple(
                    k for k in item.identifiers if k not in shared_ids
                ),
                "paragraphs": tuple(
                    p for i, p in enumerate(item.paragraphs) if i not in shared
                ),
            }
        )
    return originals


def independent_bodies(
    originals: dict[FamilyEvidence, FamilyEvidence],
    historical: set[FamilyEvidence],
    detached: frozenset[AliasEdge],
) -> dict[FamilyEvidence, FamilyEvidence]:
    """Preserve novel source keys, leaving shared claims with their reviews."""
    if not originals:
        return {}
    known = {key for item in historical for key in item.identifiers}
    titles = {item.title for item in historical if item.title}
    # Look for exact and near-duplicate prose without relying on names or
    # aliases. Even a short abstract may belong to a different sealed source.
    content = {
        e: e.model_copy(update={"identifiers": (), "aliases": None, "title": ""})
        for e in originals.values()
    }
    probes = set(content.values())
    shared = {
        e
        for group in family_components(historical, boundaries=probes, detached=detached)
        for e in group
        if e in probes
    }
    return {
        raw: e.model_copy(
            update={
                "identifiers": tuple(key for key in e.identifiers if key not in known),
                "title": "" if e.title in titles else e.title,
                "paragraphs": () if content[e] in shared else e.paragraphs,
            }
        )
        for raw, e in originals.items()
    }


def separate_observations(
    observations: tuple[FamilyEvidence, ...],
    quotes: dict[FamilyEvidence, FamilyEvidence],
) -> tuple[FamilyEvidence, ...]:
    """Apply exactly the same quotation cuts to earlier observed revisions.

    An alias edit or extra paragraph changes the grouping digest. Keeping
    the old quotation intact would silently reconnect the reviewed families.
    Retain evidence from independent parts of every revision.
    """
    if not quotes:
        return observations
    by_id: dict[str, list[tuple[FamilyEvidence, FamilyEvidence]]] = {}
    for raw, body in quotes.items():
        by_id.setdefault(raw.primary, []).append((raw, body))
    revised = []
    for item in observations:
        if item in quotes:
            continue
        for raw, body in by_id.get(item.primary, ()):
            omitted = set(raw.paragraphs).difference(body.paragraphs)
            shared = {i for i, p in enumerate(item.paragraphs) if p in omitted}
            if omitted:
                # This revision can predate a reflow or correction to the
                # quotation. Strip only material from that same source.
                cited = tuple(p for p in raw.paragraphs if p in omitted)
                quote = raw.model_copy(update={"paragraphs": cited})
                shared.update(item.matching_lines(set(quote.shingles())))
            ignored = set(raw.identifiers).difference(body.identifiers)
            item = item.model_copy(
                update={
                    "paragraphs": tuple(
                        p for i, p in enumerate(item.paragraphs) if i not in shared
                    ),
                    "identifiers": tuple(
                        k for k in item.identifiers if k not in ignored
                    ),
                    "title": body.title if item.title == raw.title else item.title,
                }
            )
        revised.append(item)
    return tuple(revised)


def independent_sources(
    disputed: set[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    historical: set[FamilyEvidence],
    accepted: set[FamilyEvidence],
    detached: frozenset[AliasEdge],
    *,
    registered_only: bool = False,
) -> dict[FamilyEvidence, FamilyEvidence]:
    """Strip disputed links, checking the remaining branches together.

    Ordinary observations can extend a known family. An explicit report
    must also retain its own previously unregistered original.
    """
    named = {
        key
        for group in family_components(historical, detached=detached)
        if any(e in prior for e in group)
        for e in group
        for key in (*e.identifiers, *(alias for _, alias in e.alias_edges(detached)))
    }
    originals = {}
    for e in disputed:
        kept = tuple(key for _, key in e.alias_edges(detached) if key not in named)
        if not registered_only or kept:
            originals[e] = e.model_copy(update={"aliases": kept or None})
    if not originals:
        return {}

    usable = set()
    for cluster in family_components(
        historical | accepted | set(originals.values()), detached=detached
    ):
        families = {prior[e] for e in cluster if e in prior}
        if registered_only and not families:
            continue
        if len(families) <= 1 and len({(e.dataset, e.synthetic) for e in cluster}) == 1:
            usable.update(cluster)
    return {e: source for e, source in originals.items() if source in usable}
