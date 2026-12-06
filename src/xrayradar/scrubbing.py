"""
Scrubbing of sensitive values that commonly leak into exception messages.

Database drivers often echo row values into error text, for example:

- PostgreSQL: ``DETAIL:  Key (email)=(alice@example.com) already exists.``
- PostgreSQL: ``DETAIL:  Failing row contains (1, alice@example.com, null).``
- SQLAlchemy: ``[parameters: ('alice@example.com', 'secret')]``

When ``send_default_pii`` is False (the default) the client runs ``scrub_text``
over the event message and exception values before sending.
"""

import re
from typing import List, Pattern, Tuple

FILTERED = "[Filtered]"

_PATTERNS: List[Tuple[Pattern[str], str]] = [
    # Postgres unique / foreign key violations: Key (col, col2)=(v1, v2) ...
    (re.compile(r"(Key \([^)]*\)=\().*?(\)(?=[\s.,;]|$))", re.MULTILINE),
     r"\1" + FILTERED + r"\2"),
    # Postgres not-null / check violations: Failing row contains (...).
    (re.compile(r"(Failing row contains \().*(\)\.?)\s*$", re.MULTILINE),
     r"\1" + FILTERED + r"\2"),
    # SQLAlchemy statement parameters, up to the closing bracket at end of line.
    (re.compile(r"(\[parameters: ).*?(\])(?=\s*$|\s*\n|\s*\(Background)",
                re.MULTILINE | re.DOTALL),
     r"\1" + FILTERED + r"\2"),
]


def scrub_text(text: str) -> str:
    """Replace known sensitive value patterns in ``text`` with ``[Filtered]``."""
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
