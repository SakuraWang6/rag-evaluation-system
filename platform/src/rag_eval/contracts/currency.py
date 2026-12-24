"""Currency vocabulary shared by source validation and answer scoring."""

import re

# Match the longest name first. A later match on "dollars" alone would
# silently turn "Canadian dollars" into a USD annotation.
_DOLLAR_PREFIXES = {
    "": "usd",
    "us": "usd",
    "u.s.": "usd",
    "united states": "usd",
    "american": "usd",
    "canadian": "cad",
    "australian": "aud",
    "hong kong": "hkd",
    "new zealand": "nzd",
    "singapore": "sgd",
    "taiwan": "twd",
    "new taiwan": "twd",
}
_NAME_CODES = {
    f"{prefix} {noun}".strip(): code
    for prefix, code in _DOLLAR_PREFIXES.items()
    for noun in ("dollar", "dollars")
}
_NAME_CODES.update(
    {
        "euro": "eur",
        "euros": "eur",
        "pound": "gbp",
        "pounds": "gbp",
        "pound sterling": "gbp",
        "pounds sterling": "gbp",
        "yuan": "cny",
        "renminbi": "cny",
        "chinese yuan": "cny",
        "chinese renminbi": "cny",
        "yen": "jpy",
        "japanese yen": "jpy",
        "indian rupee": "inr",
        "indian rupees": "inr",
    }
)
NAME_PATTERN = (
    "(?:"
    + "|".join(
        re.escape(name).replace(r"\ ", r"\s+")
        for name in sorted(_NAME_CODES, key=len, reverse=True)
    )
    + ")"
)
_CODES = (
    "usd",
    "eur",
    "gbp",
    "jpy",
    "cny",
    "cad",
    "aud",
    "hkd",
    "inr",
    "chf",
    "nzd",
    "sgd",
    "twd",
    "krw",
    "zar",
    "sek",
    "mxn",
    "brl",
    "usdt",
)
CODE_PATTERN = "(?:" + "|".join((*_CODES, "rmb")) + ")"
_CJK_NAMES = {
    "美元": "usd",
    "欧元": "eur",
    "人民币元": "cny",
    "人民币": "cny",
    "日元": "jpy",
    "日圆": "jpy",
    "印度卢比": "inr",
    "英镑": "gbp",
    "港元": "hkd",
    "澳元": "aud",
    "加元": "cad",
    "元": "cny",
}
CJK_PATTERN = "(?:" + "|".join(_CJK_NAMES) + ")"
ALIASES = {
    **{code: code for code in _CODES},
    **_NAME_CODES,
    **_CJK_NAMES,
    "rmb": "cny",
    "$": "usd",
    "us$": "usd",
    "c$": "cad",
    "ca$": "cad",
    "a$": "aud",
    "au$": "aud",
    "hk$": "hkd",
    "nz$": "nzd",
    "€": "eur",
    "£": "gbp",
    "₹": "inr",
    # The symbol alone cannot distinguish yuan from yen.
    "¥": "¥",
    "￥": "¥",
}


def compatible_currencies(codes: set[str]) -> bool:
    return len(codes) <= 1 or codes in ({"¥", "cny"}, {"¥", "jpy"})
