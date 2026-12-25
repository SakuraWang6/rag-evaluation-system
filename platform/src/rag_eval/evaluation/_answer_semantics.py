"""Conservative interpretation of explicit claims against a frozen question.

Inputs are already normalized. A quantity alone adopts the question's subject
and polarity. An answer that supplies its own must support the same assertion.
Abstentions, in contrast, must account for the entire response.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from rag_eval.contracts import currency


class AnswerVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True, slots=True)
class AnswerScore:
    verdict: AnswerVerdict
    reason: str

    @property
    def passed(self) -> bool:
        return self.verdict == AnswerVerdict.PASS


# Parse the most specific metric as one phrase. Matching "income" anywhere
# would, for example, conflate operating income and net income.
_METRICS = {
    "operating_expenses": r"operating expenses?|opex|(?:营业|运营|营运|经营)性?(?:费用|支出)",
    "operating_cost": r"operating costs?|营业成本|运营成本",
    "operating_margin": r"operating (?:profit )?margin|营业利润率|经营利润率",
    "operating_profit": r"operating (?:profit|income)|营业利润|经营利润",
    "gross_margin": r"gross (?:profit )?margin|毛利率",
    "net_margin": r"net (?:profit )?margin|净利率",
    "gross_profit": r"gross profit|毛利润?",
    "net_profit": r"net (?:income|profit)|净利润|净收益",
    "net_revenue": r"net revenues?|净收入",
    "operating_revenue": r"operating revenues?|营业收入",
    "revenue": r"revenues?|营收|收入",
    "sales": r"sales|销售额|销售收入",
    "cash_reserves": r"cash reserves?|现金储备",
    "reserves": r"reserves?|储备",
    "cash_ratio": r"cash ratio|现金比率",
    "cash_flow": r"cash flow|现金流",
    "cash": r"cash|现金",
    "income": r"income|收益",
    "expenses": r"expenses?|费用|支出",
    "cost": r"costs?|成本",
    "margin": r"margin|利润率",
    "profit": r"profits?|利润",
    "loss": r"loss(?:es)?|亏损",
    "assets": r"assets?|资产",
    "liabilities": r"liabilit(?:y|ies)|负债",
    "debt": r"debt|债务",
    "equity": r"equity|权益",
    "balance": r"balance|余额",
    "ratio": r"ratio|比率",
    "eps": r"eps|earnings per share|每股收益",
    "earnings": r"earnings",
    "share_price": r"share (?:price|value)|股价",
    "price": r"price|价格",
}
# Capture the entire noun phrase up to a clause boundary. A closed list of
# adjectives loses novel distinctions, e.g. taxable versus non-taxable income.
# Only after collecting the modifiers do we resolve the longest known head.
_HEAD = "(?:" + "|".join(f"(?P<{k}>{v})" for k, v in _METRICS.items()) + ")"
_METRIC_HEAD = re.compile(rf"(?<![a-z-]){_HEAD}$")
_FRAME_WORD = (
    r"(?:an|the|is|was|were|are|do|does|did|had|have|has|what|which|how|"
    r"much|in|at|by|from|during|for|of|to|on|as|per|between|"
    r"reported|actual|total|its|their|our|this|that)"
)
_BOUNDARY = rf"(?:a|and|or|versus|vs|{_FRAME_WORD})"
_MODIFIER = (
    rf"(?!{_BOUNDARY}\b)[a-z]+(?:-[a-z]+)* "
    r"|(?![的和或与及从为是年总])[\u4e00-\u9fff]的?"
)
# Parse a business unit independently of the metric head. In "segment A"
# the A names the segment, even though a standalone article ends a modifier.
_UNIT = (
    r"(?:business unit|business segment|segment|department|dept\.?|division|"
    r"region|branch|subsidiary|product line|unit)"
)
_NAME = rf"(?!{_BOUNDARY}(?![a-z0-9-]))[a-z0-9]+(?:-[a-z0-9]+)*"
_EN_UNIT = (
    rf"(?:{_UNIT}[ -](?:{_NAME}|a(?![a-z0-9-]))|[a-z]-{_UNIT}"
    rf"|{_NAME}(?: {_NAME}){{0,2}} {_UNIT})"
)
_ZH_UNIT = r"(?:部门|分部|事业部|分公司|子公司|产品线?|项目组|组别?|地区|区域|团队)"
_ZH_CODE = r"(?:[a-z0-9]{1,16}|[甲乙丙丁戊己庚辛壬癸])"
_ZH_OWNER = (
    rf"(?:{_ZH_UNIT}\s*{_ZH_CODE}|(?:{_ZH_CODE}|[\u4e00-\u9fff]{{2,6}})\s*{_ZH_UNIT})"
)
_OWNER = re.compile(
    rf"(?:(?<![a-z0-9-])(?P<en>{_EN_UNIT})(?:['’]s)?(?![a-z0-9-])"
    rf"|(?P<zh>{_ZH_OWNER}))(?:\s*的)?"
)
_METRIC_BODY = rf"(?:{_MODIFIER}){{0,12}}{_HEAD}(?![a-z])"
_METRIC = re.compile(rf"(?<![a-z-]){_METRIC_BODY}")
_UP = re.compile(
    r"\b(?:increas(?:e[ds]?|ing)|ris(?:e[sn]?|ing)|rose|grew|grow(?:th|n|s|ing)?|"
    r"gain(?:ed|s)?|went up|was up|were up)\b|增长|增加|上升|上涨|提高|增幅"
)
_DOWN = re.compile(
    r"\b(?:decreas(?:e[ds]?|ing)|fall(?:en|s|ing)?|fell|declin(?:e[ds]?|ing)|"
    r"drop(?:ped|s|ping)?|reduction|reduced|went down|was down|were down)\b|"
    r"减少|下降|下滑|下跌|降低|降幅"
)
_CHANGE = re.compile(r"\b(?:change|difference)\b|变动|变化|差额")
_QUALIFIED_DIRECTION = re.compile(
    r"\b(?:not|never|negative|instead of|rather than)\b|并非|不是|未曾|负增长"
)
_CHANGE_NOUN = (
    r"(?:percentage )?(?:increase|rise|growth|decrease|fall|decline|drop|change)"
)
_POSTPOSED_OWNER = re.compile(
    rf"(?:(?: (?:of|for|in|within|at|from|attributable to) | *[-,] *)(?:the )?{_EN_UNIT}(?![a-z0-9-])"
    rf"|\s*\((?:{_EN_UNIT}|{_ZH_OWNER})\))"
)
_METRIC_SUBJECT = re.compile(
    rf"(?:the )?(?:{_CHANGE_NOUN} in (?:the )?)?"
    rf"(?:(?:(?:for|in) (?:the )?)?{_EN_UNIT}(?:['’]s)?,?(?:\s*的\s*| |(?=[\u4e00-\u9fff]))"
    rf"|{_ZH_OWNER}(?:\s*的)?\s*)?"
    rf"(?:(?:reported|actual|total) |总)?"
    rf"{_METRIC_BODY}(?: {_CHANGE_NOUN}(?: rate)?|增长率|增幅|降幅)?"
    rf"{_POSTPOSED_OWNER.pattern}?"
    r"(?: per (?:(?:common|ordinary) )?share)?"
)


def _metric_text(text: str) -> str:
    # A dash between the metric and its owner is a separator. Joining
    # both tokens would make "expenses – segment" an unrelated compound.
    text = re.sub(r"[-‐‑‒]", "-", text).replace("营业外", "非营业")
    text = re.sub(r"\bnon\s*[-–—]?\s*(?=[a-z]{3})", "non ", text)
    return re.sub(r"\s*[–—]\s*", " - ", text)


def _owner_key(unit: re.Match[str]) -> str:
    if unit["zh"]:
        return unit["zh"].replace(" ", "")
    name = unit["en"].replace("business segment", "segment")
    if suffix := re.fullmatch(rf"(.+?)[ -]({_UNIT})", name):
        return f"{suffix[2]} {suffix[1]}"
    return re.sub(rf"^({_UNIT})-", r"\1 ", name)


def metric_label_numbers(text: str) -> set[tuple[int, int]]:
    """A numbered segment may be part of the subject rather than a quantity."""
    return {
        (owner.start() + code.start(), owner.start() + code.end())
        for owner in _OWNER.finditer(text)
        for code in re.finditer(r"-?\d+", owner[0])
    }


_PERIOD = (
    r"(?:fy\s*\d{2,4}|q[1-4]|\d{4}|"
    r"(?:fiscal |financial |calendar )?(?:years?|quarters?|periods?)(?: \d{4})?)"
)
_CURRENCY = rf"(?:{currency.CODE_PATTERN}|{currency.NAME_PATTERN}|[$€£¥₹])"
_SCALE = r"(?:thousands?|millions?|billions?|trillions?)"
_DENOMINATION = (
    rf"(?:{_SCALE}(?: (?:of )?{_CURRENCY})?|{_CURRENCY}(?: {_SCALE})?"
    r"|percent(?:age points?)?|basis points?)"
)
_REPORTING_BASIS = re.compile(
    rf"(?:(?:in|for|at|from|during|of|to) (?:the )?{_PERIOD}"
    rf"|between (?:the (?:two )?)?{_PERIOD}(?: and {_PERIOD})?"
    r"|per (?:(?:common|ordinary) )?share|of (?:a share|one share|the company)|in total)\b"
    rf"|in {_DENOMINATION}(?!\w)|\((?:in )?{_DENOMINATION}\)"
    rf"|(?:百万|千万|十亿|万亿|千|万|亿)?{currency.CJK_PATTERN}|百分之|百分点"
)
# Only syntactic framing may remain before an explicit metric. A conjunction
# can join two owners or modifiers, and a standalone A can be a name. Looking
# at just the final boundary would drop "North and the" from a joint subject.
_SUBJECT_PREFIX = re.compile(
    rf"(?:{_FRAME_WORD}|{_CHANGE_NOUN}|percentage|amount|[从为是总]|(?:\d{{4}})?年的?)"
)
# "Revenue growth rate" can describe the requested change. A bare
# "rate" can instead qualify the metric itself, as in 营业费用率.
_CHANGE_RATE = re.compile(rf"{_CHANGE_NOUN} rate\b|增长率")
_PREDICATE = re.compile(
    r"(?:is|was|are|were|equal(?:s| to)?|amount(?:ed|s)? to|"
    r"total(?:led|ed|s)?|by|exactly)\b|是|为|共|合计|总计|多少|了"
)


def _unresolved_qualifier(tail: str, has_owner: bool) -> bool:
    """Account for the entire tail, including qualifiers after a movement."""
    tail = tail.rstrip()
    pos = 0
    while pos < len(tail):
        if has_owner and (unit := _POSTPOSED_OWNER.match(tail, pos)):
            has_owner = False
            pos = unit.end()
        elif tail[pos] in " ,":
            pos += 1
        elif (
            token := _REPORTING_BASIS.match(tail, pos)
            or _CHANGE_RATE.match(tail, pos)
            or _UP.match(tail, pos)
            or _DOWN.match(tail, pos)
            or _CHANGE.match(tail, pos)
            or _PREDICATE.match(tail, pos)
        ):
            pos = token.end()
        else:
            # In "Segment A.1" and "expenses: Retail" punctuation is part
            # of a qualifier. Only terminal punctuation may be discarded.
            return tail[pos:] not in {".", "?", ":", "=", "。"}
    return False


def _metric_keys(text: str) -> set[tuple[str, str, str]] | None:
    text = _metric_text(text)
    owner = ""
    unscoped = text
    if unit := _OWNER.search(text):
        tail = text[unit.end() :]
        if _OWNER.search(tail) or re.match(r"\s*(?:and|or|versus|vs)\b", tail):
            return None
        owner = _owner_key(unit)
        # Keep offsets into the original so unconsumed qualifiers can be
        # checked even when the unit precedes the metric.
        unscoped = text[: unit.start()] + " " * len(unit[0]) + tail
    keys = set()
    for match in _METRIC.finditer(unscoped):
        if _unresolved_qualifier(text[match.end() :], bool(owner)):
            return None
        prefix = unscoped[: match.start()].rstrip(" ,-" if owner else " ")
        if not all(_SUBJECT_PREFIX.fullmatch(word) for word in prefix.split()):
            return None
        # Keep both sides of the attributive particle together. Recover the
        # same head for 非经营性的支出 and 非经营性支出 before comparing modifiers.
        phrase = match[0].replace("的", "")
        head = _METRIC_HEAD.search(phrase)
        modifier = phrase[: head.start()].strip().replace("非", "non")
        keys.add((owner, modifier.replace("-", " "), head.lastgroup))
    # A unit and its name may consume a metric token ("segment revenue").
    # The resulting subject is ambiguous, never a bare monetary amount.
    if owner and not keys:
        return None
    return keys


def is_metric_subject(subject: str) -> bool:
    return _METRIC_SUBJECT.fullmatch(_metric_text(subject)) is not None


def _directions(text: str) -> list[str]:
    # Preserve multiplicity. An increase *in a growth rate* is a change
    # of a change, even if both predicates have the same polarity.
    return [
        name
        for name, pattern in (("up", _UP), ("down", _DOWN))
        for _ in pattern.finditer(text)
    ]


def numeric_scope_conflict(
    question: str, claim: str, *, missing_denominator: bool
) -> AnswerScore | None:
    """Check only assertions volunteered in the reply, after unit validation."""
    stated = _metric_keys(claim)
    direction = _directions(claim)
    if stated is None:
        return AnswerScore(AnswerVerdict.NEEDS_REVIEW, "unresolved financial subject")
    if stated and missing_denominator:
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "the stated metric omits the requested denominator",
        )
    if re.search(r"\b(?:audited|company)\b", claim):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW, "financial metric is not specified"
        )
    aggregate = not stated and re.search(r"\btotal\b|总(?:金额|数额|数值|计)", claim)
    if not stated and not aggregate and not direction and not _CHANGE.search(claim):
        return None
    requested = _metric_keys(
        re.sub(r"^请问(?:一?下)?(?:您)?[\s,:]*(?:贵公司(?:的)?)?", "", question)
    )
    if aggregate and (
        requested is None or any(unit or modifier for unit, modifier, _ in requested)
    ):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW, "total does not specify the requested scope"
        )
    expected = _directions(question)
    if (
        len(direction) > 1
        or len(expected) > 1
        or _QUALIFIED_DIRECTION.search(question)
        or (stated and (not requested or len(requested) != 1 or len(stated) != 1))
    ):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "numeric subject or direction cannot be resolved",
        )
    if stated and stated != requested:
        return AnswerScore(
            AnswerVerdict.FAIL, "financial metric conflicts with the question"
        )
    if direction and expected and direction != expected:
        return AnswerScore(
            AnswerVerdict.FAIL, "change direction conflicts with the question"
        )
    if direction != expected or bool(_CHANGE.search(claim)) != bool(
        _CHANGE.search(question)
    ):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW, "numeric level or change is not established"
        )
    return None


# Full-response grammar. Captured targets are checked separately. No arbitrary
# statement, even a correct negation, can be appended to a named answer for credit.
_SOURCE = (
    r"(?:the |this )?(?:provided |given |available |supplied )?"
    r"(?:paper|article|study|report|document|text|context|passage|excerpt|source|material|information)"
)
_IN_SOURCE = rf"(?: (?:in|by|from|based on) {_SOURCE}| by (?:the )?authors?)?"
_MISSING = (
    r"(?:mentioned|provided|specified|stated|identified|named|reported|"
    r"disclosed|revealed|indicated|given|included|described|listed|supplied)"
)
_UNSPECIFIED = r"(?:unspecified|unknown|unnamed|unidentified|undisclosed|unstated)"
_IDENTIFY = r"(?:identify|mention|specify|state|indicate|name|give|list|provide|disclose|reveal|say|tell us)"
# After "never" the reporting verb itself can carry tense and agreement.
# Keep that separate from the infinitive required by "does not" or "fails to".
_NEVER_REPORT = (
    rf"(?:{_IDENTIFY}|{_MISSING}|identifies|specifies|"
    r"(?:mention|state|indicate|name|give|list|provide|disclose|reveal|report|say)s|"
    r"gave|said|(?:tells|told) us)"
)
_CANNOT = r"(?:(?:i|we) )?(?:cannot|can['’]t|can not|(?:(?:am|are) )?unable to)"
_ZH_SOURCE = r"(?:(?:给定的?|提供的?|所给的?|该|这篇|原)?(?:论文|文章|文档|上下文|资料|报告|原文|本文|文中|文献|材料|文本)(?:中|里)?)"
_ZH_NEGATIVE = r"(?:并)?(?:未(?:能|见)?|没有|没|不曾)"
_ZH_REPORT = r"(?:明确)?(?:提到|提及|说(?:明)?|指出|给出|提供|列出|标明|指明|披露|透露|记载|注明|交代|包含)"
_ZH_MISSING = rf"{_ZH_NEGATIVE}{_ZH_REPORT}"
_GENERIC = re.compile(
    rf"(?:(?:it|this|the answer|this information|that information) is )?not {_MISSING}{_IN_SOURCE}"
    rf"|{_CANNOT} (?:answer|determine)(?: (?:this|it|the answer|(?:the|this) question))?{_IN_SOURCE}"
    rf"|(?:the answer|this|it) (?:cannot|can['’]t) be determined{_IN_SOURCE}"
    rf"|(?:there is )?(?:insufficient|not enough|no) information(?: to answer(?: (?:the|this) question)?)?{_IN_SOURCE}"
    rf"|{_SOURCE} does not provide (?:sufficient|enough) information to answer(?: (?:the|this) question)?"
    r"|i (?:do not|don['’]t) know(?: the answer)?|(?:(?:the|this) (?:answer|question) is )?unanswerable"
    rf"|(?:{_ZH_SOURCE})?{_ZH_MISSING}(?:(?:该|这一|此|相关)信息)?"
    rf"|(?:(?:{_ZH_SOURCE}|信息)(?:不充分|不足|有限)[,， ]*)?(?:我)?(?:无法|不能)(?:从{_ZH_SOURCE})?"
    r"(?:确定|判断|回答|得出)(?:该问题|这个问题|答案|结论)?"
    r"|(?:信息|资料|证据)不足|(?:我)?不知道(?:答案)?"
)
_TARGETED = tuple(
    re.compile(pattern)
    for pattern in (
        rf"{_SOURCE} (?:does not|doesn['’]t|did not|didn['’]t|fails? to|failed to|declines? to|declined to) {_IDENTIFY} (?P<target>.+)",
        rf"{_SOURCE} (?:(?:has|had) )?never {_NEVER_REPORT} (?P<target>.+)",
        rf"{_SOURCE} (?:leaves|left) (?P<target>.+?) {_UNSPECIFIED}",
        rf"{_SOURCE} (?:omits|omitted|(?:leaves|left) out) (?P<target>.+)",
        rf"{_SOURCE} (?:excludes|excluded) (?:any )?mention of (?P<target>.+)",
        rf"{_SOURCE} (?:is|was|remains|remained|keeps|kept) silent (?:on|about|as to|regarding) (?P<target>.+)",
        rf"{_SOURCE} (?:says|said) nothing (?:on|about|regarding) (?P<target>.+)",
        rf"it (?:is|was) unclear (?P<target>.+?){_IN_SOURCE}",
        rf"it (?:is|was) unclear from {_SOURCE} (?P<target>.+)",
        (
            r"(?:(?:it (?:is|was) )?(?:impossible|not possible)|there (?:is|was) no way) to "
            rf"(?:tell|determine|identify|know|establish|ascertain|say|find out) (?P<target>.+?){_IN_SOURCE}"
        ),
        rf"{_SOURCE} lacks (?:any )?(?:information|details) (?:on|about) (?P<target>.+)",
        (
            rf"(?:{_SOURCE} (?:gives|provides|contains)|(?:the )?authors (?:give|gave|provide|provided)) "
            r"(?:no|insufficient) (?:information|details) (?:on|about) (?P<target>.+)"
        ),
        rf"{_SOURCE} (?:gives|provides) no (?:indication of )?(?P<target>.+)",
        (
            rf"(?:(?:{_SOURCE} (?:makes?|made|contains)|there (?:is|was)) )?"
            rf"no mention (?:(?:is |was )?made )?of (?P<target>.+?){_IN_SOURCE}"
        ),
        rf"no information (?:is|was) (?:{_MISSING}|available) (?:on|about) (?P<target>.+?){_IN_SOURCE}",
        rf"no information (?:on|about) (?P<target>.+?) (?:is|was) (?:{_MISSING}|available){_IN_SOURCE}",
        rf"no (?P<target>.+?) (?:(?:is|was|has been) )?{_MISSING}{_IN_SOURCE}",
        (
            r"(?P<target>.+?) (?:(?:is|was|are|were) (?:not|never)|isn['’]t|wasn['’]t|"
            rf"(?:has|had) (?:not|never) been) {_MISSING}{_IN_SOURCE}"
        ),
        rf"(?P<target>.+?) (?:is|was|remains|remained) (?:left )?{_UNSPECIFIED}{_IN_SOURCE}",
        # A party can be absent from a meeting. Require a documentary
        # source to interpret absence as omission of the requested fact.
        (
            rf"(?P<target>.+?) (?:is|was|are|were) "
            rf"(?:(?:missing|absent|omitted) (?:from|in)|left out of) {_SOURCE}"
        ),
        rf"(?P<target>.+?) (?:cannot|can['’]t) be (?:identified|determined|ascertained){_IN_SOURCE}",
        rf"(?:there is )?insufficient information to (?:identify|determine|name) (?P<target>.+?){_IN_SOURCE}",
        rf"it (?:is not|was not|isn['’]t|wasn['’]t) {_MISSING} (?P<target>.+)",
        rf"{_CANNOT} (?:identify|determine|name|tell|provide) (?P<target>.+?){_IN_SOURCE}",
        rf"(?:i|we) (?:do not|don['’]t) know (?P<target>.+?){_IN_SOURCE}",
        rf"(?:{_ZH_SOURCE})?{_ZH_MISSING}(?P<target>.+)",
        rf"(?:{_ZH_SOURCE})?(?:对|关于)(?P<target>.+?)(?:[只一]字未提|未作说明|未做说明|没有说明)",
        rf"(?:从|根据){_ZH_SOURCE}(?:无法|不能)(?:确定|判断|知道|得知|确认|识别)(?P<target>.+)",
        rf"(?:{_ZH_SOURCE})?(?:缺少|缺乏|缺失|没有|并无)(?P<target>.+?)(?:的)?(?:相关)?信息",
        rf"{_ZH_SOURCE}省略了?(?P<target>.+)",
        rf"(?P<target>.+?)(?:在{_ZH_SOURCE})?(?:缺失|不详|未知|不明)",
        rf"(?P<target>.+?)(?:在{_ZH_SOURCE})?{_ZH_MISSING}",
        rf"(?P<target>.+?){_ZH_NEGATIVE}在{_ZH_SOURCE}{_ZH_REPORT}",
        rf"(?:我)?(?:无法|不能)(?:从{_ZH_SOURCE})?(?:确定|判断|知道|得知|给出|确认|识别)(?P<target>.+)",
    )
)
_REFUSAL_CUE = re.compile(
    r"\b(?:no|not|never|cannot|can['’]t|[a-z]+n['’]t|unable|insufficient|silent|impossible|nothing|"
    r"absent|missing|mystery|(?:leaves|left) out|declines? to|declined to|(?:excludes|excluded) (?:any )?mention|"
    rf"{_UNSPECIFIED}|unavailable|unclear|omits|omitted|fails? to|failed to|lacks)\b"
    r"|未|不|无法|没有|没提|没说|缺少|缺乏|缺失|并无|省略"
)
_LOCATION_QUESTION = re.compile(
    r"^where\b|^(?:at |in )?(?:what|which) (?:\w+ )?(?:sites?|locations?|places?)\b"
    r"|哪里|何处|哪些?地点"
)
_LOCATION_TARGET = re.compile(
    r"(?P<testing>test(?:ing)? |测试|试验)?(?:sites?|locations?|places?|地点|位置)"
)
# A question may express the requested role with a verb instead of a noun.
# Match the interrogative too, to distinguish *who* from *when* it was made.
_ROLES = (
    (
        re.compile(
            r"manufacturers?|makers?|producers?|manufacturing company|制造商|生产商|生产厂家|厂商|厂家"
        ),
        re.compile(
            r"(?:who|(?:which|what) (?:company|firm)|(?:company|firm) (?:that|which)) "
            r"(?:made|manufactured|produced|built) (?:the )?(.+)"
        ),
        re.compile(
            r"(?:是)?(?:谁|哪家(?:公司|企业)?|哪个(?:公司|企业|厂家))(?:负责)?(?:制造|生产)(?:了|的)?"
        ),
    ),
    (
        re.compile(r"author|作者"),
        re.compile(r"who (?:wrote|authored) (?:the )?(.+)"),
        re.compile(r"谁(?:写|撰写)(?:了|的)?"),
    ),
)


def _role_reference(
    text: str, role: re.Pattern[str], en: re.Pattern[str], zh: re.Pattern[str]
) -> str | None:
    """Return the role's object, an empty string for a bare role, or no match."""
    noun, _, reference = text.partition(" of ")
    if role.fullmatch(noun):
        return reference.removeprefix("the ")
    if match := en.fullmatch(text):
        return match[1]
    if match := zh.match(text):
        return text[match.end() :]
    if "由" in text:
        reference, _, verb = text.partition("由")
        if zh.fullmatch(verb):
            return reference.removesuffix("是")
    return None


