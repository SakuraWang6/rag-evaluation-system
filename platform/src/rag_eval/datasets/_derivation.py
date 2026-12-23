"""Exact arithmetic for the small, reviewable subset of TAT-QA derivations."""

from __future__ import annotations

import operator
import re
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


def normalize_witness_signs(text: str) -> str:
    """Keep a separated sign attached to its operand, including before a symbol."""
    text = text.replace("−", "-").replace("－", "-").replace("＋", "+")
    return re.sub(r"([+-])\s*([$€£¥]\s*)?(?=\d)", r"\2\1", text)


def _calculate(source: str) -> tuple[Fraction, set[Decimal]]:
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

    def expression(minimum: int) -> Fraction:
        nonlocal index
        if tokens[index] == "(":
            index += 1
            result = expression(1)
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
            operands.add(number)
            result = Fraction(number)
            index += 1
        while (priority := _PRECEDENCE.get(tokens[index], 0)) >= minimum:
            op = tokens[index]
            index += 1
            right = expression(priority + 1)
            if op == "/" and not right:
                raise ImportIssue("unverifiable_derivation")
            result = _OPERATION[op](result, right)
        return result

    result = expression(1)
    if tokens[index] or len(tokens) == 2:
        raise ImportIssue("unverifiable_derivation")
    return result, operands


def verify_derivation(
    source: str, expected: Decimal, witnesses: list[str], *, percent: bool
) -> None:
    """Never evaluate source code or look for operands outside the cited objects."""
    result, operands = _calculate(source)
    supported = {
        Decimal(match[1].replace(",", ""))
        for text in witnesses
        for match in _WITNESS.finditer(normalize_witness_signs(text))
    }
    constants = {Decimal(100)} if percent else set()
    if not operands.intersection(supported) or operands - supported - constants:
        raise ImportIssue("unmappable_evidence")
    if result != expected:
        raise ImportIssue("arithmetic_mismatch")
