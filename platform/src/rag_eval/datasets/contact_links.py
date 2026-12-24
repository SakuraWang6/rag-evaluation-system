"""Determine which claims about previously exposed material need separate review.

The registry keeps its original grouping inputs. Only the asserted alias edges
in a decision can be separated from an exposed source. Intrinsic evidence
and independent branches always use the same rules as suite admission.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from rag_eval.datasets.families import AliasEdge, FamilyEvidence, family_components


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
