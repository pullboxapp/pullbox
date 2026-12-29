"""Diagnostic package sanitization helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import Enum
from itertools import islice
from pathlib import Path

from pullbox.core.log_sanitizer import _REDACTED as _LOG_REDACTED
from pullbox.core.log_sanitizer import sanitize_log_value

REDACTED = "[REDACTED]"
_PRIVATE = re.compile(
    r"password|passwd|token|secret|apikey|auth(?:orization)?(?:header)?$|cookie|credential|"
    r"privatekey|accesskey|accountkey|csrf|headers|encrypted|proxyurl|dburl|connectionstring|"
    r"payload|rawxml|snapshotjson|beforestate|afterstate|stacktrace|traceback|^exception$|"
    r"^argv$|^host(?:name)?$|^containeridguess$|^cwd$|^username$|^sessionid$|path$"
)
_ASSIGNMENT = re.compile(
    r"(?i)(?:passw(?:or)?d|token|secret|api[_-]?key|cookie|authorization|credentials?|"
    r"private[_-]?key|access[_-]?key|csrf|signature|sessionid)['\"]?\s*[:=]|"
    r"\b(?:Basic|Bearer)\s+\S+|-----BEGIN .*PRIVATE KEY|<\?xml|<(?:ComicInfo|MetronInfo)\b"
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_PATH = re.compile(r"(?:^|\s)(?:/[^\s/]|[A-Za-z]:[\\/]|\\\\)")


def _private_key(key: str) -> bool:
    return bool(_PRIVATE.search(re.sub("[^a-z0-9]", "", key.lower())))


def sanitize_package(value: object, *, key: str = "", depth: int = 0) -> object:
    """Final export boundary. Do not stringify unknown objects or opaque payloads."""
    if depth > 12 or _private_key(key):
        return REDACTED
    if isinstance(value, Mapping):
        name = value.get("key")
        return {
            str(k): sanitize_package(
                v, key=name if k == "value" and isinstance(name, str) else str(k), depth=depth + 1
            )
            for k, v in islice(value.items(), 2000)
            if isinstance(k, str)
            and len(k) <= 180
            and not (_URL.search(k) or _ASSIGNMENT.search(k) or _PATH.search(k))
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_package(v, depth=depth + 1) for v in value[:2000]]
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        if len(value) > 4096 or _ASSIGNMENT.search(value) or value.lstrip().startswith(("{", "[")):
            return REDACTED
        text = _URL.sub("[URL]", value)
        if _PATH.search(text):
            return REDACTED
        return coerce_json_safe(text, key=key)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return REDACTED


def coerce_json_safe(value: object, *, key: str | None = None) -> object:
    """Return a JSON-safe, sanitized representation of a diagnostic value."""
    if isinstance(value, Path):
        value = str(value)
    elif isinstance(value, datetime):
        value = value.isoformat()
    elif isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    elif isinstance(value, Mapping):
        return {
            str(child_key): coerce_json_safe(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [coerce_json_safe(item) for item in value]
    elif isinstance(value, Enum):
        value = str(value)

    sanitized = sanitize_log_value(value, key=key)
    if sanitized == _LOG_REDACTED:
        return REDACTED
    return sanitized


def redact_value(key: str, value: str) -> str:
    """Redact sensitive config values."""
    if _private_key(key):
        return REDACTED
    return value
