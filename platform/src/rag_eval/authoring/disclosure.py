"""Shared direct-answer check for editable proposals and frozen Gold."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_CUE = re.compile(
    r"(?:\b(?:hint|answer|solution)(?:\s+is)?|提示(?:金额|数值)?|答案|正确选项|结果)"
    r"""\s*(?:为|是|如下)?\s*[:=]?[\s'"“‘(\[【「『_*`]*$"""
)
_END_OF_HINT = re.compile(r"""[\s'"”’)\]】」』_*`]*(?:$|[。.!?,;、])""")
_LIST_BULLET = re.compile(r"(?<=\n)[ \t]*[-*+•][ \t]+")


def _normalized(value: str) -> str:
    folded = unicodedata.normalize("NFKC", value).casefold().strip()
    # Do not parse a Chinese clause separator as part of a previous number.
    # Keep thousands groups intact, including full-width ones.
    return re.sub(r"(?<=\d),(?!\d{3}(?!\d))", "、", folded)


def _contains(question: str, value: str) -> bool:
    if not value:
        return False
    # Match a complete value. A different number ending in the same digits,
    # another currency code or an acronym inside a word is not a direct hint.
    left = r"(?<![a-z0-9])" if re.match("[a-z0-9]", value[0]) else ""
    right = r"(?![a-z0-9])" if re.match("[a-z0-9]", value[-1]) else ""
    if value[0].isdigit():
        left += r"(?<!\d[.,])"
    if value[-1].isdigit():
        right += r"(?![.,]\d)"
    expression = r"\s*".join(re.escape(word) for word in value.split())
    # A short label or number needs an explicit cue and a complete hint.
    # "提示：17 日的报告" and "提示：17 million EUR" do not disclose 17 USD.
    short = len(value) == 1 or (len(value) == 2 and value.isdecimal())
    for match in re.finditer(left + expression + right, question):
        prefix = question[: match.start()]
        if value[0].isdigit() and prefix.rstrip().endswith(("-", "−")):
            continue
        if not short or (
            _CUE.search(prefix) and _END_OF_HINT.match(question, match.end())
        ):
            return True
    return False


def disclosed_answers(
    question: str,
    canonical: str | list[str] | tuple[str, ...] | None,
    accepted_values: Iterable[str],
    unit: str | None,
) -> list[str]:
    """Return the exact registered values for the reviewer's gate details."""
    if not canonical:
        return []
    values = (canonical,) if isinstance(canonical, str) else canonical
    # A line-initial Markdown bullet followed by whitespace is distinct from
    # a minus in the same clause or a sign attached directly to the digits.
    normalized = _LIST_BULLET.sub("", _normalized(question))
    matches = []
    for original in dict.fromkeys((*values, *accepted_values)):
        value = _normalized(original)
        if _contains(normalized, value) or (
            unit
            and value.isdecimal()
            and _contains(normalized, f"{value} {_normalized(unit)}")
        ):
            matches.append(original)
    return matches
