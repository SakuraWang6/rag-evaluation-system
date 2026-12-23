"""Exact arithmetic for the small, reviewable subset of TAT-QA derivations."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from rag_eval.datasets._public_docx import ImportIssue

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
    r"\b(?:bps?|pp|basis\s+points?|percent(?:age)?\s+points?)\b", re.IGNORECASE
)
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
    r"\b(?:(?:exchange|fx|conversion)\s+rates?|eps)\b|每股|汇率",
    re.IGNORECASE,
)
_CURRENCY = (
    r"(?<![A-Za-z])(?:USD|EUR|GBP|JPY|CNY|CAD|AUD|HKD|INR|CHF|USDT|USDC)"
    r"(?![A-Za-z])|(?<![A-Za-z])(?:[a-z]{1,3})?\$|[€£¥￥]"
)
CURRENCY_TOKEN = re.compile(_CURRENCY, re.IGNORECASE)
_SCALE = r"\b(thousand|million|billion|trillion)s?\b"
SCALE_WORD = re.compile(_SCALE, re.IGNORECASE)
_MONEY = rf"{_CURRENCY}|\b(?:US )?dollars?\b|\beuros?\b|\bpounds?(?: sterling)?\b"
_MONEY_WORD = re.compile(_MONEY, re.IGNORECASE)
_UNIT = rf"(?P<unit>{_MONEY}|{_SCALE}|{_POINTS.pattern}|{_PERCENT.pattern})"
_UNIT_BEFORE = re.compile(rf"{_UNIT}\s*$", re.IGNORECASE)
_UNIT_AFTER = re.compile(rf"^\s*{_UNIT}", re.IGNORECASE)
_UNIT_WRAPPER = re.compile(r"[(（\[]([^()（）\[\]]+)[)）\]]")
_UNIT_JOIN = re.compile(r"[-‐‑–](?=\s*[a-z%％$€£¥￥])", re.IGNORECASE)
_CURRENCY_NAMES = {
    "$": "usd",
    "us$": "usd",
    "c$": "cad",
    "ca$": "cad",
    "a$": "aud",
    "au$": "aud",
    "hk$": "hkd",
    "€": "eur",
    "£": "gbp",
    "￥": "¥",
    "%": "percent",
}


def currency_name(name: str) -> str:
    value = name.strip().casefold()
    return _CURRENCY_NAMES.get(value, value)


def compatible_currencies(codes: set[str]) -> bool:
    # The yuan and the yen share a symbol. Two distinct explicit codes
    # remain incompatible even when a symbol also occurs in the source.
    return len(codes) <= 1 or codes in ({"¥", "cny"}, {"¥", "jpy"})


def _observed_currency(value: str) -> str:
    # Currency words in prose can contradict the annotated dimension.
    # They do not establish new accepted unit names for source metadata.
    if value.casefold() in {"dollar", "dollars", "us dollar", "us dollars"}:
        return "usd"
    if value.casefold() in {"euro", "euros"}:
        return "eur"
    if value.casefold().startswith("pound"):
        return "gbp"
    return currency_name(value)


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


@dataclass(frozen=True, slots=True)
class NumericWitness:
    """A cited value and only those source labels that apply to its position."""

    text: str
    declarations: dict[str, str]


@dataclass(frozen=True, slots=True)
class _Units:
    path: str
    percent: bool
    currencies: tuple[str, ...]
    scales: tuple[str, ...]
    rate: bool
    points: bool
    ratio: bool


def _units(path: str, label: str, *, rate: bool = False) -> _Units:
    # In a declaration like "USD millions except per-share data", the
    # exception does not apply to each individual amount in the table.
    text = _UNIT_JOIN.sub(
        " ", re.split(r"\bexcept\b", label, maxsplit=1, flags=re.IGNORECASE)[0]
    )
    return _Units(
        path=path,
        percent=bool(_PERCENT.search(text)),
        currencies=tuple(_observed_currency(t) for t in _MONEY_WORD.findall(text)),
        scales=("ones",)
        if path.endswith("/scale") and text == "ones"
        else tuple(t.casefold() for t in SCALE_WORD.findall(text)),
        rate=rate or bool(_DENOMINATOR_LABEL.search(text)),
        points=bool(_POINTS.search(text)),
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
    token = _UNIT_BEFORE if before else _UNIT_AFTER
    units = []
    while match := token.search(context):
        units.append(match["unit"])
        context = (
            context[: match.start()] if before else context[match.end() :]
        ).strip()
        if not before and SCALE_WORD.fullmatch(units[-1]):
            context = re.sub(r"^of\s+", "", context, flags=re.IGNORECASE)
    return units, context


def _observations(witnesses: dict[str, NumericWitness]) -> Iterator[_Observation]:
    """Bind units to the matching number, even in a multi-amount paragraph."""
    labels: dict[str, _Units] = {}
    for path, witness in witnesses.items():
        text = normalize_witness_signs(witness.text)
        for key, label in witness.declarations.items():
            if key not in labels:
                labels[key] = _units(key, label)
        headings = tuple(labels[key] for key in witness.declarations)
        for match in _WITNESS.finditer(text):
            before = text[max(0, match.start() - 64) : match.start()]
            after = text[match.end() : match.end() + 64]
            prefix, left = _adjacent_units(before, before=True)
            suffix, end = _adjacent_units(after, before=False)
            markers = prefix + suffix
            if left.endswith("百分之"):
                markers.append("%")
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
                    " ".join(markers),
                    rate=bool(_DENOMINATOR.match(end) or _RATE_PREFIX.search(left)),
                ),
                headings=headings,
                accounting=accounting,
            )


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

    expected = currency_name(unit)
    points = locations(lambda _, label: label.points)
    rates = locations(lambda o, label: label.rate or (label.ratio and not o.percent))
    if points:
        raise DimensionConflict("dimension_conflict_basis_points", points)
    if rates:
        raise DimensionConflict("dimension_conflict_denominator", rates)
    if expected == "percent":
        if _MONEY_WORD.search(question) and not (
            _PERCENT.search(question) or _RATIO.search(question)
        ):
            raise DimensionConflict(
                "dimension_conflict_amount_as_percent", (o.path for o in used)
            )
        if derived:
            _check_ratio_operands(used)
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
    if ratios or (_PERCENT.search(question) and not _MONEY_WORD.search(question)):
        raise DimensionConflict(
            "dimension_conflict_percent_as_amount", ratios or (o.path for o in used)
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


def _check_ratio_operands(used: list[_Observation]) -> None:
    """Only like amounts can cancel to leave a dimensionless ratio."""
    labels = [u for o in used if not o.percent for u in o.labels]
    conflicts = set()
    if not compatible_currencies({code for u in labels for code in u.currencies}):
        conflicts.update(u.path for u in labels if u.currencies)
    if len({scale for u in labels for scale in u.scales}) > 1:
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


_AMOUNT = _Dimension(1, 0)
_PERCENT_VALUE = _Dimension(0, 1)


def _combine(
    op: str, left: _Dimension | None, right: _Dimension | None
) -> _Dimension | None:
    """A ratio cancels amount units. Conversion to percent is a separate power."""
    if left is None or right is None:
        return None
    if op in ("+", "-"):
        return left if left == right else None
    sign = 1 if op == "*" else -1
    return _Dimension(
        left.amount + sign * right.amount, left.percent + sign * right.percent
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
            power = _PERCENT_VALUE if factor or number in percentages else _AMOUNT
            result = Fraction(number)
            index += 1
        while (priority := _PRECEDENCE.get(tokens[index], 0)) >= minimum:
            op = tokens[index]
            index += 1
            right, right_power = expression(
                priority + 1,
                op == "*" or (op in ("+", "-") and power == _PERCENT_VALUE),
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
    percent = currency_name(unit) == "percent"
    result, operands, power = _calculate(source, percentages, percent)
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
    if percent and power is not None and power.amount == 0 and power.percent != 1:
        raise DimensionConflict(
            "dimension_conflict_percent_scale", (o.path for o in used)
        )
    if power != (_PERCENT_VALUE if percent else _AMOUNT) or any(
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
