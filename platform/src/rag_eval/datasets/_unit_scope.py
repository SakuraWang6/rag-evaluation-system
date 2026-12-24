"""Resolve source-level unit exceptions from table coordinates, never from Gold."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

_EXCEPT = re.compile(r"\bexcept(?:\s+for)?\b", re.IGNORECASE)
_PER_SHARE = re.compile(
    r"(?:per[ -]share|earnings per share|eps)(?:\s+(?:data|amounts?|figures?))?",
    re.IGNORECASE,
)
_OVERRIDE = re.compile(
    r"(.+?)(?:\s+(?:in|are in|is in|expressed in|stated in)\s+|\s*[:=(（]\s*)(.+)",
    re.IGNORECASE,
)


def _name(text: str) -> str:
    return " ".join(text.casefold().strip(" ,;.").split())


@dataclass(frozen=True, slots=True)
class Declaration:
    """Distinct selected clauses from one heading need distinct parsing results."""

    default: str
    override: str = ""
    scope: Literal["default", "override", "ambiguous"] = "default"

    @property
    def selected(self) -> str:
        return self.override if self.scope == "override" else self.default


def declaration(
    text: str, active: frozenset[str], available: frozenset[str]
) -> Declaration:
    """Select the default only when an exception provably concerns another item."""
    split = _EXCEPT.search(text)
    if not split:
        return Declaration(text)

    default = text[: split.start()].rstrip(" ,;")
    clause = " ".join(text[split.end() :].strip(" ,;.").split())
    # Preserve the enclosing title's unit expression, e.g. "(USD millions,
    # except ...)", independently of parentheses around the override itself.
    for opening, closing in (("(", ")"), ("（", "）"), ("[", "]")):
        if default.count(opening) > default.count(closing) and clause.endswith(closing):
            default += closing
            clause = clause[:-1].strip()
    match = _OVERRIDE.fullmatch(clause)
    target = _name(match[1] if match else clause)
    override = match[2].rstrip(" )）]") if match else ""
    if target in active and override:
        return Declaration(default, override, "override")
    # Ordinary totals can ignore a per-share exception. A named exception
    # can be ignored only when it belongs to another known row or column.
    # Keep its full text so the unit parser still checks for a second clause.
    if _PER_SHARE.fullmatch(target) or (
        active and target in available and target not in active
    ):
        return Declaration(default, override)
    return Declaration(default, scope="ambiguous")


def axis_names(labels: Iterable[str]) -> frozenset[str]:
    return frozenset(name for label in labels if (name := _name(label)))
