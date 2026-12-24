"""Conservative interpretation of explicit claims against a frozen question.

Inputs are already normalized. A quantity alone adopts the question's subject
and polarity. An answer that supplies its own must support the same assertion.
Abstentions, in contrast, must account for the entire response.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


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
_MODIFIER = (
    r"(?!(?:a|an|the|is|was|were|are|do|does|did|had|have|has|what|which|how|"
    r"much|in|at|by|from|during|for|of|to|on|as|per|and|or|versus|vs|between|"
    r"reported|actual|total|its|their|our|this|that)\b)[a-z]+(?:-[a-z]+)* "
    r"|(?![的和或与及从为是年总])[\u4e00-\u9fff]的?"
)
_METRIC = re.compile(rf"(?<![a-z-])(?:{_MODIFIER}){{0,12}}{_HEAD}(?![a-z])")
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
_METRIC_SUBJECT = re.compile(
    rf"(?:the )?(?:{_CHANGE_NOUN} in (?:the )?)?"
    rf"(?:(?:reported|actual|total) |总)?"
    rf"(?:{_METRIC.pattern})(?: {_CHANGE_NOUN}(?: rate)?|增长率|增幅|降幅)?"
    r"(?: per (?:(?:common|ordinary) )?share)?"
)


def _metric_text(text: str) -> str:
    text = re.sub(r"\s*[-‐‑‒–—]\s*", "-", text).replace("营业外", "非营业")
    return re.sub(r"\bnon[ -]?(?=[a-z]{3})", "non ", text)


def _metric_keys(text: str) -> set[tuple[str, str]]:
    keys = set()
    for match in _METRIC.finditer(_metric_text(text)):
        # Keep both sides of the attributive particle together. Recover the
        # same head for 非经营性的支出 and 非经营性支出 before comparing modifiers.
        phrase = match[0].replace("的", "")
        head = _METRIC_HEAD.search(phrase)
        modifier = phrase[: head.start()].strip().replace("非", "non")
        keys.add((modifier.replace("-", " "), head.lastgroup))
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
    if stated and missing_denominator:
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "the stated metric omits the requested denominator",
        )
    if re.search(r"\b(?:audited|company)\b", claim):
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW, "financial metric is not specified"
        )
    if not stated and not direction and not _CHANGE.search(claim):
        return None
    requested = _metric_keys(question)
    expected = _directions(question)
    if (
        len(direction) > 1
        or len(expected) > 1
        or _QUALIFIED_DIRECTION.search(question)
        or (stated and (len(requested) != 1 or len(stated) != 1))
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
    r"(?:paper|article|report|document|text|context|passage|excerpt|source|material|information)"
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
_ZH_NEGATIVE = r"(?:并)?(?:未(?:能)?|没有|没|不曾)"
_ZH_REPORT = r"(?:明确)?(?:提到|提及|说明|指出|给出|提供|列出|标明|指明|披露|透露|记载|注明|交代|包含)"
_ZH_MISSING = rf"{_ZH_NEGATIVE}{_ZH_REPORT}"
_GENERIC = re.compile(
    rf"(?:(?:it|this|the answer|this information|that information) is )?not {_MISSING}{_IN_SOURCE}"
    rf"|{_CANNOT} (?:answer|determine)(?: (?:this|it|the answer|(?:the|this) question))?{_IN_SOURCE}"
    rf"|(?:the answer|this|it) (?:cannot|can['’]t) be determined{_IN_SOURCE}"
    rf"|(?:there is )?(?:insufficient|not enough|no) information(?: to answer(?: (?:the|this) question)?)?{_IN_SOURCE}"
    rf"|{_SOURCE} does not provide (?:sufficient|enough) information to answer(?: (?:the|this) question)?"
    r"|i (?:do not|don['’]t) know(?: the answer)?|unanswerable"
    rf"|(?:{_ZH_SOURCE})?{_ZH_MISSING}(?:(?:该|这一|此|相关)信息)?"
    rf"|(?:(?:{_ZH_SOURCE}|信息)(?:不充分|不足|有限)[,， ]*)?(?:我)?(?:无法|不能)(?:从{_ZH_SOURCE})?"
    r"(?:确定|判断|回答|得出)(?:该问题|这个问题|答案|结论)?"
    r"|(?:信息|资料|证据)不足|(?:我)?不知道(?:答案)?"
)
_TARGETED = tuple(
    re.compile(pattern)
    for pattern in (
        rf"{_SOURCE} (?:does not|doesn['’]t|did not|didn['’]t|fails? to|failed to) {_IDENTIFY} (?P<target>.+)",
        rf"{_SOURCE} (?:(?:has|had) )?never {_NEVER_REPORT} (?P<target>.+)",
        rf"{_SOURCE} (?:leaves|left) (?P<target>.+?) {_UNSPECIFIED}",
        rf"{_SOURCE} (?:omits|omitted) (?P<target>.+)",
        rf"{_SOURCE} lacks (?:any )?information (?:on|about) (?P<target>.+)",
        rf"{_SOURCE} (?:gives|provides|contains) no information (?:on|about) (?P<target>.+)",
        rf"{_SOURCE} (?:gives|provides) no (?:indication of )?(?P<target>.+)",
        (
            rf"(?:(?:{_SOURCE} (?:makes?|made|contains)|there (?:is|was)) )?"
            rf"no mention (?:(?:is |was )?made )?of (?P<target>.+?){_IN_SOURCE}"
        ),
        rf"no information (?:is|was) (?:{_MISSING}|available) (?:on|about) (?P<target>.+?){_IN_SOURCE}",
        rf"no information (?:on|about) (?P<target>.+?) (?:is|was) (?:{_MISSING}|available){_IN_SOURCE}",
        rf"no (?P<target>.+?) (?:(?:is|was|has been) )?{_MISSING}{_IN_SOURCE}",
        (
            r"(?P<target>.+?) (?:(?:is|was) (?:not|never)|isn['’]t|wasn['’]t|"
            rf"(?:has|had) (?:not|never) been) {_MISSING}{_IN_SOURCE}"
        ),
        rf"(?P<target>.+?) (?:is|was|remains|remained) {_UNSPECIFIED}{_IN_SOURCE}",
        rf"(?:there is )?insufficient information to (?:identify|determine|name) (?P<target>.+?){_IN_SOURCE}",
        rf"it (?:is not|was not|isn['’]t|wasn['’]t) {_MISSING} (?P<target>.+)",
        rf"{_CANNOT} (?:identify|determine|name|tell|provide) (?P<target>.+?){_IN_SOURCE}",
        rf"(?:i|we) (?:do not|don['’]t) know (?P<target>.+?){_IN_SOURCE}",
        rf"(?:{_ZH_SOURCE})?{_ZH_MISSING}(?P<target>.+)",
        rf"(?:{_ZH_SOURCE})?(?:缺少|缺乏|缺失|没有)(?P<target>.+?)(?:的)?(?:相关)?信息",
        rf"(?P<target>.+?)(?:在{_ZH_SOURCE})?(?:缺失|不详|未知|不明)",
        rf"(?P<target>.+?)(?:在{_ZH_SOURCE})?{_ZH_MISSING}",
        rf"(?P<target>.+?){_ZH_NEGATIVE}在{_ZH_SOURCE}{_ZH_REPORT}",
        rf"(?:我)?(?:无法|不能)(?:从{_ZH_SOURCE})?(?:确定|判断|知道|得知|给出|识别)(?P<target>.+)",
    )
)
_REFUSAL_CUE = re.compile(
    r"\b(?:no|not|never|cannot|can['’]t|[a-z]+n['’]t|unable|insufficient|"
    rf"{_UNSPECIFIED}|unavailable|unclear|omits|omitted|fails? to|failed to|lacks)\b"
    r"|未|不|无法|没有|没提|缺少|缺乏|缺失"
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
            r"manufacturer|maker|producer|manufacturing company|制造商|生产商|生产厂家|厂商|厂家"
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
            return reference == "" or reference == requested
    return False


def _refuses_target(body: str, question: str) -> bool:
    for pattern in _TARGETED:
        if match := pattern.fullmatch(body):
            target = re.sub(
                r"^(?:(?:a|an|any) |关于|有关)|(?:的)?(?:相关)?信息$|的姓名$",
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
