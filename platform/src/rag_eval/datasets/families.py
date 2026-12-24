"""Conservative, deterministic source-family grouping before partitioning."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, StrictBool

from rag_eval.contracts.canonical import canonical_json

if TYPE_CHECKING:
    from rag_eval.datasets.public_import import (
        ImportedDocument,
        ProjectedSource,
        PublicSourceMetadata,
    )


AliasEdge = tuple[str, str]  # grouping digest, specifically asserted identifier
_MIN_SHINGLES = 6


def _words(text: str) -> str:
    return " ".join(
        re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    )


def _identity(text: str) -> str:
    # Includes arXiv-style 2301.01234v2 as well as explicit revision suffixes.
    name = unicodedata.normalize("NFKC", text).strip().casefold()
    return _words(
        re.sub(
            r"(?:[\s_.-]*(?:version|rev(?:ision)?|v)\s*\d+|\s*\(revised\))$", "", name
        )
    )


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_document_family(dataset: str, doc: ProjectedSource) -> bool:
    """A table/context identifier alone cannot establish report independence."""
    primary = _identity(doc.family_id or "")
    return primary not in {
        "",
        "unknown",
        "n a",
        "na",
        "none",
        "null",
        "unavailable",
    } and (dataset != "tatqa" or primary != _identity(doc.source_id))


class FamilyEvidence(BaseModel):
    """Private grouping inputs. No questions, annotations or split labels."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    dataset: Literal["qasper", "tatqa"]
    synthetic: StrictBool
    primary: str
    identifiers: tuple[str, ...]
    # Only asserted aliases can be detached. Source IDs, report IDs,
    # paragraph UIDs and content fingerprints are intrinsic observations.
    aliases: tuple[str, ...] | None = None
    title: str
    paragraphs: tuple[str, ...]

    @classmethod
    def from_document(
        cls,
        metadata: PublicSourceMetadata,
        doc: ProjectedSource,
        *,
        observation_only: bool = False,
    ) -> FamilyEvidence:
        dataset = metadata.dataset
        known = has_document_family(dataset, doc)
        if not known and not observation_only:
            raise ValueError("unknown document family; context-level exploration only")
        # Even a failed projection may carry a bridge. Incomplete identities
        # can signal an overlap but must never qualify a Release for admission.
        family = doc.family_id if known else doc.source_id
        primary = _identity(family)
        identifiers = {
            f"{dataset}:{key}" for key in map(_identity, (family, doc.source_id)) if key
        }
        if dataset == "tatqa":
            # Shared upstream paragraph UIDs link even short or revised excerpts.
            # Paragraph order is local to a context and cannot serve as a UID.
            identifiers.update(
                f"tatqa:paragraph:{uid.strip().casefold()}"
                for uid in doc.paragraph_uids
                if uid.strip()
            )
        aliases = {f"{dataset}:{key}" for key in map(_identity, doc.aliases) if key}
        lines = (doc.observed_content if observation_only else doc.content).splitlines()
        if (
            dataset == "qasper"
            and len(lines) > 1
            and _words(lines[0]) == _words(doc.title)
        ):
            lines = lines[1:]
        # Identical fiscal headers alone are not shared report excerpts.
        paragraphs = tuple(
            filter(
                None,
                (
                    ("| " if dataset == "tatqa" and " | " in line else "")
                    + _words(line)
                    for line in lines
                ),
            )
        )
        if not paragraphs and not observation_only:
            raise ValueError("missing document content for family verification")
        return cls(
            dataset=dataset,
            synthetic=metadata.synthetic,
            primary=f"{dataset}:{primary}",
            identifiers=tuple(sorted(identifiers)),
            aliases=tuple(sorted(aliases - identifiers)) or None,
            title=_identity(doc.title) if dataset == "qasper" else "",
            paragraphs=paragraphs,
        )

    @property
    def grouping_digest(self) -> str:
        return _hash("document-family/2\n" + canonical_json(self))

    def _shingle_lines(self) -> Iterator[tuple[int, list[str]]]:
        # A long sequence of identical accounting periods can swamp a small
        # table. Keep the first row in the exact digest, not the overlap test.
        header_seen = False
        for line, paragraph in enumerate(self.paragraphs):
            if paragraph.startswith("| ") and not header_seen:
                header_seen = True
                continue
            yield line, paragraph.removeprefix("| ").split()

    def shingles(self) -> Iterator[int]:
        terms = [word for _, words in self._shingle_lines() for word in words]
        for j in range(len(terms) - 2):
            yield int(_hash(" ".join(terms[j : j + 3]))[:16], 16)

    def matching_lines(self, overlap: set[int]) -> set[int]:
        """Locate reflowed quotes without losing prose sharing a short phrase."""
        covered = set()
        crossed = set()
        grams = list(self.shingles())
        for i, gram in enumerate(grams):
            if gram in overlap:
                # One edited word between matching trigrams still belongs
                # to the quote, even if the text was reflowed word by word.
                if i - 2 in covered and i - 1 not in covered:
                    covered.add(i - 1)
                    crossed.update((i - 1, i))
                covered.update((i, i + 1, i + 2))
                crossed.update((i + 1, i + 2))

        start = 0
        shared = set()
        for line, terms in self._shingle_lines():
            stop = start + len(terms)
            # Count word positions, including single-word lines in a reflow.
            # A phrase too short to identify a source on its own must be
            # connected to the quotation across a line break.
            if len(terms) - 2 >= _MIN_SHINGLES or start in crossed or stop in crossed:
                hits = sum(i in covered for i in range(start, stop))
                # Repeated words can dominate a line while contributing a
                # single distinct trigram to the document-level comparison.
                distinct = set(grams[start : max(start, stop - 2)])
                if 4 * hits >= 3 * len(terms) or (
                    len(distinct) >= _MIN_SHINGLES
                    and 4 * len(distinct & overlap) >= 3 * len(distinct)
                ):
                    shared.add(line)
            start = stop
        return shared

    def alias_edges(self, detached: frozenset[AliasEdge]) -> Iterable[AliasEdge]:
        if self.aliases:
            digest = self.grouping_digest
            for alias in self.aliases:
                if (digest, alias) not in detached:
                    yield digest, alias

    def excerpts(self) -> Iterable[str]:
        for paragraph in self.paragraphs:
            if not paragraph.startswith("| ") and len(paragraph.split()) >= 10:
                yield paragraph

    def fingerprints(self, detached: frozenset[AliasEdge]) -> Iterable[str]:
        yield from self.identifiers
        if detached:
            yield from (alias for _, alias in self.alias_edges(detached))
        else:
            yield from self.aliases or ()
        if self.title:
            yield "title:" + self.title
        if self.paragraphs:
            yield "content:" + _hash(" ".join(self.paragraphs))
        # Preserve long shared excerpts even if most surrounding text differs.
        for paragraph in self.excerpts():
            yield "excerpt:" + _hash(paragraph)


