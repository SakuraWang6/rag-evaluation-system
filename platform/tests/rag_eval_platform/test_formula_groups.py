"""TeX scripts attach one token or the entire explicit group to a base."""

import pytest

from rag_eval.evaluation.answers import canonical_formula
from tests.rag_eval_platform.test_answer_claims import _formula_case
from tests.rag_eval_platform.test_answer_scope import _artifact


@pytest.mark.parametrize(
    "bound,unbound,spaced",
    [
        ("x_{12}", "x_12", "x _ { 1 2 }"),
        ("a_{ij}", "a_ij", "a _ { i j }"),
        ("x^{12}", "x^12", "x ^ { 12 }"),
        ("a_{ij}+b", "a_ij+b", "a_{ i j } + b"),
        ("x_{eta}", r"x_{\eta}", "x _ { e t a }"),
        ("x^{eta}", "x^η", "x ^ { eta }"),
        (r"\frac{1}{x_12}", "1/x_12", "1/(x_12)"),
        (r"\frac{1}{ab}", "1/ab", "1/(ab)"),
        (r"\frac{P_{out}}{P_{in}}", r"\frac{P_out}{P_in}", "P_{out} / P_{in}"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_script_binding_is_checked_in_both_directions_after_release(
    tmp_path, bound, unbound, spaced, reverse
):
    grouped, plain = "$$" + bound + "$$", "$$" + unbound + "$$"
    gold, other = (plain, grouped) if reverse else (grouped, plain)
    case = _formula_case(tmp_path, "测量", gold)
    assert canonical_formula(grouped) != canonical_formula(plain)
    assert _artifact(case, gold).answer_judgment.value == "correct"
    assert _artifact(case, other).answer_judgment.status == "needs_review"
    equivalent = _artifact(case, rf"\( {spaced} \)").answer_judgment
    if reverse:
        assert equivalent.status == "needs_review"
    else:
        assert equivalent.value == "correct"


@pytest.mark.parametrize("op", ["_", "^"])
@pytest.mark.parametrize("token", ["1", "i", "β"])
def test_single_token_braces_and_spacing_are_presentation_only(op, token):
    expected = canonical_formula(f"x{op}{token}")
    for value in (f"x{op}{{{token}}}", f"x {op} {{ {token} }}", f"x {op} {token}"):
        assert canonical_formula(value) == expected
    assert canonical_formula(f"x{op}{{{token}2}}") != canonical_formula(
        f"x{op}{{{token}}}2"
    )


@pytest.mark.parametrize("expression", ["x_{12}×y", "a_{ij}=b×c", "x^{12}×y"])
def test_explicit_scalar_products_keep_their_script_groups(tmp_path, expression):
    for i, scope in enumerate(("标量乘法", "向量乘法")):
        case = _formula_case(tmp_path / str(i), scope, expression)
        equivalent = expression.replace("×", "⋅")
        other = equivalent.replace("{", "").replace("}", "")
        assert _artifact(case, other).answer_judgment.status == "needs_review"
        result = _artifact(case, equivalent).answer_judgment
        if scope == "标量乘法":
            assert result.value == "correct"
        else:
            assert result.status == "needs_review"
