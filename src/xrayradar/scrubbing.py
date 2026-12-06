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
from typing import Any, Dict, List, Mapping, Pattern, Tuple

FILTERED = "[Filtered]"

_PATTERNS: List[Tuple[Pattern[str], str]] = [
    # Postgres unique / foreign key violations: Key (col, col2)=(v1, v2) ...
    # The column list may contain one level of nested parentheses, as with
    # expression indexes: Key (lower(email::text))=(...)
    (re.compile(r"(Key \((?:[^()]|\([^()]*\))*\)=\().*?(\)(?=[\s.,;]|$))", re.MULTILINE),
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


# Headers that carry credentials. Integrations never record these.
CREDENTIAL_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-forwarded-authorization",
    "x-csrftoken",
    "x-csrf-token",
    "x-xsrf-token",
    "x-xrayradar-token",
})

# Headers that carry the end user's IP address (set by proxies, CDNs and load
# balancers). Dropped unless send_default_pii is enabled.
IP_HEADERS = frozenset({
    "x-forwarded-for",
    "x-original-forwarded-for",
    "x-real-ip",
    "forwarded",
    "true-client-ip",
    "cf-connecting-ip",
    "x-client-ip",
    "x-cluster-client-ip",
    "fastly-client-ip",
})


def filter_headers(headers: Mapping[str, Any], drop_ip: bool = False) -> Dict[str, Any]:
    """Return a copy of ``headers`` without credential headers (and IP headers
    when ``drop_ip`` is True). Matching is case-insensitive."""
    blocked = CREDENTIAL_HEADERS | IP_HEADERS if drop_ip else CREDENTIAL_HEADERS
    return {
        k: v for k, v in headers.items()
        if not (isinstance(k, str) and k.lower() in blocked)
    }
