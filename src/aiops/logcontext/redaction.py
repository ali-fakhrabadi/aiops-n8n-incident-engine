"""Remove credentials from text before it is stored, logged or shown to an LLM.

Applications log secrets by accident (connection strings, Authorization headers, debug
dumps of configuration), and alert rules can copy them into annotations. Everything
collected passes through here first; a false positive costs a few words of context, a
false negative leaks a credential.
"""

from __future__ import annotations

import re
from collections.abc import Hashable, Mapping, Sequence

REDACTED = "[REDACTED]"
REDACTED_KEY = "[REDACTED PRIVATE KEY]"

_BEGIN_KEY = r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
_END_KEY = r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"

_NAMES = (
    r"(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|credentials?|session[_-]?id|cookie)"
)
# A name like token_count or password_length, followed by a number, holds no secret.
_NOT_A_COUNT = (
    r"(?![\w.-]*[_-](?:count|counts|length|limit|size|ttl|seconds|total)"
    r"[\"']?\s*[:=]\s*[\"']?\d+\b)"
)
# The key of a pair, up to where its value starts.
_KEY = rf"(?i)\b{_NOT_A_COUNT}([\w.-]*{_NAMES}[\w.-]*[\"']?\s*[:=]\s*)"
_PASS_KEY = rf"(?i)\b{_NOT_A_COUNT}([\w.-]*(?:password|passwd|passphrase|pwd)[\w.-]*\s*[:=]\s*)"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # -----BEGIN ... PRIVATE KEY----- blocks, or what is left of them.
    (re.compile(rf"{_BEGIN_KEY}.*?(?:{_END_KEY}|\Z)", re.DOTALL), REDACTED_KEY),
    # Credentials embedded in URLs: scheme://user:password@host, the user may be empty.
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]*:[^/\s@]+@"), rf"\1{REDACTED}@"),
    # Authorization headers, whatever the scheme (Bearer, Basic, Token, ApiKey, ...).
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?(?:[a-z][\w-]*[ \t]+)?)"
            r"(?!\[REDACTED|[a-z][\w-]*[ \t]+\[REDACTED)[^\s\"',]+"
        ),
        rf"\1{REDACTED}",
    ),
    # The same schemes without the header's name. "basic plan" is not a credential, so
    # Basic needs something that looks encoded.
    (re.compile(r"(?i)\b(bearer)\s+[a-z0-9\-._~+/]+=*"), rf"\1 {REDACTED}"),
    (
        re.compile(r"\b([Bb]asic|BASIC)\s+(?=[A-Za-z0-9+/]*[A-Z0-9+/=])[A-Za-z0-9+/]{8,}=*"),
        rf"\1 {REDACTED}",
    ),
    # JSON Web Tokens.
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), REDACTED),
    # AWS access key IDs.
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    # A quoted value ends at its closing quote, spaces included.
    (re.compile(_KEY + r"\"(?:[^\"\\]|\\.)*(?:\"|$)"), rf'\1"{REDACTED}"'),
    (re.compile(_KEY + r"'(?:[^'\\]|\\.)*(?:'|$)"), rf"\1'{REDACTED}'"),
    # A passphrase without quotes may hold spaces: everything up to the next key, comma or
    # semicolon goes.
    (
        re.compile(_PASS_KEY + r"(?![\"'])[^\s\"',;&}]+(?:[ \t]+(?![\w.-]+\s*[:=])[^\s\"',;&}]+)*"),
        rf"\1{REDACTED}",
    ),
    # Other key=value pairs whose key names a secret.
    (re.compile(_KEY + r"(?!\[REDACTED)[^\s\"',;&}]+"), rf"\1{REDACTED}"),
)
_SECRET_KEY = re.compile(rf"(?i){_NAMES}")
_BEGIN = re.compile(_BEGIN_KEY)
_END = re.compile(_END_KEY)
# A line of a PEM body: base64, or a header such as "DEK-Info: ...".
_KEY_BODY = re.compile(r"\s*(?:[A-Za-z0-9+/=]{16,}|[A-Za-z0-9+/]+={1,2}|[A-Za-z-]+: .*|)\s*")


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_fields(fields: Mapping[str, str]) -> dict[str, str]:
    """Labels or annotations: each value cleaned, and hidden if its key names a secret."""
    return {
        key: REDACTED if value and _SECRET_KEY.search(key) else redact(value)
        for key, value in fields.items()
    }


def redact_lines(lines: Sequence[tuple[Hashable, str]]) -> list[str]:
    """Clean log lines given as (stream, text), in time order.

    A private key printed over several lines arrives as several log lines, of which only
    the first and the last say what they are; the lines between them go too. A window that
    starts or ends in the middle of a key is covered from the marker it does contain.
    """
    key_lines: set[int] = set()
    open_streams: set[Hashable] = set()
    candidates: dict[Hashable, list[int]] = {}  # key-like lines just before, per stream
    for index, (stream, text) in enumerate(lines):
        if _BEGIN.search(text):
            candidates[stream] = []
            if _END.search(text) is None:
                open_streams.add(stream)
        elif _END.search(text):
            key_lines.update([*candidates.pop(stream, []), index])
            open_streams.discard(stream)
        elif _KEY_BODY.fullmatch(text):
            candidates.setdefault(stream, []).append(index)
            if stream in open_streams:
                key_lines.add(index)
        else:
            candidates.pop(stream, None)
            open_streams.discard(stream)
    return [
        REDACTED_KEY if index in key_lines else redact(text)
        for index, (_, text) in enumerate(lines)
    ]