@dataclass(frozen=True)
class FamilyAssignments:
    by_release: dict[str, str]
    evidence: dict[str, tuple[FamilyEvidence, ...]]


class ShingleIndex:
    """Use one threshold and prefix index for grouping and quote isolation."""

    def __init__(self) -> None:
        self._index: dict[int, list[tuple[int, set[int]]]] = defaultdict(list)

    @staticmethod
    def _prefix(grams: set[int]) -> list[int]:
        # For >= 75% overlap of the larger trigram set, the lowest
        # floor(n/4)+1 hashes of both sets must intersect.
        if len(grams) < _MIN_SHINGLES:
            return []
        return sorted(grams)[: len(grams) // 4 + 1]

    def add(self, position: int, grams: set[int]) -> None:
        entry = position, grams
        for key in self._prefix(grams):
            self._index[key].append(entry)

    def matches(
        self, grams: set[int], *, connected: Callable[[int], bool] | None = None
    ) -> Iterator[tuple[int, set[int]]]:
        seen = set()
        for key in self._prefix(grams):
            for other, candidate in self._index.get(key, ()):
                if other in seen or (connected and connected(other)):
                    continue
                seen.add(other)
                required = 3 * max(len(grams), len(candidate))
                if 4 * min(len(grams), len(candidate)) >= required:
                    shared = grams & candidate
                    if 4 * len(shared) >= required:
                        yield other, shared


def family_components(
    evidence: Iterable[FamilyEvidence],
    *,
    boundaries: Iterable[FamilyEvidence] = (),
    detached: frozenset[AliasEdge] = frozenset(),
) -> Iterable[list[FamilyEvidence]]:
    """Group stable evidence, reporting contact with disputed links without merging through them.

    A boundary can be adjacent to several components. It is never a basis
    for joining those components, even when two outstanding reviews overlap.
    """
    nodes = tuple(dict.fromkeys(evidence))
    ordinary = len(nodes)
    nodes += tuple(dict.fromkeys(boundaries))
    contacts: set[tuple[int, int]] = set()
    parents = list(range(len(nodes)))
    keys: dict[str, int] = {}
    index = ShingleIndex()

    def root(position: int) -> int:
        while parents[position] != position:
            parents[position] = parents[parents[position]]
            position = parents[position]
        return position

    def connect(left: int, right: int) -> None:
        if left >= ordinary:
            contacts.add((right, left))
        else:
            parents[root(left)] = root(right)

    for i, item in enumerate(nodes):
        for key in item.fingerprints(detached):
            if key in keys:
                connect(i, keys[key])
            elif i < ordinary:
                keys[key] = i
        grams = set(item.shingles())
        for other, _ in index.matches(
            grams, connected=lambda p, current=i: root(current) == root(p)
        ):
            connect(i, other)
        if i < ordinary:
            index.add(i, grams)

    clusters: dict[int, list[FamilyEvidence]] = defaultdict(list)
    for i in range(ordinary):
        clusters[root(i)].append(nodes[i])
    for group, boundary in sorted({(root(i), j) for i, j in contacts}):
        clusters[group].append(nodes[boundary])
    return clusters.values()


def group_documents(
    documents: Iterable[tuple[PublicSourceMetadata, ImportedDocument]],
    history: Iterable[tuple[str, FamilyEvidence]],
    excluded_sources: Iterable[tuple[PublicSourceMetadata, ProjectedSource]],
    *,
    retained: Iterable[FamilyEvidence] = (),
    detached: frozenset[AliasEdge] = frozenset(),
) -> FamilyAssignments:
    """Assign one family to each component without rewriting frozen identities."""
    prior = {item: family for family, item in history}
    incoming = {
        doc.release_id: FamilyEvidence.from_document(metadata, doc)
        for metadata, doc in documents
    }
    excluded = (
        FamilyEvidence.from_document(metadata, doc)
        for metadata, doc in excluded_sources
    )
    current = tuple(dict.fromkeys((*incoming.values(), *excluded)))
    by_evidence = assign_families(current, prior, retained, detached=detached)
    evidence: dict[str, list[FamilyEvidence]] = defaultdict(list)
    for item in current:
        evidence[by_evidence[item]].append(item)
    return FamilyAssignments(
        by_release={key: by_evidence[item] for key, item in incoming.items()},
        evidence={family: tuple(items) for family, items in evidence.items()},
    )


def assign_families(
    current: Iterable[FamilyEvidence],
    prior: dict[FamilyEvidence, str],
    retained: Iterable[FamilyEvidence],
    *,
    detached: frozenset[AliasEdge] = frozenset(),
) -> dict[FamilyEvidence, str]:
    """Use one identity rule for verified contacts and publishable members."""
    by_evidence: dict[FamilyEvidence, str] = {}
    for cluster in family_components((*prior, *retained, *current), detached=detached):
        # Material provenance belongs to the whole family. Reformatting a
        # file or combining sources into another batch cannot change it.
        if len({(item.dataset, item.synthetic) for item in cluster}) != 1:
            raise ValueError(
                "one family cannot represent two datasets or material kinds"
            )
        registered = {prior[item] for item in cluster if item in prior}
        if len(registered) > 1:
            raise ValueError(
                "ambiguous overlap between registered families; review required"
            )
        family = (
            next(iter(registered))
            if registered
            else "family-" + _hash(min(item.primary for item in cluster))
        )
        by_evidence.update((item, family) for item in cluster)
    return by_evidence
