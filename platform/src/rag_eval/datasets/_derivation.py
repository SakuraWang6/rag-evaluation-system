"""Exact arithmetic for the small, reviewable subset of TAT-QA derivations."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction

from rag_eval.contracts import currency
from rag_eval.contracts.currency import compatible_currencies
from rag_eval.datasets._public_docx import ImportIssue
from rag_eval.datasets._unit_scope import Declaration

_LITERAL = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_TOKEN = re.compile(rf"\s*({_LITERAL}|[()+*/-])")
_PRECEDENCE = {"+": 1, "-": 1, "*": 2, "/": 2}
_OPERATION = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
}
_WITNESS = re.compile(
    rf"(?<![a-zA-Z0-9.+-])(?<!\d,)([+-]?{_LITERAL})(?![a-zA-Z0-9]|[.,]\d)"
)
_PERCENT = re.compile(
    r"(?:[%％]|\b(?:pct|percent(?:age)?|per\s+cent)\b)", re.IGNORECASE
)
_POINTS = re.compile(
    r"\b(?:bps?|pp|basis\s+points?|percent(?:age)?\s+points?)\b|个百分点|基点",
    re.IGNORECASE,
)
PERCENTAGE_POINTS = "percentage points"
BASIS_POINTS = "basis points"
POINT_UNITS = frozenset({PERCENTAGE_POINTS, BASIS_POINTS})
_DENOMINATOR = re.compile(
    r"(?:/|per\b|each\b|(?:for each|a|an)\s+(?:[a-z]+ )?[a-z]+\b|每)", re.IGNORECASE
)
_RATE_PREFIX = re.compile(
    r"(?:\b(?:per|each)[ -](?:[a-z]+[ -])?[a-z]+|/\s*[a-z]+|\beps|每股)"
    r"(?:\s+(?:is|was|of))?\s*[:=]?\s*$",
    re.IGNORECASE,
)
_RATIO = re.compile(r"\b(?:rates?|ratios?|proportions?|margins?)\b", re.IGNORECASE)
_DENOMINATOR_LABEL = re.compile(
    r"\b(?:per\s+(?!cent\b)|each\s+)[a-z]+|/\s*[a-z]+|"
    r"\b(?:(?:exchange|fx|conversion)\s+rates?|eps|a (?:diluted |common )?share)\b|每股|汇率",
    re.IGNORECASE,
)
_CURRENCY_CODE = rf"USD[A-Za-z_]*|{currency.CODE_PATTERN}"
_CURRENCY = (
    rf"(?<![A-Za-z])(?:{_CURRENCY_CODE})(?![A-Za-z])|"
    rf"(?<![A-Za-z])(?:[a-z]{{1,3}})?\$|[€£¥￥₹]|{currency.CJK_PATTERN}"
)
_SCALE = (
    r"['’]?(\b(?:thousand|million|billion|trillion|mn|bn|tn)(?=s?\b)|"
    r"(?<![\d,.])(?:000){1,4}(?=s?\b)|万亿|十亿|千万|百万|千|万|亿)s?"
)
_SCALE_WORD = re.compile(_SCALE, re.IGNORECASE)
_SHORT_SCALES = {"k": "thousand", "m": "million", "b": "billion"}
_SHORT_SCALE = re.compile(r"\b[kmb]\b", re.IGNORECASE)
_SCALE_FACTORS = {
    spelling: scale
    for power, scale in enumerate(
        ("ones", "thousand", "million", "billion", "trillion")
    )
    for spelling in (str(1000**power), f"{1000**power:,}")
}
_ABBREVIATIONS = {
    "mn": "million",
    "bn": "billion",
    "tn": "trillion",
    "000": "thousand",
    "000000": "million",
    "000000000": "billion",
    "000000000000": "trillion",
    "千": "thousand",
    "百万": "million",
    "十亿": "billion",
    "万亿": "trillion",
}
_COMPACT_PREFIX = re.compile(rf"(?<![A-Za-z])(?:{_CURRENCY_CODE})(?=\d)", re.IGNORECASE)
_COMPACT_SUFFIX = re.compile(
    rf"(?<=\d)\s*(thousands?|millions?|billions?|trillions?|mn|bn|tn|[kmb]|bps?|pp|pct|{_CURRENCY_CODE})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_MONEY = rf"{_CURRENCY}|\b{currency.NAME_PATTERN}\b|\brupees?\b"
_MONEY_WORD = re.compile(_MONEY, re.IGNORECASE)
# Code-shaped tokens are possible units only in a denomination position.
# Do not treat an arbitrary acronym elsewhere in a paragraph as a currency.
_CODE = r"(?<![A-Za-z0-9_])(?-i:[A-Z]{3})(?![A-Za-z0-9_])"
_CODE_WORD = re.compile(_CODE)
_CODE_LEFT = re.compile(rf"(?:\d|\b(?:in|of)|{_SCALE}|[(（\[])\s*$", re.IGNORECASE)
_CODE_RIGHT = re.compile(rf"\s*(?:\d|{_SCALE}|[)）\]])", re.IGNORECASE)
_FACTOR = re.compile(
    r"(?<![A-Za-z0-9,.])(?P<times>[x×]\s*)?"
    r"(?P<factor>1(?:(?:000){1,4}|(?:,000){1,4}|(?:[ \u00a0\u202f]000){1,4}))"
    r"(?P<plural>['’]?s)?(?![A-Za-z0-9]|[.,]\d)",
    re.IGNORECASE,
)
_IN_FACTOR = re.compile(rf"\bin\s+(?:(?:{_MONEY})\s*)?$", re.IGNORECASE)
_WRAPPED_FACTOR = re.compile(rf"(?:{_MONEY})\s*[(（\[]\s*$", re.IGNORECASE)
_SHORT_SCALE_LEFT = re.compile(
    rf"(?:(?:{_MONEY})\s*[(（\[]?|(?:[(（\[]|\b(?:units?|amounts?|expressed|denominated)|\d)\s*in)\s*$",
    re.IGNORECASE,
)
_SHORT_SCALE_RIGHT = re.compile(rf"\s*(?:of\s+)?(?:{_MONEY})", re.IGNORECASE)
_UNIT = rf"(?P<unit>{_MONEY}|{_SCALE}|{_POINTS.pattern}|{_PERCENT.pattern}|{_CODE})"
_UNIT_BEFORE = re.compile(rf"{_UNIT}\s*$", re.IGNORECASE)
_UNIT_AFTER = re.compile(rf"^\s*{_UNIT}", re.IGNORECASE)
_UNIT_WRAPPER = re.compile(r"[(（\[]([^()（）\[\]]+)[)）\]]")
_UNIT_JOIN = re.compile(r"[-‐‑–](?=\s*[a-z%％$€£¥￥₹])", re.IGNORECASE)
_AMOUNT_REQUEST = re.compile(
    rf"\b(?:how much|what amount)\b|金额是多少|多少钱|"
    rf"(?:多少|[用以按]|单位\s*(?:为|是|[：:]))\s*(?:{_SCALE})?\s*(?:{_MONEY})|"
    rf"(?:\bin\s+|[(（\[]\s*)(?:{_MONEY}|{_SCALE}\s*(?:of\s+|{_MONEY}|{_CODE}))",
    re.IGNORECASE,
)
# In prose only inspect a denomination slot, never an arbitrary noun phrase.
# A general currency word later in the phrase cannot resolve an unknown prefix.
_DENOMINATION = re.compile(
    rf"(?:{_SCALE})(?:\s+of)?\s+|"
    r"\b(?:amounts?|denominated|expressed|measured|stated)\s+in\s+|"
    r"\b(?:currency|units?)\s*[:=]\s*",
    re.IGNORECASE,
)
_CJK_DECLARATION = re.compile(
    r"单位\s*[为是：:=]\s*([^，,。？?）)\]]{1,64})|"
    r"[以用按]\s*([^，,。？?）)\]]{1,64}?)\s*为单位"
)
_CLAUSE_BOUNDARY = re.compile(
    r"\b(?:in|on|at|as|by|from|to|for|and|or|of|with|during|since|until|between|"
    r"compared|versus|vs|respectively|is|are|was|were|has|have|had|did|does|"
    r"last|this|the|fiscal|fy|q[1-4]|plus|minus|total)\b",
    re.IGNORECASE,
)
_AMOUNT_PREFIX = re.compile(r"\b(?:was|were|is|are|to|by|of|at|from)\s+", re.IGNORECASE)
_CHANGE_SUBJECT = re.compile(
    r"\b(?:an?|the|its|their) (?:percentage )?(?:increase|decrease|rise|fall|growth|change|difference)$"
)
_UNIT_NAME = re.compile(r"[a-z]+(?:\s+[a-z]+)*(?!\w)", re.IGNORECASE)
_CJK_UNIT_NAME = re.compile(r"(?![的于在和与或为年])[\u4e00-\u9fff]+")
_MONTH_YEAR = re.compile(r"[a-z]+\.?\s+(?:\d{1,2},?\s+)?\d{4}\b", re.IGNORECASE)


def currency_name(name: str) -> str:
    value = " ".join(name.casefold().split())
    return "percent" if value == "%" else currency.ALIASES.get(value, value)


def point_unit(text: str) -> str | None:
    value = _UNIT_JOIN.sub(" ", text.strip()).casefold()
    if _POINTS.fullmatch(value):
        return BASIS_POINTS if value.startswith(("b", "基")) else PERCENTAGE_POINTS
    return None


def currency_markers(text: str, *, prose: bool = False) -> tuple[str, ...]:
    if prose:
        text = normalize_quantity(text)
    currencies = [currency_name(t) for t in _MONEY_WORD.findall(text)]
    if prose and (name := _unresolved_denomination(text)):
        currencies.append(currency_name(name))
    for match in _CODE_WORD.finditer(text):
        token = match[0]
        if (
            _MONEY_WORD.fullmatch(token)
            or _POINTS.fullmatch(token)
            or _PERCENT.fullmatch(token)
        ):
            continue
        if (
            text.strip() == token
            or _CODE_LEFT.search(text, max(0, match.start() - 64), match.start())
            or _CODE_RIGHT.match(text, match.end())
        ):
            currencies.append(token.casefold())
    return tuple(currencies)


class DimensionConflict(ImportIssue):
    def __init__(self, reason: str, paths: Iterable[str]) -> None:
        super().__init__(reason)
        self.paths = tuple(sorted(set(paths)))


def normalize_witness_signs(text: str) -> str:
    """Keep a separated sign attached to its operand, including before a symbol."""
    text = text.replace("−", "-").replace("－", "-").replace("＋", "+")
    return re.sub(
        rf"([+-])\s*((?:{_CURRENCY})\s*)?(?=\d)", r"\2\1", text, flags=re.IGNORECASE
    )


def normalize_quantity(text: str) -> str:
    """Separate only recognized attached markers, without splitting FY2024 or IDs."""
    text = _COMPACT_PREFIX.sub(r"\g<0> ", normalize_witness_signs(text))
    text = _COMPACT_SUFFIX.sub(
        lambda m: " " + _SHORT_SCALES.get(m[1].casefold(), m[1]), text
    )
    return _expand_scale_markers(text)


def _expand_scale_markers(
    text: str, *, declared: bool = False, heading: bool = False
) -> str:
    """Parse explicit scale markers without turning Class B or 1,000 into units."""

    def factor(match: re.Match[str]) -> str:
        left = text[max(0, match.start() - 64) : match.start()]
        # USD (1,000) in a heading is a denomination. In a value cell
        # the same parentheses may instead be an accounting minus sign.
        if (
            declared
            or match["plural"]
            or match["times"]
            or _IN_FACTOR.search(left)
            or (heading and _WRAPPED_FACTOR.search(left))
        ):
            return _SCALE_FACTORS[re.sub(r"[,\s]", "", match["factor"])]
        return match[0]

    text = _FACTOR.sub(factor, text)

    def expand(match: re.Match[str]) -> str:
        if (
            declared
            or _SHORT_SCALE_LEFT.search(text, max(0, match.start() - 64), match.start())
            or _SHORT_SCALE_RIGHT.match(text, match.end())
        ):
            return _SHORT_SCALES[match[0].casefold()]
        return match[0]

    return _SHORT_SCALE.sub(expand, text)


def annotation_scale(scale: str) -> str:
    """Resolve an explicitly declared scale, including a bare multiplier."""
    value = _expand_scale_markers(scale.strip().casefold(), declared=True)
    if match := _SCALE_WORD.fullmatch(value):
        return _ABBREVIATIONS.get(match[1], match[1])
    return _SCALE_FACTORS.get(value, value)


@dataclass(frozen=True, slots=True)
class NumericWitness:
    """A cited value and only those source labels that apply to its position."""

    text: str
    declarations: dict[str, Declaration]


@dataclass(frozen=True, slots=True)
class _Units:
    path: str
    percent: bool
    currencies: tuple[str, ...]
    scales: tuple[str, ...]
    rate: bool
    points: frozenset[str]
    ratio: bool
    ambiguous_exception: bool = False


def _units(
    path: str,
    label: str,
    *,
    rate: bool = False,
    heading: bool = False,
    unresolved: str = "",
) -> _Units:
    text = _UNIT_JOIN.sub(" ", label)
    declared = path.endswith(("/scale", "/unit", "/currency"))
    text = _expand_scale_markers(text, declared=declared, heading=heading)
    if declared:
        _, unresolved = _adjacent_units(text, before=False)
        unresolved = unresolved.strip(" .,")
    elif heading:
        unresolved = _unresolved_denomination(text)
    if path.endswith("/title"):
        # Company names and report topics are not unit declarations. Read
        # only self-contained qualified phrases such as "(USD millions)"
        # or "All amounts in billions of US dollars".
        candidates = [text, *_UNIT_WRAPPER.findall(text)]
        candidates.extend(re.split(r"\bin\s+|[:,]\s*", text, flags=re.IGNORECASE)[1:])
        markers = []
        for candidate in candidates:
            units, rest = _adjacent_units(candidate, before=False)
            if not rest.strip(" .,)）]"):
                markers.extend(units)
        text = " ".join(markers)
    scales = tuple(
        _ABBREVIATIONS.get(token, token)
        for token in _SCALE_WORD.findall(text.casefold())
    )
    if declared:
        # A bare factor is a scale only in metadata. A bare 1,000 in a cell
        # remains an operand, including under a millions heading.
        value = _MONEY_WORD.sub(" ", text).strip().casefold()
        if value == "ones":
            scales = ("ones",)
        elif value in _SCALE_FACTORS:
            scales = (_SCALE_FACTORS[value],)
    currencies = currency_markers(text)
    percent = bool(_PERCENT.search(_POINTS.sub(" ", text)))
    points = frozenset(
        name for word in _POINTS.findall(text) if (name := point_unit(word))
    )
    if (
        unresolved
        and unresolved.casefold() != "ones"
        and unresolved not in _SCALE_FACTORS
    ):
        # Preserve the whole unknown denomination alongside any recognized
        # tokens, e.g. "Jamaican dollars" cannot reduce to "dollars" (USD).
        currencies += (currency_name(unresolved),)
    return _Units(
        path=path,
        percent=percent,
        currencies=currencies,
        scales=scales,
        rate=rate or bool(_DENOMINATOR_LABEL.search(text)),
        points=points,
        ratio=bool(_RATIO.search(text)),
    )


@dataclass(frozen=True, slots=True)
class _Observation:
    path: str
    value: Decimal
    local: _Units
    headings: tuple[_Units, ...]
    accounting: bool

    @property
    def percent(self) -> bool:
        return self.local.percent or any(h.percent for h in self.headings)

    @property
    def labels(self) -> tuple[_Units, ...]:
        return (self.local, *self.headings)


def _adjacent_units(context: str, *, before: bool) -> tuple[list[str], str]:
    # Strip only matched unit wrappers on one side of the number. Parentheses
    # around the number itself must survive to be read as an accounting sign.
    context = _UNIT_JOIN.sub(" ", _UNIT_WRAPPER.sub(r" \1 ", context)).strip()
    if not before:
        # A qualified unit such as '97 (in billions)' belongs to 97.
        context = re.sub(
            r"^(?:(?:amounts?|expressed)\s+)?in\s+", "", context, flags=re.IGNORECASE
        )
    token = _UNIT_BEFORE if before else _UNIT_AFTER
    units = []
    while match := token.search(context):
        units.append(match["unit"])
        context = (
            context[: match.start()] if before else context[match.end() :]
        ).strip()
        if not before and _SCALE_WORD.fullmatch(units[-1]):
            context = re.sub(r"^of\s+", "", context, flags=re.IGNORECASE)
        if not before and _MONEY_WORD.fullmatch(units[-1]):
            context = re.sub(r"^in\s+", "", context, flags=re.IGNORECASE)
    return units, context


def _unit_remainder(tail: str) -> str:
    """Keep an unconsumed name, stopping before ordinary sentence context."""
    if (
        _CLAUSE_BOUNDARY.match(tail)
        or _DENOMINATOR.match(tail)
        or _MONTH_YEAR.match(tail)
    ):
        return ""
    name = _UNIT_NAME.match(tail)
    return _CLAUSE_BOUNDARY.split(name[0], maxsplit=1)[0].strip() if name else ""


def _unresolved_denomination(text: str) -> str:
    for declaration in _CJK_DECLARATION.finditer(text):
        _, tail = _adjacent_units(declaration[1] or declaration[2], before=False)
        if tail:
            return tail
    slots = [
        text[m.end() : m.end() + 128]
        for m in _DENOMINATION.finditer(text)
        if not _CLAUSE_BOUNDARY.match(text, m.end())
    ]
    slots.extend(
        label for label in _UNIT_WRAPPER.findall(text) if _SCALE_WORD.search(label)
    )
    # A question may also put the name before the scale, or omit the
    # scale altogether. Only bind the last "in" clause of an amount request.
    if _AMOUNT_REQUEST.search(text):
        subject, connector, last = text.casefold().rpartition(" in ")
        if connector and not _CHANGE_SUBJECT.search(subject):
            slots.append(last)
    for slot in slots:
        _, tail = _adjacent_units(slot, before=False)
        if name := _unit_remainder(tail):
            return name
    return ""


def _unresolved_local_unit(left: str, end: str, *, cell: bool) -> str:
    # Inspect only the slot between a predicate and a value. A final known
    # token in "rose to Jamaican dollars 97" must not hide its qualifier.
    candidate = _AMOUNT_PREFIX.split(left)[-1].strip()
    if (
        (cell or candidate != left)
        and _UNIT_NAME.fullmatch(candidate)
        and not _CLAUSE_BOUNDARY.search(candidate)
    ):
        return candidate
    if (
        cell
        and _CJK_UNIT_NAME.fullmatch(left)
        and not left.endswith(("为", "是", "至"))
    ):
        return left
    if name := _CJK_UNIT_NAME.match(end):
        return name[0]
    return _unit_remainder(end)


def _literal_units(tokens: list[str], paths: Iterable[str]) -> tuple[str, str]:
    """Resolve a complete unit expression for either an annotation or span."""
    labels = _units("", " ".join(tokens))
    if any(code not in currency.ALIASES for code in labels.currencies):
        raise DimensionConflict("ambiguous_gold", paths)
    units = set(labels.currencies) | set(labels.points)
    scales = set(labels.scales)
    if labels.percent:
        units.add("%")
        scales.add("percent")
    if (
        not compatible_currencies(units)
        or len(scales) > 1
        or (labels.points and scales)
    ):
        raise DimensionConflict("conflicting_annotations", paths)
    unit = next(iter(units - {"¥"}), "¥" if units else "")
    return unit if labels.points else unit.upper(), next(iter(scales), "")


def annotation_unit(label: str, paths: Iterable[str]) -> tuple[str, str]:
    text = _expand_scale_markers(label.strip(), declared=True)
    units, rest = _adjacent_units(text, before=False)
    if not units:
        return label, ""
    if rest:
        raise DimensionConflict("conflicting_annotations", paths)
    return _literal_units(units, paths)


@dataclass(frozen=True, slots=True)
class NumericLiteral:
    number: str
    unit: str = ""
    scale: str = ""

    @property
    def value(self) -> Decimal:
        return Decimal(self.number.replace(",", ""))


def numeric_literal(
    span: str, *, declared: bool, paths: Iterable[str], question: str
) -> NumericLiteral | None:
    """Recognize a complete quantity using the same vocabulary as its witnesses."""
    text = normalize_quantity(span)
    match = _WITNESS.search(text)
    if match:
        prefix, before = _adjacent_units(text[: match.start()], before=True)
        suffix, after = _adjacent_units(text[match.end() :], before=False)
        if not before and not after:
            return NumericLiteral(match[1], *_literal_units(prefix + suffix, paths))
        # A label may be unknown to the vocabulary on both sides. A stated
        # unit or the same name requested by "in <unit>" still binds a quote.
        if (
            _CJK_DECLARATION.search(question)
            or _DENOMINATION.search(question)
            or (
                after
                and question.casefold()
                .rstrip(" ?.!")
                .endswith(" in " + after.casefold())
            )
        ):
            raise DimensionConflict("ambiguous_gold", paths)
    # Preserve genuine prose. An unsupported amount, approximation, composite
    # or range must never silently become an exact-match textual answer.
    if (
        declared
        or _AMOUNT_REQUEST.search(question)
        or (re.search(r"\d", text) and re.search(_UNIT, text, re.IGNORECASE))
    ):
        raise DimensionConflict("ambiguous_gold", paths)
    return None


def _heading_units(path: str, declaration: Declaration) -> _Units:
    default = _units(path, declaration.default, heading=True)
    if declaration.scope == "ambiguous":
        return replace(default, ambiguous_exception=True)
    if not declaration.override:
        return default
    # Parse the complete replacement denomination. A scale-only clause
    # changes the magnitude without silently clearing a known currency.
    text = _expand_scale_markers(declaration.override, declared=True)
    if annotation_scale(text) == "ones":
        if declaration.scope == "default":
            return default
        return replace(default, scales=("ones",))
    tokens, rest = _adjacent_units(text, before=False)
    if not tokens or rest:
        return replace(default, ambiguous_exception=True)
    if declaration.scope == "default":
        return default
    override = _units(path, " ".join(tokens), heading=True)
    if override.currencies and not override.scales and default.scales:
        # "USD millions except X in USD" does not establish a multiplier.
        return replace(default, ambiguous_exception=True)
    if override.scales and not override.currencies:
        return replace(override, currencies=default.currencies)
    return override


def _observations(
    witnesses: dict[str, NumericWitness],
    *,
    heading_units: Callable[[str, Declaration], _Units] = _heading_units,
) -> Iterator[_Observation]:
    """Bind units to the matching number, even in a multi-amount paragraph."""
    labels: dict[tuple[str, Declaration], _Units] = {}
    for path, witness in witnesses.items():
        text = normalize_quantity(witness.text)
        matches = list(_WITNESS.finditer(text))
        if not matches:
            continue
        for key in witness.declarations.items():
            if key not in labels:
                labels[key] = heading_units(*key)
        headings = tuple(labels[key] for key in witness.declarations.items())
        single_cell = path.startswith("/table/table/") and len(matches) == 1
        for match in matches:
            before = text[max(0, match.start() - 64) : match.start()]
            after = text[match.end() : match.end() + 64]
            prefix, left = _adjacent_units(before, before=True)
            suffix, end = _adjacent_units(after, before=False)
            markers = text if single_cell else " ".join(prefix + suffix)
            # In "$97-million expense" the hyphenated amount modifies a
            # noun. A whitespace-separated unit must instead parse in full.
            unresolved = _unresolved_local_unit(left, end, cell=single_cell)
            if prefix and _UNIT_JOIN.match(after) and unresolved.isalpha():
                unresolved = ""
            if left.endswith("百分之"):
                markers += " %"
            # A trailing minus in a financial cell denotes a negative amount.
            # A hyphen before more text (e.g. “97-day”) is not a trailing sign.
            trailing_minus = end == "-" and not text[match.end() + len(after) :].strip()
            accounting = trailing_minus or (
                left.endswith(("(", "（")) and end.startswith((")", "）"))
            )
            value = Decimal(match[1].replace(",", ""))
            if accounting:
                value = value.copy_abs().copy_negate()
            yield _Observation(
                path=path,
                value=value,
                local=_units(
                    path,
                    markers,
                    rate=bool(_DENOMINATOR.match(end) or _RATE_PREFIX.search(left)),
                    unresolved=unresolved,
                ),
                headings=headings,
                accounting=accounting,
            )


def _check_exceptions(used: list[_Observation]) -> None:
    ambiguous = {
        path
        for observed in used
        for label in observed.headings
        if label.ambiguous_exception
        for path in (observed.path, label.path)
    }
    if ambiguous:
        raise DimensionConflict("ambiguous_unit_exception", ambiguous)


_COUNT_REQUEST = re.compile(r"\b(?:how many|number of)\s+", re.IGNORECASE)
_STRUCTURAL_COUNT = re.compile(
    r"(?:(?:data|table|distinct|different)\s+)*(?:rows|columns|line items)\b|"
    r"(?:(?:fiscal|financial|calendar|reporting)\s+)*"
    r"(?:years|quarters|months|weeks|days|periods)\s+(?:(?:are|were)\s+)?"
    r"(?:appear|show|shown|listed|represented|covered|include|included)\b",
    re.IGNORECASE,
)
# Count scales need only establish a conflict, not a convertible amount.
# A title can name the objects after the scale, so inspect the selected
# clause before the stricter monetary-title filtering. Require a unit slot
# for short forms and numbers to preserve labels like "Class B" and "Top 100".
_COUNT_MAGNITUDE = rf"(?:{_SCALE}|\b(?:tens|hundreds?|mm|mil)\b|百(?!分))"
_COUNT_FACTOR = r"(?:10(?:\^[1-9]\d*|[¹²³⁴⁵⁶⁷⁸⁹]+)|10{0,2}(?:[,.\s]000)+|10+)"
_COUNT_UNIT = re.compile(
    rf"{_COUNT_MAGNITUDE}|[kmb]|{_COUNT_FACTOR}(?:['’]?s)?", re.IGNORECASE
)
# A bare factor must fill a unit slot. "(100 or more employees)" states
# a membership threshold; "× 100" and "(100s)" both specify a scale.
_COUNT_FACTOR_SLOT = rf"{_COUNT_FACTOR}(?:['’]?s\b|(?=\s*(?:[)）\]]|$)))"
_COUNT_MULTIPLIER = (
    r"(?:[×÷]\s*|\bx\s*|\b(?:times|(?:multiplied|scaled)\s+by)\s+)"
    r"(?:a\s+factor\s+of\s+)?"
    rf"(?:{_COUNT_FACTOR}|[1-9]\d+|[2-9]|(?:one\s+)?{_COUNT_MAGNITUDE})"
)
_COUNT_DECLARATION = (
    r"\b(?:in|(?:expressed|shown|reported|stated|given|presented|measured)\s+as|"
    r"(?:units|multiples)\s+of|figures\s+are|represents?|nearest)\s+"
)
_COUNT_HEADING = re.compile(
    rf"^(?:{_COUNT_MAGNITUDE}|{_COUNT_FACTOR}['’]?s)(?:\s+of\b|\s*$)|"
    rf"{_COUNT_MULTIPLIER}|(?:{_COUNT_DECLARATION}|[(（\[:,：]\s*|\s+[-–—/]\s+)"
    rf"(?:(?:(?:one|{_COUNT_FACTOR})\s+)?{_COUNT_MAGNITUDE}|[kmb]\b|{_COUNT_FACTOR_SLOT})",
    re.IGNORECASE,
)
_COUNT_VALUE = re.compile(
    rf"\d\s*(?:hundreds?|mm|mil)\b|{_COUNT_MULTIPLIER}", re.IGNORECASE
)
_COUNT_SCALE = re.compile(
    rf"(?:\b(?:how many|number of)\s+(?:[a-z-]+\s+){{0,5}}|"
    rf"{_COUNT_DECLARATION}|[(（]\s*){_COUNT_MAGNITUDE}",
    re.IGNORECASE,
)


def _count_heading_units(path: str, label: Declaration) -> _Units:
    # A recognized cardinality exception is meaningful even when the amount
    # parser has no matching scale (e.g. "hundreds"). Respect axis selection.
    if label.override and _COUNT_UNIT.fullmatch(label.override):
        label = Declaration(label.selected)
    if path.endswith("/unit") and not _COUNT_UNIT.fullmatch(label.selected.strip()):
        # A descriptive unit such as "Class B customers" needs the same
        # denomination context as prose. Keep the real path for diagnostics.
        return replace(_heading_units("", label), path=path)
    return _heading_units(path, label)


def verify_count(
    witnesses: dict[str, NumericWitness], *, question: str, scale: str
) -> None:
    """A count of rows is independent of the values in those rows.

    A scaled figure is not a cardinality. Do not rewrite the source annotation
    or allow a magnitude in the question to become a count noun.
    """
    request = _COUNT_REQUEST.search(question)
    if (
        scale in ("", "ones")
        and request
        and _STRUCTURAL_COUNT.match(question, request.end())
    ):
        return
    observations = list(_observations(witnesses, heading_units=_count_heading_units))
    _check_exceptions(observations)
    scaled = {
        path
        for observed in observations
        for label in observed.labels
        if any(magnitude != "ones" for magnitude in label.scales)
        or (label.path.endswith("/scale") and not label.scales)
        for path in (observed.path, label.path)
    }
    for cell, witness in witnesses.items():
        if _COUNT_VALUE.search(witness.text):
            scaled.add(cell)
        for path, label in witness.declarations.items():
            if _COUNT_HEADING.search(label.selected) or (
                (path.endswith("/unit") or label.scope == "override")
                and _COUNT_UNIT.fullmatch(label.selected.strip())
            ):
                scaled.update((path, cell))
    if scale not in ("", "ones") or _COUNT_SCALE.search(question):
        raise DimensionConflict("invalid_count_scale", scaled or witnesses)
    if scaled:
        raise DimensionConflict("dimension_conflict_count_scale", scaled)


def _check_units(
    used: list[_Observation], unit: str, scale: str, question: str, *, derived: bool
) -> None:
    """Apply the same effective unit declarations to quotes and operands."""

    def locations(conflict: Callable[[_Observation, _Units], bool]) -> set[str]:
        return {
            path
            for observed in used
            for label in observed.labels
            if conflict(observed, label)
            for path in (observed.path, label.path)
        }

    _check_exceptions(used)
    expected = currency_name(unit)
    unknown_scales = locations(
        lambda _, label: (
            label.path.endswith("/scale")
            and not (label.scales or label.percent or label.points)
        )
    )
    if unknown_scales:
        raise DimensionConflict("invalid_scale", unknown_scales)
    requested = _units("", question, heading=True)
    # The verified arithmetic subset cannot establish a per-share or other
    # denominator from a total, even if the final result is a growth rate.
    if requested.rate:
        raise DimensionConflict(
            "dimension_conflict_denominator", (o.path for o in used)
        )
    point_mismatch = requested.points and requested.points != {expected}
    if point_mismatch or (
        expected in POINT_UNITS
        and not requested.points
        and (
            requested.percent
            or requested.currencies
            or re.search(r"\brelative\b", question, re.IGNORECASE)
        )
    ):
        raise DimensionConflict("dimension_conflict_point_unit", (o.path for o in used))
    if expected in POINT_UNITS and not derived:
        # A direct quote must carry its own point denomination. Conversion
        # between bp and pp is permitted at scoring, never inferred in Gold.
        incompatible = {
            o.path for o in used if not any(h.points for h in o.labels)
        } | locations(
            lambda o, label: (
                bool(label.points and label.points != {expected})
                or label.percent
                or label.rate
                or (label is o.local and bool(label.currencies or label.scales))
            )
        )
        if incompatible:
            raise DimensionConflict("dimension_conflict_point_unit", incompatible)
        return
    points = locations(lambda _, label: bool(label.points))
    rates = locations(lambda o, label: label.rate or (label.ratio and not o.percent))
    if points:
        raise DimensionConflict("dimension_conflict_basis_points", points)
    if rates:
        raise DimensionConflict("dimension_conflict_denominator", rates)
    if expected in POINT_UNITS:
        if any(not o.percent for o in used):
            raise DimensionConflict(
                "dimension_conflict_point_unit", (o.path for o in used)
            )
        return
    if expected == "percent":
        if requested.currencies and not (requested.percent or requested.ratio):
            raise DimensionConflict(
                "dimension_conflict_amount_as_percent", (o.path for o in used)
            )
        if derived:
            _check_ratio_operands(used, requested)
        else:
            # A marked percentage row/cell is an exception to a monetary
            # table default. A bare figure still inherits that default.
            amounts = locations(
                lambda o, label: (
                    (label is o.local or not o.percent)
                    and bool(label.currencies or label.scales)
                )
            )
            if amounts:
                raise DimensionConflict("dimension_conflict_amount_as_percent", amounts)
        return
    ratios = locations(lambda _, label: label.percent)
    if ratios or requested.percent:
        raise DimensionConflict(
            "dimension_conflict_percent_as_amount", ratios or (o.path for o in used)
        )
    if requested.ratio:
        raise DimensionConflict(
            "dimension_conflict_denominator", (o.path for o in used)
        )
    foreign = {
        o.path
        for o in used
        if not compatible_currencies({expected, *o.local.currencies})
    }
    if foreign:
        raise DimensionConflict("dimension_conflict_currency", foreign)
    mismatches = locations(
        lambda _, label: (
            not compatible_currencies({expected, *label.currencies})
            or any(value != scale for value in label.scales)
        )
    )
    if mismatches:
        raise DimensionConflict("conflicting_annotations", mismatches)
    if not compatible_currencies({expected, *requested.currencies}) or any(
        value != scale for value in requested.scales
    ):
        raise DimensionConflict("conflicting_annotations", (o.path for o in used))


def _check_ratio_operands(used: list[_Observation], requested: _Units) -> None:
    """Only like amounts can cancel to leave a dimensionless ratio."""
    labels = [u for o in used if not o.percent for u in o.labels]
    conflicts = set()
    if not compatible_currencies(
        {code for u in (*labels, requested) for code in u.currencies}
    ):
        conflicts.update(u.path for u in labels if u.currencies)
    if len({scale for u in (*labels, requested) for scale in u.scales}) > 1:
        conflicts.update(u.path for u in labels if u.scales)
    if conflicts:
        raise DimensionConflict("dimension_conflict_incompatible_operands", conflicts)


def verify_numeric_span(
    expected: Decimal,
    witnesses: dict[str, NumericWitness],
    *,
    unit: str,
    scale: str,
    question: str,
) -> None:
    observed = list(_observations(witnesses))
    used = [o for o in observed if o.value == expected]
    if not used:
        accounting = [o.path for o in observed if o.accounting and o.value == -expected]
        if accounting:
            raise DimensionConflict("dimension_conflict_accounting_sign", accounting)
        raise ImportIssue("unmappable_evidence")
    _check_units(used, unit, scale, question, derived=False)


@dataclass(frozen=True, slots=True)
class _Dimension:
    amount: int
    percent: int
    conversion: int = 0
    difference: bool = False


_AMOUNT = _Dimension(1, 0)
_RATIO_VALUE = _Dimension(0, 0)
_GROWTH_VALUE = _Dimension(0, 0, 0, True)
_PERCENT_VALUE = _Dimension(0, 1)
_CONVERSION = _Dimension(0, 0, 1)
_POINT_DIFFERENCE = _Dimension(0, 1, 0, True)
_BASIS_DIFFERENCE = _Dimension(0, 1, 1, True)


def _combine(
    op: str, left: _Dimension | None, right: _Dimension | None
) -> _Dimension | None:
    """Separate a rate difference, a ratio, and a factor of 100."""
    if left is None or right is None:
        return None
    if op in ("+", "-"):
        if op == "-" and left == right == _PERCENT_VALUE:
            return _POINT_DIFFERENCE
        return left if left == right else None
    if op == "*" and {left, right} == {_POINT_DIFFERENCE, _CONVERSION}:
        return _BASIS_DIFFERENCE
    sign = 1 if op == "*" else -1
    return _Dimension(
        left.amount + sign * right.amount,
        left.percent + sign * right.percent,
        left.conversion + sign * right.conversion,
    )


def _calculate(
    source: str, percentages: set[Decimal], percent: bool
) -> tuple[Fraction, set[Decimal], _Dimension | None]:
    # Bound the amount of exact arithmetic and recursion before parsing.
    source = source.strip()
    if len(source) > 512:
        raise ImportIssue("unverifiable_derivation")
    tokens = []
    offset = 0
    while offset < len(source):
        token = _TOKEN.match(source, offset)
        if token is None or len(tokens) >= 100:
            raise ImportIssue("unverifiable_derivation")
        tokens.append(token[1])
        offset = token.end()
    tokens.append("")
    index = 0
    operands: set[Decimal] = set()

    def expression(
        minimum: int, scalar: bool = False
    ) -> tuple[Fraction, _Dimension | None]:
        nonlocal index
        if tokens[index] == "(":
            index += 1
            result, power = expression(
                1, scalar and tokens[index + 1 : index + 2] == [")"]
            )
            if tokens[index] != ")":
                raise ImportIssue("unverifiable_derivation")
            index += 1
        else:
            sign = ""
            if tokens[index] in ("+", "-"):
                sign = tokens[index]
                index += 1
            if not tokens[index][:1].isdigit():
                raise ImportIssue("unverifiable_derivation")
            number = Decimal(sign + tokens[index].replace(",", ""))
            # A growth ratio can end in * 100 or * 100 - 100. A base of
            # 100 in (120 - 100) / 100 * 100 still needs source evidence.
            factor = (
                percent
                and number == 100
                and (
                    scalar
                    or (
                        (index == 0 or tokens[index - 1] == "(")
                        and tokens[index + 1] == "*"
                    )
                )
            )
            if not factor:
                operands.add(number)
            power = (
                _CONVERSION
                if factor
                else _PERCENT_VALUE
                if number in percentages
                else _AMOUNT
            )
            result = Fraction(number)
            index += 1
        while (priority := _PRECEDENCE.get(tokens[index], 0)) >= minimum:
            op = tokens[index]
            index += 1
            # A completed ratio can subtract the dimensionless identity
            # before conversion to percent. In (150 - 1) / 120 or 150 / 1
            # the literal is still an amount and needs its own witness.
            if (
                percent
                and op == "-"
                and power == _RATIO_VALUE
                and re.fullmatch(r"1(?:\.0+)?", tokens[index])
                and tokens[index + 1] == ")"
            ):
                result -= 1
                power = _GROWTH_VALUE
                index += 1
                continue
            right, right_power = expression(
                priority + 1,
                op == "*" or (op in ("+", "-") and power == _CONVERSION),
            )
            if op == "/" and not right:
                raise ImportIssue("unverifiable_derivation")
            result = _OPERATION[op](result, right)
            power = _combine(op, power, right_power)
        return result, power

    result, power = expression(1)
    if tokens[index] or len(tokens) == 2:
        raise ImportIssue("unverifiable_derivation")
    return result, operands, power


def verify_derivation(
    source: str,
    expected: Decimal,
    witnesses: dict[str, NumericWitness],
    *,
    unit: str,
    scale: str,
    question: str,
) -> None:
    """Never evaluate source code or look for operands outside the cited objects."""
    observations = list(_observations(witnesses))
    percentages = {o.value for o in observations if o.percent}
    expected_unit = currency_name(unit)
    percent = expected_unit == "percent"
    result, operands, power = _calculate(
        source, percentages, percent or expected_unit in POINT_UNITS
    )
    used = [o for o in observations if o.value in operands]
    missing = operands - {o.value for o in used}
    if missing:
        accounting = [
            o.path for o in observations if o.accounting and -o.value in missing
        ]
        if accounting:
            raise DimensionConflict("dimension_conflict_accounting_sign", accounting)
        if percent and 100 in missing:
            raise DimensionConflict(
                "dimension_conflict_unwitnessed_percent_base", (o.path for o in used)
            )
    if not operands:
        raise DimensionConflict(
            "dimension_conflict_unwitnessed_percent_base", witnesses
        )
    if missing:
        raise ImportIssue("unmappable_evidence")
    _check_units(used, unit, scale, question, derived=True)
    if percent and power is not None and power.amount == 0 and power != _CONVERSION:
        raise DimensionConflict(
            "dimension_conflict_percent_scale", (o.path for o in used)
        )
    target = {
        "percent": _CONVERSION,
        PERCENTAGE_POINTS: _POINT_DIFFERENCE,
        BASIS_POINTS: _BASIS_DIFFERENCE,
    }.get(expected_unit, _AMOUNT)
    if power != target or any(
        o.value in percentages
        and (o.local.currencies or o.local.scales or not o.percent)
        for o in used
    ):
        paths = {o.path for o in used} | {
            u.path for o in used for u in o.headings if u.percent
        }
        raise DimensionConflict("dimension_conflict_incompatible_operands", paths)
    if result != expected:
        raise ImportIssue("arithmetic_mismatch")
