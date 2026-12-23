"""Named dollar denominations shared by source validation and answer scoring."""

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
DOLLAR_CODES = {
    f"{prefix} {noun}".strip(): code
    for prefix, code in _DOLLAR_PREFIXES.items()
    for noun in ("dollar", "dollars")
}
DOLLAR_PATTERN = (
    "(?:"
    + "|".join(
        re.escape(name).replace(r"\ ", r"\s+")
        for name in sorted(DOLLAR_CODES, key=len, reverse=True)
    )
    + ")"
)