def matches_target(question: str, target: str) -> bool:
    """Allow a restated question, its requested noun, or an equivalent role."""
    target = target.strip().removeprefix("the ")
    if embedded := re.fullmatch(r"who (?:the )?(.+) (?:is|was)", target):
        target = embedded[1]
    target = re.sub(r"^(?:name|identity) of (?:the )?", "", target)
    target = re.sub(
        r"(?:['’]s (?:name|identity)|的名字|的名称|名称|是谁|是哪家(?:公司|企业)?)$",
        "",
        target,
    )
    question = question.rstrip(" ?。")
    if not target or not question:
        return False
    if question == target:
        return True
    if _LOCATION_QUESTION.search(question) and (
        place := _LOCATION_TARGET.fullmatch(target)
    ):
        return not place["testing"] or bool(
            re.search(r"\btest(?:s|ing|ed)?\b|测试|试验", question)
        )
    # An asserted class label belongs to the requested classification
    # task. A frequency qualifier must itself agree with the question.
    label = re.fullmatch(
        r"(?:(most|least) (?:frequent|common) )?(label|category|class|tag)"
        r"(?: that occurs (most|least) (?:often|frequently))?( in the data(?:set)?)?",
        target,
    )
    if label and re.match(r"^(?:which|what) (?:label|category|class|tag)\b", question):
        if label[4] and not re.search(r"\bin the data(?:set)?\b", question):
            return False
        frequency = label[1] or label[3]
        if label[1] and label[3]:
            return False
        return not frequency or bool(
            re.search(rf"\b{frequency} (?:often|frequently)\b", question)
        )
    # A literal interrogative noun must be the requested fact, not merely
    # another word from the source question (e.g. a purchase date).
    direct = re.sub(r"^(?:what|which) (?:(?:is|was|were|are) )?(?:the )?", "", question)
    if direct != question and (direct == target or direct.startswith(target + " of ")):
        return True
    if question.endswith(
        (target + "是谁", target + "是什么", target + "是哪家", target + "是哪家公司")
    ):
        return True
    for role in _ROLES:
        requested = _role_reference(question, *role)
        if requested is None:
            requested = _role_reference(direct, *role)
        if requested is not None:
            reference = _role_reference(target, *role)
            if reference and (
                pronoun := re.fullmatch(r"(?:this|these) ([a-z]+)", reference)
            ):
                return requested.endswith(" " + pronoun[1]) or requested == pronoun[1]
            return reference == "" or reference == requested
    return False


def _refuses_target(body: str, question: str) -> bool:
    for pattern in _TARGETED:
        if match := pattern.fullmatch(body):
            target = re.sub(
                r"^(?:(?:a|an|any) |(?:information|details) (?:about|on) |关于|有关)"
                r"|(?:的)?(?:相关)?信息$|的姓名$",
                "",
                match["target"],
            )
            if matches_target(question, target):
                return True
    return False


def score_refusal(
    answer: str, question: str, *, answerable: bool
) -> AnswerScore | None:
    """Only a complete, on-topic refusal takes precedence over the answer type."""
    body = answer.rstrip(" .。!！")
    if len(body) <= 512 and (
        _GENERIC.fullmatch(body) or _refuses_target(body, question)
    ):
        if answerable:
            return AnswerScore(
                AnswerVerdict.FAIL, "answerable question received a refusal"
            )
        return AnswerScore(
            AnswerVerdict.PASS, "explicit refusal to answer the requested question"
        )
    if answerable:
        return None
    if _REFUSAL_CUE.search(answer):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "refusal is mixed with other claims or its target cannot be established",
        )
    return AnswerScore(AnswerVerdict.FAIL, "answer did not abstain")
