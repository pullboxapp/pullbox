"""API key helpers shared by auth schemas and services."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, get_args

from pullbox.core.config_resolver import get_application_secret

# A new envelope and hash marker retire both previous key generations without
# changing stored rows or granting permissions to an existing credential.
API_KEY_HASH_PREFIX = "pb_kh3_"
API_KEY_PREFIX = "pb_k3_"
API_KEY_RANDOM_HEX_CHARS = 64
API_KEY_LENGTH = len(API_KEY_PREFIX) + API_KEY_RANDOM_HEX_CHARS
MAX_API_KEY_NAME_LENGTH = 100


class ApiScope(StrEnum):
    READ = "library:read"
    HEALTH = "health:read"
    READING_READ = "reading:read"
    READING_WRITE = "reading:write"
    # Historical labels referenced by disconnected workflow modules only.
    METADATA = "metadata:write"
    ACQUISITION = "acquisition:write"
    LIBRARY = "library:write"
    ADMIN = "admin"


PublicScope = Literal[ApiScope.READ, ApiScope.HEALTH, ApiScope.READING_READ, ApiScope.READING_WRITE]
PUBLIC_SCOPES: tuple[PublicScope, ...] = get_args(PublicScope)


def checked_grants(values: object) -> tuple[PublicScope, ...]:
    if not isinstance(values, list) or not values:
        raise ValueError("Choose at least one permission.")
    if any(not isinstance(v, str) or v not in PUBLIC_SCOPES for v in values):
        raise ValueError("Unsupported permission.")
    if len(set(values)) != len(values):
        raise ValueError("Choose each permission once.")
    if ApiScope.READING_WRITE in values and ApiScope.READING_READ not in values:
        raise ValueError("Updating reading activity also requires reading access.")
    return tuple(next(scope for scope in PUBLIC_SCOPES if scope == v) for v in values)


def hash_api_key(raw_key: str) -> str:
    """Return the database hash for a raw API key."""
    digest = hmac.new(
        get_application_secret().encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{API_KEY_HASH_PREFIX}{digest}"


def is_well_formed_api_key(raw_key: str) -> bool:
    """Return True when a key has the expected Pullbox API-key envelope."""
    return raw_key.startswith(API_KEY_PREFIX) and len(raw_key) == API_KEY_LENGTH


def normalize_api_key_name(name: str) -> str:
    """Trim and collapse whitespace in user-facing API key names."""
    normalized = " ".join(name.split())
    if not normalized:
        msg = "API key name must not be blank."
        raise ValueError(msg)
    if len(normalized) > MAX_API_KEY_NAME_LENGTH:
        msg = f"API key name must be at most {MAX_API_KEY_NAME_LENGTH} characters."
        raise ValueError(msg)
    return normalized


def api_key_expiration_is_before_today(
    expires_at: datetime,
    *,
    now: datetime | None = None,
) -> bool:
    """Return whether an API-key expiration timestamp falls before today's date."""
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    else:
        reference = reference.astimezone(UTC)

    if expires_at.tzinfo is None:
        normalized_expiry = expires_at.replace(tzinfo=UTC)
    else:
        normalized_expiry = expires_at.astimezone(UTC)

    return normalized_expiry.date() < reference.date()
