"""Display-only formula normalization for deterministic judgments."""

from __future__ import annotations

import re
import unicodedata

from rag_eval.evaluation._answer_semantics import AnswerScore, AnswerVerdict

# Normalize presentation only. NFKC would turn superscripts into ordinary
# digits, and case folding would merge variables such as W and w.
_FORMULA_WRAPPERS = (("$$", "$$"), ("$", "$"), (r"\(", r"\)"), (r"\[", r"\]"))
_SCRIPT = re.compile(r"(?<!\\) *([_^]) *(?:\{ *((?:[^\W_] *)+)\}|([^\W_]))")
# Only a single base and its explicit scripts form an indivisible denominator.
# With 1/(x_12), dropping parentheses could move the baseline 2 outside it.
_FORMULA_ATOM = re.compile(r"(?:[^\W\d_](?:[_^](?:[^\W_]|\{[^\W_]+\}))*|\d+(?:\.\d+)?)")
# Allow simple script groups in a fraction without deleting their delimiters.
_OPERAND = r"((?:[^{}]|\{[^\W_]+\})+)"
_FRACTION = re.compile(rf"\\frac\s*\{{{_OPERAND}\}}\s*\{{{_OPERAND}\}}")
_VECTOR_COMMAND = r"\\(?:mathbf|boldsymbol|bm|overrightarrow)"
_VECTOR = rf"(?:[^\W\d_]⃗|{_VECTOR_COMMAND}\{{[^\W\d_]\}})"
_VECTOR_PRODUCT = re.compile(rf"\(({_VECTOR}[×⋅]{_VECTOR})\)")
_PRODUCTS = str.maketrans({"×": "*", "⋅": "*"})
_VECTOR_CONTEXT = re.compile(
    r"\b(?:vectors?|(?:dot|cross|inner|outer|scalar) products?)\b"
    r"|向量|矢量|点积|叉积|内积|外积|点乘|叉乘|数量积|标量积"
)
# Preserve case and variant forms when comparing TeX and Unicode variables.
_GREEK_COMMANDS = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ϵ",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "pi": "π",
    "rho": "ρ",
    "sigma": "σ",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "ϕ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    "varepsilon": "ε",
    "vartheta": "ϑ",
    "varpi": "ϖ",
    "varrho": "ϱ",
    "varsigma": "ς",
    "varphi": "φ",
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
}
# Only plain Latin and Greek letters can be scalar variables here. A broad
# Unicode word class would also admit mathematical bold vector notation.
_PLAIN_SIDE = re.compile(
    r"(?:[A-Za-zΑ-Ωα-ω0-9_+*/^().×⋅-]|[_^]\{[A-Za-zΑ-Ωα-ω0-9]+\})+"
)
_NUMERIC_SIDE = re.compile(r"[0-9+*/^().×⋅-]+")


def _script(match: re.Match[str]) -> str:
    # Bare TeX scripts bind one token. In x_12 the 2 is on the baseline.
    body = (match[2] or match[3]).replace(" ", "")
    return match[1] + (body if len(body) == 1 else "{" + body + "}")


def canonical_formula(value: str) -> str:
    formula = unicodedata.normalize("NFC", value).strip()
    for opening, closing in _FORMULA_WRAPPERS:
        if formula.startswith(opening) and formula.endswith(closing):
            inner = formula[len(opening) : -len(closing)]
            if opening not in inner and closing not in inner:
                formula = inner.strip()
            break
    formula = re.sub(r"\\(?:left|right)\s*(?=[()\[\]])", "", formula)
    # Dot and cross are different operators. Only substitute display aliases
    # here, leaving any scalar interpretation to the frozen Gold below.
    formula = re.sub(r"\\times(?![a-zA-Z])", "×", formula)
    formula = re.sub(r"\\cdot(?![a-zA-Z])|·", "⋅", formula)
    formula = re.sub(
        r"\\([a-zA-Z]+)", lambda m: _GREEK_COMMANDS.get(m[1], m[0]), formula
    )
    formula = re.sub(
        r"\\vec\s*\{\s*([^\W\d_])\s*\}|\\vec\s+([^\W\d_])", r"\1\2⃗", formula
    )
    formula = re.sub(
        rf"({_VECTOR_COMMAND})\s*\{{\s*([^\W\d_])\s*\}}", r"\1{\2}", formula
    )
    formula = formula.replace("−", "-")
    # Recognize the spelled-out efficiency label only as the full left side.
    # Inside an expression, the three letters in x_{eta} are distinct from η.
    formula = re.sub(r"^(?:\\mathrm\{eta\}|eta)(?=\s*=)", "η", formula)
    # Remove spacing around operators without joining distinct identifiers
    # or fusing a factorial followed by equality into an inequality.
    formula = _SCRIPT.sub(_script, re.sub(r"\s+", " ", formula))
    formula = re.sub(r"(?<=[\w⃗)\]}]) (?=[=+*/^(),×⋅-])", "", formula)
    formula = re.sub(r"(?<=[=+*/^(),×⋅-]) (?=[\w(\\])", "", formula)
    # Parentheses on an individual vector or on a complete product side
    # are redundant. Keep function calls and nested product grouping intact.
    formula = re.sub(rf"(?<![\w⃗\\])\(({_VECTOR})\)(?=[×⋅)]|$)", r"\1", formula)
    return "=".join(_normalize_side(side) for side in formula.split("="))


def _normalize_side(side: str) -> str:
    if product := _VECTOR_PRODUCT.fullmatch(side):
        return product[1]
    # Only an entire side can be rewritten without knowing precedence in
    # the surrounding expression. x/\frac{a}{b} must not become x/a/b.
    fraction = _FRACTION.fullmatch(side)
    if not fraction:
        return side
    operands = (part.strip() for part in fraction.groups())
    return "/".join(
        part if _FORMULA_ATOM.fullmatch(part) else f"({part})" for part in operands
    )


def _scalar_multiplication(gold: str, question: str) -> bool:
    """Require numeric factors, a scalar question or explicit ordinary '*' Gold."""
    sides = gold.split("=")
    if _VECTOR_CONTEXT.search(question) or not all(
        _PLAIN_SIDE.fullmatch(side) for side in sides
    ):
        return False
    if re.search(r"\bscalars?\b|标量", question):
        return True
    # An output name such as A in A=3×4 isn't a factor. The caller compares
    # every side exactly apart from product signs, so A still has to match.
    return all(
        _NUMERIC_SIDE.fullmatch(side) for side in sides if "×" in side or "⋅" in side
    )


def score_formula(answer: str, accepted: list[str], question: str) -> AnswerScore:
    candidate = canonical_formula(answer)
    canonicals = {canonical_formula(value) for value in accepted}
    canonicals.discard("")
    if candidate and candidate in canonicals:
        return AnswerScore(AnswerVerdict.PASS, "normalized formula matched exactly")
    products = candidate.translate(_PRODUCTS)
    variants = [gold for gold in canonicals if gold.translate(_PRODUCTS) == products]
    if any(_scalar_multiplication(gold, question) for gold in variants):
        return AnswerScore(AnswerVerdict.PASS, "scalar multiplication matched")
    if variants:
        return AnswerScore(
            AnswerVerdict.NEEDS_REVIEW,
            "product operator differs and scalar multiplication is not established",
        )
    return AnswerScore(
        AnswerVerdict.NEEDS_REVIEW,
        "formula equivalence requires a versioned parser or AST evaluator",
    )
