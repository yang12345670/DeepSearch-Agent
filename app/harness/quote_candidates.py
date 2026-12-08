"""Provider-safe quote anchors without rewriting or joining original text."""
from __future__ import annotations

import re


# Strict provider enums mishandle controls, ASCII quotes and backslashes. Splitting
# keeps each anchor an exact original span; full source text stays untouched.
_QUOTE_BREAK = re.compile(r'[\x00-\x1f\x7f-\x9f"\\]+')


def exact_quote_candidates(text: str, max_chars: int = 160) -> list[str]:
    """Return unique nonblank contiguous spans; an unquotable source gives []."""
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError('Quote window must be a positive integer')
    return list(dict.fromkeys(
        quote for line in _QUOTE_BREAK.split(text)
        for start in range(0, len(line), max_chars)
        if (quote := line[start:start + max_chars]).strip()))
