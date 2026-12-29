"""Sensitive data log sanitizer — shared helpers for redacting secrets.

Provides a structlog processor plus reusable sanitization helpers that scrub
sensitive data before it reaches renderers or DB-backed log stores. Handles
key-name matching, URL query parameter redaction, URL/DSN basic-auth
redaction, Bearer token stripping, and nested dictionary/list sanitization.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

import structlog  # noqa: TC002 — used at runtime in processor signatures

_REDACTED = "***REDACTED***"

# Key names (lowercased) that indicate a sensitive value
_SENSITIVE_KEY_PATTERNS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "api-key",
        "api key",
        "cookie",
        "credential",
        "authorization",
        "auth_token",
        "secret_key",
        "private_key",
        "access_key",
    }
)

# Key names that look sensitive but are NOT secrets
_EXCLUDED_KEY_PATTERNS: frozenset[str] = frozenset(
    {
        "token_type",
    }
)

# URL query parameters that contain secrets
_URL_PARAM_RE = re.compile(
    r"([?&])(apikey|api_key|api-key|token|password|secret)=([^&\s]*)",
    re.IGNORECASE,
)

# Secret-looking key/value assignments in free-form exception or provider text.
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"""\b((?:[\w-]{0,64})?(?:password|passwd|api[-_ ]?key|secret|token|credential|"""
    r"""secret_key|private_key|access_key)["']?[ \t]*[:=][ \t]*)"""
    r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s&,'"\\)]+)""",
    re.IGNORECASE,
)

# Header values may contain spaces, commas and several semicolon-separated secrets.
_HEADER_RE = re.compile(
    r"""\b((?:authorization|(?:set-)?cookie)["']?[ \t]*[:=][ \t]*)[^\r\n]+""", re.IGNORECASE
)

# Bearer tokens in header values
_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _is_sensitive_key(key: str) -> bool:
    """Return True if a key name indicates a sensitive field."""
    lower = key.lower()
    if lower in _EXCLUDED_KEY_PATTERNS:
        return False
    return any(pat in lower for pat in _SENSITIVE_KEY_PATTERNS)


def _scheme_start(value: str, scheme_end: int) -> int | None:
    start = scheme_end - 1
    while start >= 0 and (value[start].isalnum() or value[start] in {"+", ".", "-"}):
        start -= 1
    start += 1
    if start >= scheme_end or not value[start].isalpha():
        return None
    return start


def _redact_url_basic_auth(value: str) -> str:
    """Redact credentials embedded in URLs without regex backtracking."""
    pieces: list[str] = []
    cursor = 0
    while True:
        scheme_end = value.find("://", cursor)
        if scheme_end == -1:
            pieces.append(value[cursor:])
            break

        scheme_start = _scheme_start(value, scheme_end)
        auth_start = scheme_end + 3
        if scheme_start is None:
            pieces.append(value[cursor:auth_start])
            cursor = auth_start
            continue

        boundary = auth_start
        while boundary < len(value) and value[boundary] not in {"/", " ", "\t", "\r", "\n"}:
            boundary += 1
        at_index = value.find("@", auth_start, boundary)
        if at_index == -1 or at_index == auth_start:
            pieces.append(value[cursor:auth_start])
            cursor = auth_start
            continue

        pieces.append(value[cursor:auth_start])
        pieces.append(_REDACTED)
        pieces.append("@")
        cursor = at_index + 1

    return "".join(pieces)


def _sanitize_value(value: str) -> str:
    """Redact sensitive patterns found inside a string value."""
    result = _redact_url_basic_auth(value)
    if _URL_PARAM_RE.search(result):
        result = _URL_PARAM_RE.sub(rf"\1\2={_REDACTED}", result)
    if "=" in result or ":" in result:
        result = _HEADER_RE.sub(rf"\1{_REDACTED}", result)
        result = _SENSITIVE_ASSIGNMENT_RE.sub(rf"\1{_REDACTED}", result)
    if "bearer " in result.lower():
        result = _BEARER_RE.sub(rf"\1{_REDACTED}", result)
    result = result.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    result = _CONTROL_CHARS_RE.sub(lambda match: f"\\x{ord(match.group(0)):02x}", result)
    return result


_MAX_SANITIZE_DEPTH = 5


def _sanitize_dict(d: dict[str, object], _depth: int = 0) -> dict[str, object]:
    """Recursively sanitize a nested dictionary up to a depth limit."""
    cleaned: dict[str, object] = {}
    for key, value in d.items():
        cleaned[key] = sanitize_log_value(value, key=key, depth=_depth)
    return cleaned


def sanitize_log_string(value: str) -> str:
    """Return a sanitized string safe to persist or render in logs."""
    return _sanitize_value(value)


def sanitize_log_value(
    value: object,
    *,
    key: str | None = None,
    depth: int = 0,
) -> object:
    """Recursively sanitize one value for logging sinks."""
    if key is not None and _is_sensitive_key(key):
        return _REDACTED
    if isinstance(value, str):
        return _sanitize_value(value)

    if isinstance(value, Mapping):
        if depth >= _MAX_SANITIZE_DEPTH:
            return _REDACTED
        cleaned: dict[str, object] = {}
        for nested_key, nested_value in value.items():
            cleaned[str(nested_key)] = sanitize_log_value(
                nested_value,
                key=str(nested_key),
                depth=depth + 1,
            )
        return cleaned

    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        if depth >= _MAX_SANITIZE_DEPTH:
            return _REDACTED
        return [sanitize_log_value(item, depth=depth + 1) for item in value]

    return value


def sanitize_log_mapping(data: Mapping[str, Any]) -> dict[str, object]:
    """Return a sanitized shallow-or-nested mapping for log persistence."""
    return {
        str(key): sanitize_log_value(value, key=str(key), depth=0) for key, value in data.items()
    }


def sanitize_sensitive_data(
    _logger: object,
    _method_name: str,
    event_dict: structlog.types.EventDict,
) -> structlog.types.EventDict:
    """Structlog processor: redact sensitive values from log events.

    Handles three categories of sensitive data:
    1. Key names matching known secret patterns (password, api_key, etc.)
    2. String values containing URL query parameters with secrets
    3. String values containing Bearer tokens
    4. Recursively nested dictionaries (up to depth limit)
    """
    for key in list(event_dict):
        event_dict[key] = sanitize_log_value(event_dict[key], key=key)

    return event_dict
