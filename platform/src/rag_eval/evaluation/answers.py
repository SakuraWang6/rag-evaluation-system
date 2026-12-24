"""Typed deterministic answer scorer v1.7.

The scorer owns only outcomes it can establish without interpretation.  Text
answers which are neither an exact match nor a mechanical contradiction are
deliberately handed to the configured semantic reviewer, then to a human when
the reviewer remains uncertain.  It does not claim formula equivalence without
a versioned parser.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path

from rag_eval.contracts import currency
from rag_eval.contracts.benchmark import BenchmarkAnswerKindV2, BenchmarkAnswerV2
from rag_eval.evaluation._answer_semantics import (
    AnswerScore,
    AnswerVerdict,
    explicit_refusal,
    is_metric_subject,
    numeric_scope_conflict,
    score_abstention,
)

ANSWER_SCORER_ID = "typed-answer"
ANSWER_SCORER_VERSION = "1.7"


def scorer_source_digest() -> str:
    """Digest the actual scorer source instead of a manually maintained label."""

    digest = hashlib.sha256()
    for path in (
        Path(__file__),
        Path(__file__).with_name("_answer_semantics.py"),
        Path(currency.__file__),
    ):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return "sha256:" + digest.hexdigest()


ANSWER_SCORER_DIGEST = scorer_source_digest()


def score_answer(answer: str | None, gold: BenchmarkAnswerV2) -> AnswerScore:
    text = answer or ""
    if not text.strip():
        return AnswerScore(AnswerVerdict.FAIL, "answer is empty")

    question = normalize_text(gold.scoring_question or "")
    if gold.kind == BenchmarkAnswerKindV2.ABSTAIN:
        return score_abstention(normalize_text(text), question)
    if gold.kind == BenchmarkAnswerKindV2.NUMERIC:
        return _score_numeric(text, gold, question)

    accepted = _accepted_values(gold)
    if gold.kind == BenchmarkAnswerKindV2.TEXT:
        return _score_text(text, accepted)
    if gold.kind == BenchmarkAnswerKindV2.FORMULA:
        return _score_formula(text, accepted)
    if gold.kind == BenchmarkAnswerKindV2.SET:
        canonical = (
            list(gold.canonical) if isinstance(gold.canonical, tuple) else accepted
        )
        return _score_set(text, canonical)
    return AnswerScore(AnswerVerdict.NEEDS_REVIEW, "unsupported answer kind")


def _accepted_values(gold: BenchmarkAnswerV2) -> list[str]:
    canonical = (
        list(gold.canonical)
        if isinstance(gold.canonical, tuple)
        else [gold.canonical or ""]
    )
    return [value for value in [*canonical, *gold.accepted_values] if value]


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).strip().casefold())


def _contains_value(answer: str, expected: str) -> bool:
    normalized_answer = normalize_text(answer)
    normalized_expected = normalize_text(expected)
    if not normalized_expected:
        return False
    start = normalized_answer.find(normalized_expected)
    while start >= 0:
        end = start + len(normalized_expected)
        # Treat ASCII identifiers as tokens only next to another ASCII
        # identifier character.  Chinese prose commonly attaches a term such
        # as ``HTTP`` directly to ``协议``; rejecting that is a false boundary
        # and unnecessarily sends an otherwise determinate answer to review.
        left_ok = start == 0 or not (
            _is_ascii_identifier_char(normalized_expected[0])
            and _is_ascii_identifier_char(normalized_answer[start - 1])
        )
        right_ok = end == len(normalized_answer) or not (
            _is_ascii_identifier_char(normalized_expected[-1])
            and _is_ascii_identifier_char(normalized_answer[end])
        )
        if left_ok and right_ok:
            return True
        start = normalized_answer.find(normalized_expected, start + 1)
    return False


def _is_ascii_identifier_char(value: str) -> bool:
    return value.isascii() and value.isalnum()


def _score_text(answer: str, accepted: list[str]) -> AnswerScore:
    normalized = normalize_text(answer)
    values = {normalize_text(value) for value in accepted if normalize_text(value)}
    if normalized in values:
        return AnswerScore(AnswerVerdict.PASS, "exact normalized text matched")
    if explicit_refusal(normalized):
        return AnswerScore(AnswerVerdict.FAIL, "answerable question received a refusal")
    if _is_unambiguous_value_statement(answer, accepted):
        return AnswerScore(
            AnswerVerdict.PASS,
            "unambiguous answer statement matched",
        )
    if any(_contains_value(answer, value) for value in accepted):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "text contains a gold value but is not exact-normalized",
        )
    # A text mismatch is often a legitimate paraphrase (or an equally real
    # contradiction) that a lexical rule cannot safely distinguish.  Keep it
    # out of the final score until the semantic LLM / human stages decide it.
    return AnswerScore(
        AnswerVerdict.NEEDS_REVIEW,
        "text semantic equivalence requires LLM or human adjudication",
    )


_REFERENCE_SECTION = re.compile(
    r"(?:^|\n)\s{0,3}#{1,6}\s*(?:references?|sources?|citations?|"
    r"参考资料|参考文献|引用|来源)\b.*$",
    re.IGNORECASE | re.DOTALL,
)
_NEGATION_OR_ALTERNATIVE = re.compile(
    r"(?:不是|并非|非\s*[^。；;，,]*$|而不是|或者|或是|还是|either|or|not)"
    r"|(?:\bno\b|\bneither\b)",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = re.compile(r"^[\s。．.!！?？,，;；:：\)）\]】]*$")
_LEADING_ANSWER_OPERATOR = re.compile(r"(?:是|为|:|：|=|\bis\b)\s*$", re.IGNORECASE)


def _is_unambiguous_value_statement(answer: str, accepted: list[str]) -> bool:
    """Accept a single value in a plain answer sentence, not arbitrary prose.

    Models routinely wrap a short text Gold value in a sentence such as
    ``型号是 S2910-48GT4XS-E。`` and then append a references section.  That is
    a determinate answer, not an answer needing human review.  We deliberately
    keep the rule narrow: it accepts exactly one Gold occurrence introduced by
    an answer operator and permits only punctuation afterwards.  Negation and
    alternatives still require review.
    """

    body = _REFERENCE_SECTION.split(answer, maxsplit=1)[0].strip()
    if not body or _NEGATION_OR_ALTERNATIVE.search(body):
        return False
    matches: list[tuple[int, int]] = []
    for value in accepted:
        normalized_value = normalize_text(value)
        if not normalized_value:
            continue
        normalized_body = normalize_text(body)
        start = normalized_body.find(normalized_value)
        while start >= 0:
            end = start + len(normalized_value)
            if _contains_value(normalized_body[start:end], normalized_value):
                matches.append((start, end))
            start = normalized_body.find(normalized_value, start + 1)
    if len(matches) != 1:
        return False

    normalized_body = normalize_text(body)
    start, end = matches[0]
    prefix = normalized_body[:start]
    suffix = normalized_body[end:]
    return bool(
        _LEADING_ANSWER_OPERATOR.search(prefix)
        and _TRAILING_PUNCTUATION.fullmatch(suffix)
    )


_NUMBER_RE = re.compile(
    r"(?<![\d.])(?<!\d,)([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\d|[.,]\d)"
)
_UNCERTAIN_AMOUNT = re.compile(
    r"\b(?:not|no|neither|nor|or|either|incorrect|wrong|false|untrue|invalid|except|excluding|"
    r"less than|more than|at least|at most|under|over|approx(?:imate(?:ly)?|imation)?|"
    r"maybe|possibly|estimat(?:e|es|ed|ion)|guess(?:es|ed)?|"
    r"negative|minus|never|cannot|[a-z]+n['’]t|unlikely|inaccurate|"
    r"above|below|up to|short of|exceed(?:s|ed|ing)?|beyond|about|roughly|"
    r"minimum|maximum|floor|ceiling|cap|limit|bounds?|threshold|nearly|almost|"
    r"upper|lower|endpoint|range|boundar(?:y|ies)|target|forecast|possible|"
    r"if|unless|assuming|suppose|would|could|might|may|whether|"
    r"den(?:y|ies|ied|ying)|reject(?:s|ed)?|disput(?:e|es|ed)|"
    r"between|versus|vs|instead|doubt)\b|[≠<>≤≥≲≳≈~?]|!\s*=|"
    r"\(\s*[$€£¥]?\s*\d[^)]*\)|"
    r"[–—]\s*[$€£¥]?\s*\d|"
    r"不是|并非|不正确|错误|有误|不对|否认|或|不足|超过|少于|至少|至多|不等于|负|"
    r"上限|下限|上界|下界|最多|最少|高于|低于|大于|小于|不|假如|假设|如果|可能|约为|以上|以下",
    re.IGNORECASE,
)
_EQUALITY = (
    r"(?:^|[:=]|(?:^|\s)(?:is|was|were|are|equals?|equal to|"
    r"audited|shows?|total(?:led|ed|s)?|amount(?:ed|s)? to)|[是为共]|合计|总计)"
)
_MOVEMENT = (
    r"(?:(?:^|\s)(?:increased|rose|grew|gained|decreased|fell|dropped|declined|"
    r"(?:was|were|went) (?:up|down))(?: by)?|"
    r"(?:增加|增长|上升|上涨|提高|减少|下降|下滑|降低|下跌)了?)"
)
_COUNT_INTRO = re.compile(rf"{_EQUALITY}(?:\s*exactly)?$")
_VALUE_INTRO = re.compile(rf"(?:{_EQUALITY}|{_MOVEMENT})(?:\s*exactly)?$")
_SCALES = {
    "thousand": 1000,
    "million": 10**6,
    "billion": 10**9,
    "trillion": 10**12,
    "k": 1000,
    "m": 10**6,
    "mn": 10**6,
    "bn": 10**9,
    "b": 10**9,
    "tn": 10**12,
    "千": 1000,
    "万": 10**4,
    "百万": 10**6,
    "千万": 10**7,
    "亿": 10**8,
    "十亿": 10**9,
    "万亿": 10**12,
}
# A code-shaped continuation must be consumed as a whole. A $ prefix does
# not make "$17 USDC" or "$17 USD_extra" evidence for USD.
_CURRENCY = (
    rf"(?:(?:us|a|au|c|ca|hk|nz)?\$|[€£¥]|{currency.CJK_PATTERN}|"
    rf"{currency.NAME_PATTERN}(?![a-z0-9_])|usd[a-z0-9_]*|{currency.CODE_PATTERN}(?![a-z_]))"
)
_PREFIX = re.compile(rf"(?:(?<![a-z_])({_CURRENCY})|([+-]))\s*$")
_SUFFIX = re.compile(
    rf"\s*(?:(thousands?|millions?|billions?|trillions?|mn|bn|tn|[kmb])(?![a-z_])\s*)?"
    rf"({_CURRENCY})?"
)
_CJK_MONEY = re.compile(rf"\s*(万亿|十亿|百万|千万|千|万|亿)\s*({_CURRENCY})?")
_PERCENT = re.compile(r"\s*(?:%|percent(?:age)?(?![a-z_])|per\s+cent(?![a-z_]))")
_PERCENT_UNITS = {"%", "percent", "percentage", "per cent"}
_POINT_UNITS = {"percentage points", "basis points"}
_RATIO_UNITS = _PERCENT_UNITS | _POINT_UNITS
_POINTS = re.compile(
    r"\s*(?:(?P<pp>percent(?:age)?[ -]+points?|pp|个百分点)|"
    r"basis[ -]+points?|bps?|基点)(?![a-z0-9_])"
)
_DIMENSION = re.compile(
    r"(?:/|per\b|each\b|(?:a|an|for each)\s+[a-z]+|"
    r"(?:percentage\s+)?points?\b|basis\s+points?\b|"
    r"个百分点|(?:百?万|千|亿)?(?:元|美元|英镑|欧元|人民币))"
)
_PER_SHARE = re.compile(
    r"(?:/\s*|\b(?:a|each|per|for each)[ -]+)(?:(?:common|ordinary) )?shares?\b|每股"
)
_SHARE_CONTEXT = re.compile(
    r"\b(?:eps|share (?:price|value)|(?:price|value|cost) of (?:one|a single) "
    r"(?:(?:common|ordinary) )?share|one share)\b|股价|一股"
)
_RATE_CONTEXT = re.compile(
    r"/|\b(?:per|each)\b|\b(?:a|an) (?:year|month|week|day|hour|unit)\b|每"
)


def _share_context(text: str) -> bool:
    return bool(_PER_SHARE.search(text) or _SHARE_CONTEXT.search(text))


def _has_extra_unit(remainder: str) -> bool:
    """A trailing scale, denominator or currency changes the local quantity."""
    tail = remainder.lstrip(" ,:;([").removeprefix("in ")
    return bool(
        _PERCENT.match(tail)
        or _POINTS.match(tail)
        or _CJK_MONEY.match(tail)
        or _DIMENSION.match(tail)
        or any(_SUFFIX.match(tail).groups())
    )


# An equality at the end of a premise, denial or quoted claim does not
# establish an answer. Recognize simple subjects and defer other prose.
_VALUE_SUBJECT = re.compile(
    r"(?:the )?(?:(?:total|actual|reported|final|correct|exact|dollar) ){0,3}"
    r"(?:it|this|that|answer|sum|result|total|amount|value|number|figure|"
    r"table|report|company|"
    r"increase|decrease|growth|change|difference|gain|percentage|"
    r"growth rate|percentage change|percentage increase|percentage decrease|"
    r"(?:price|value|cost) of (?:one|a single|a) share|"
    r"(?:each|one) share)(?: per (?:(?:common|ordinary) )?share)?"
    r"|(?:总|实际)?(?:答案|金额|数额|增长率|数值)"
)


@dataclass(frozen=True, slots=True)
class _Claim:
    value: Decimal
    before: str
    after: str

    def explicit(self) -> bool:
        # Unknown comparisons and additional qualifications need review even
        # when none of the familiar negation phrases occur in the response.
        before = self.before.rstrip().removesuffix("百分之").rstrip()
        intro = _VALUE_INTRO.search(before)
        if not intro or not _TRAILING_PUNCTUATION.fullmatch(self.after):
            return False
        subject = before[: intro.start()].strip()
        return (
            not subject
            or _VALUE_SUBJECT.fullmatch(subject) is not None
            or is_metric_subject(subject)
        )


def _count_claim(
    value: Decimal, left: str, right: str, accepted: list[str]
) -> _Claim | None:
    if value < 0 or value != value.to_integral_value():
        return None
    # Count labels are frozen from the source question. A conflicting unit
    # may occur in the subject ("Months: 2") as well as after the number.
    labels = {"count"}
    for alias in accepted:
        number, _, label = normalize_text(alias).partition(" ")
        if (
            label
            and _NUMBER_RE.fullmatch(number)
            and Decimal(number.replace(",", "")) == value
        ):
            labels.add(label)
    suffix = right.lstrip()
    if not _TRAILING_PUNCTUATION.fullmatch(suffix) and not any(
        suffix.startswith(label)
        and _TRAILING_PUNCTUATION.fullmatch(suffix[len(label) :])
        for label in labels
    ):
        return None
    # A count is a cardinality. A change of N items does not assert N items.
    if operator := _COUNT_INTRO.search(left.rstrip()):
        subject = (
            left[: operator.start()]
            .strip()
            .removeprefix("the ")
            .removeprefix("number of ")
        )
        if subject not in {
            "",
            "it",
            "there",
            "answer",
            "number",
            "total",
            "table",
            *labels,
        }:
            return None
        return _Claim(value, "", "")
    return None


def _amount(
    text: str, match: re.Match[str], unit: str, accepted: list[str], question: str
) -> _Claim | None:
    """Value in the Gold unit. Only consume markers touching this number."""
    raw = match[1].replace(",", "")
    left, right = text[: match.start()], text[match.end() :]
    # Read adjacent currency markers and at most one sign in either order.
    # A second sign must never cancel the first, even across whitespace.
    sign = ""
    if raw[0] in "+-":
        sign, raw = raw[0], raw[1:]
    markers = []
    while prefix := _PREFIX.search(left):
        if prefix[1]:
            if len(markers) >= 2:
                return None
            markers.append(prefix[1])
        elif sign:
            return None
        else:
            sign = prefix[2]
        left = left[: prefix.start()]
    if left.endswith(("$", "€", "£", "¥", "±")) or re.search(r"[a-z_]$", left):
        return None
    value = Decimal(sign + raw)
    percent_prefix = left.rstrip().endswith("百分之")
    if unit not in _PERCENT_UNITS and (
        percent_prefix or re.search(r"\b(?:percentage|growth rate)\b|增长率", left)
    ):
        return None
    suffix = _CJK_MONEY.match(right) or _SUFFIX.match(right)
    scale, currency_token = suffix.groups()
    per_share = _PER_SHARE.search(unit)
    declared = (
        unit[: per_share.start()].split()
        if per_share and per_share.end() == len(unit)
        else unit.split()
    )
    base = currency.ALIASES.get(declared[-1]) if declared else None
    if re.search(r"\bdollars?\b", left) and base != "usd":
        return None
    share_prefix = _share_context(left)
    if base and (
        len(declared) == 1
        or (len(declared) == 2 and declared[0].removesuffix("s") in _SCALES)
    ):
        if currency_token:
            markers.append(currency_token)
        if not markers or not currency.compatible_currencies(
            {base, *(currency.ALIASES.get(code, code) for code in markers)}
        ):
            return None
        tail = right[suffix.end() :].lstrip()
        share_suffix = _PER_SHARE.match(tail)
        if bool(share_prefix or share_suffix) != bool(per_share):
            return None
        if not share_prefix and _RATE_CONTEXT.search(left):
            return None
        if share_suffix:
            tail = tail[share_suffix.end() :]
        if _has_extra_unit(tail):
            return None
        given = _SCALES[scale.removesuffix("s")] if scale else 1
        expected = _SCALES[declared[0].removesuffix("s")] if len(declared) == 2 else 1
        return _Claim(value * given / expected, left, tail)

    if markers:
        return None
    if unit == "count":
        return _count_claim(value, left, right, accepted)
    # A ratio may measure a per-share metric, but the question must name
    # that denominator too. "Per share" cannot be stripped with the subject.
    if share_prefix:
        if unit not in _RATIO_UNITS or not _share_context(question):
            return None
    elif _RATE_CONTEXT.search(left):
        return None
    if unit in _POINT_UNITS:
        points = _POINTS.match(right)
        if not points:
            return None
        tail = right[points.end() :]
        if _has_extra_unit(tail):
            return None
        given = 100 if points["pp"] else 1
        expected = 100 if unit == "percentage points" else 1
        return _Claim(value * given / expected, left, tail)
    if unit in _PERCENT_UNITS:
        if _POINTS.match(right):
            return None
        percent = _PERCENT.match(right)
        if bool(percent) != percent_prefix:
            tail = right[percent.end() :] if percent else right
            return None if _has_extra_unit(tail) else _Claim(value, left, tail)
        return None
    if not unit:
        return None if _has_extra_unit(right) else _Claim(value, left, right)

    # General units (kg, 万元, kWh, ...). Match the entire declared unit
    # before checking for an extra denominator or qualifier.
    end = r"(?![a-z0-9_])" if unit[-1].isascii() and unit[-1].isalnum() else ""
    found = re.match(r"\s*" + re.escape(unit) + end, right)
    if found and not _has_extra_unit(right[found.end() :]):
        return _Claim(value, left, right[found.end() :])
    return None


def numeric_gold_targets(
    canonical: str | tuple[str, ...] | None,
    accepted_values: tuple[str, ...],
    unit: str | None,
) -> tuple[str, frozenset[Decimal]]:
    """Resolve each registered quantity once, in the declared tolerance unit.

    A bare Gold number is stored in that unit. A spelled-out quantity must
    parse completely by the same rules used for a reply. Equivalent spellings
    collapse to one target, while explicitly registered alternatives remain.
    """
    if not isinstance(canonical, str) or not canonical.strip():
        raise ValueError("canonical must be a single numeric quantity")
    normalized_unit = re.sub(
        rf"\b{currency.NAME_PATTERN}\b",
        lambda token: currency.ALIASES[token[0]],
        normalize_text(unit or ""),
    )
    if (money := _CJK_MONEY.fullmatch(normalized_unit)) and money[2]:
        normalized_unit = f"{money[1]} {money[2]}"
    accepted = [canonical, *accepted_values]
    targets = set()
    with localcontext() as context:
        context.prec = 160
        for index, literal in enumerate(accepted):
            field = "canonical" if not index else f"accepted_values[{index - 1}]"
            text = normalize_text(literal).replace("−", "-")
            matches = list(_NUMBER_RE.finditer(text))
            if len(matches) != 1 or len(matches[0][1]) > 128:
                raise ValueError(f"{field} must contain one supported number")
            (match,) = matches
            if match[0] == text and normalized_unit != "count":
                targets.add(Decimal(match[1].replace(",", "")))
                continue
            claim = _amount(text, match, normalized_unit, accepted, "")
            if (
                not claim
                or claim.before.strip() not in {"", "百分之"}
                or claim.after.strip()
                or _UNCERTAIN_AMOUNT.search(text)
                or (
                    normalized_unit == "count"
                    and (match.start() or _has_extra_unit(text[match.end() :]))
                )
            ):
                raise ValueError(
                    f"{field} is ambiguous or conflicts with the declared unit"
                )
            targets.add(claim.value)
    return normalized_unit, frozenset(targets)


def _score_numeric(answer: str, gold: BenchmarkAnswerV2, question: str) -> AnswerScore:
    text = normalize_text(_REFERENCE_SECTION.split(answer, maxsplit=1)[0]).replace(
        "−", "-"
    )
    try:
        normalized_unit, expected = numeric_gold_targets(
            gold.canonical, gold.accepted_values, gold.unit
        )
    except ValueError as error:
        return AnswerScore(AnswerVerdict.NEEDS_REVIEW, f"invalid numeric Gold: {error}")
    matches = list(_NUMBER_RE.finditer(text))
    if not matches:
        return AnswerScore(AnswerVerdict.FAIL, "numeric answer has no parseable value")
    if len(matches) > 32 or any(len(m[1]) > 128 for m in matches):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW, "numeric expression exceeds supported precision"
        )
    accepted = _accepted_values(gold)
    allowed = Decimal(0) if normalized_unit == "count" else gold.tolerance or Decimal(0)
    with localcontext() as context:
        context.prec = 160
        claims = [
            _amount(text, m, normalized_unit, accepted, question) for m in matches
        ]
        correct = [
            claim is not None
            and any(abs(target - claim.value) <= allowed for target in expected)
            for claim in claims
        ]
    if not any(correct):
        return AnswerScore(
            AnswerVerdict.FAIL, "numeric value or local unit did not match"
        )
    if (
        not all(correct)
        or _UNCERTAIN_AMOUNT.search(text)
        or not all(claim and claim.explicit() for claim in claims)
    ):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "numeric claim is qualified, negated or ambiguous",
        )
    if question and normalized_unit != "count":
        per_share_ratio = normalized_unit in _RATIO_UNITS and _share_context(question)
        for claim in claims:
            if claim is None:
                continue
            conflict = numeric_scope_conflict(
                question,
                claim.before,
                missing_denominator=per_share_ratio
                and not _share_context(claim.before),
            )
            if conflict:
                return conflict
    return AnswerScore(AnswerVerdict.PASS, "unambiguous numeric value and unit matched")


# Normalize presentation only. NFKC would turn superscripts into ordinary
# digits, and case folding would merge variables such as W and w.
_FORMULA_WRAPPERS = (("$$", "$$"), ("$", "$"), (r"\(", r"\)"), (r"\[", r"\]"))
_FORMULA_ATOM = re.compile(r"(?:[^\W\d_]\w*|\d+(?:\.\d+)?)")
_FRACTION = re.compile(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}")


def canonical_formula(value: str) -> str:
    formula = unicodedata.normalize("NFC", value).strip()
    for opening, closing in _FORMULA_WRAPPERS:
        if formula.startswith(opening) and formula.endswith(closing):
            inner = formula[len(opening) : -len(closing)]
            if opening not in inner and closing not in inner:
                formula = inner.strip()
            break
    formula = re.sub(r"\\(?:left|right)\s*(?=[()\[\]])", "", formula)
    formula = re.sub(r"\\(?:times|cdot)(?![a-zA-Z])|[×⋅]", "*", formula)
    formula = formula.replace("−", "-")
    formula = re.sub(
        r"\\(?:eta(?![a-zA-Z])|mathrm\{eta\})|(?<!\w)eta(?![a-zA-Z0-9])", "η", formula
    )
    formula = re.sub(r"_\s*\{\s*([a-zA-Z0-9]+)\s*\}(?!\w)", r"_\1", formula)
    formula = re.sub(r"\^\s*\{\s*([a-zA-Z0-9])\s*\}(?!\w)", r"^\1", formula)
    # Remove spacing around operators without joining distinct identifiers
    # or fusing a factorial followed by equality into an inequality.
    formula = re.sub(r"\s+", " ", formula)
    formula = re.sub(r"(?<=[\w)\]]) (?=[=+*/^(),-])", "", formula)
    formula = re.sub(r"(?<=[=+*/^(),-]) (?=[\w(\\])", "", formula)
    return "=".join(_fraction_side(side) for side in formula.split("="))


def _fraction_side(side: str) -> str:
    # Only an entire side can be rewritten without knowing precedence in
    # the surrounding expression. x/\frac{a}{b} must not become x/a/b.
    fraction = _FRACTION.fullmatch(side)
    if not fraction:
        return side
    operands = (part.strip() for part in fraction.groups())
    return "/".join(
        part if _FORMULA_ATOM.fullmatch(part) else f"({part})" for part in operands
    )


def _score_formula(answer: str, accepted: list[str]) -> AnswerScore:
    candidate = canonical_formula(answer)
    canonicals = {canonical_formula(value) for value in accepted}
    canonicals.discard("")
    if candidate and candidate in canonicals:
        return AnswerScore(AnswerVerdict.PASS, "normalized formula matched exactly")
    return AnswerScore(
        AnswerVerdict.NEEDS_REVIEW,
        "formula equivalence requires a versioned parser or AST evaluator",
    )


_SET_SEPARATOR = re.compile(r"[,;\n\u3001\uff0c\uff1b]+")


def _score_set(answer: str, canonical: str | list[str]) -> AnswerScore:
    expected_values = canonical if isinstance(canonical, list) else [canonical]
    expected = {
        normalize_text(value) for value in expected_values if normalize_text(value)
    }
    candidate = {
        normalize_text(value)
        for value in _SET_SEPARATOR.split(answer)
        if normalize_text(value)
    }
    if not expected:
        return AnswerScore(AnswerVerdict.NEEDS_REVIEW, "gold set is empty")
    if candidate == expected:
        return AnswerScore(AnswerVerdict.PASS, "exact normalized set matched")
    if candidate.issuperset(expected):
        return AnswerScore(AnswerVerdict.FAIL, "answer set has extra members")
    if candidate.issubset(expected):
        return AnswerScore(AnswerVerdict.FAIL, "answer set is missing members")
    return AnswerScore(
        AnswerVerdict.NEEDS_REVIEW,
        "set representation is ambiguous or contains non-canonical members",
    )
