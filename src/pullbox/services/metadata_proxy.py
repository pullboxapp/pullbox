"""Operator-managed metadata proxy. A single encrypted row keeps updates atomic."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import httpx
import structlog

from pullbox.core import metadata_proxy
from pullbox.core.config_resolver import get_runtime_settings
from pullbox.core.encryption import decrypt_secret, encrypt_secret, is_encrypted
from pullbox.core.metadata_proxy import ProxySettings
from pullbox.models.config import SystemConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

KEY = "metadata_proxy_secret"
logger = structlog.get_logger(__name__)


def read_settings(row: SystemConfig | None) -> ProxySettings | None:
    if row is None:
        return ProxySettings()
    if is_encrypted(row.value):
        try:
            saved = ProxySettings.model_validate_json(decrypt_secret(row.value))
            # Before the switch, an opted-in pilot used its enabled proxy for LOCG.
            # Preserve that route until the next explicit save, never an explicit off.
            if (
                "locg" not in saved.model_fields_set
                and saved.enabled
                and get_runtime_settings().metadata_locg_experimental_enabled
            ):
                return saved.model_copy(update={"locg": True})
            return saved
        except ValueError:
            pass
    logger.warning("metadata_proxy_settings_unreadable")
    return None


async def load_proxy(session: AsyncSession) -> None:
    metadata_proxy.activate(read_settings(await session.get(SystemConfig, KEY)))


def public_settings(settings: ProxySettings | None) -> dict[str, Any]:
    current = settings or ProxySettings()
    return {
        **current.model_dump(exclude={"username", "password"}),
        "credentials_saved": bool(current.username),
        "warning": metadata_proxy.warning()
        if settings
        else (
            "The saved proxy cannot be read. Provider requests are paused. "
            "Re-enter settings or explicitly reset the proxy."
        ),
        "unreadable": settings is None,
    }


def resolve_draft(raw: bytes, saved: ProxySettings | None) -> ProxySettings:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        clear = data.pop("clear_credentials", False)
        if not isinstance(clear, bool):
            raise ValueError
        if saved:
            data.setdefault("locg", saved.locg)
        draft = ProxySettings.model_validate(data)
    except (ValueError, RecursionError):
        raise ValueError(
            "Check the proxy host, port, username and password. "
            "Choose at least one provider when enabled."
        ) from None
    if saved is None and not clear:
        raise ValueError("Reset the unreadable proxy before continuing.")
    if clear and draft.username:
        raise ValueError("Clear saved credentials or enter a new pair, not both.")
    if saved and saved.username and not draft.username and not clear:
        if saved.endpoint != draft.endpoint:
            raise ValueError("Re-enter or remove the saved credentials for a different proxy.")
        draft = draft.model_copy(update={"username": saved.username, "password": saved.password})
    return draft


async def save_proxy(session: AsyncSession, row: SystemConfig | None, draft: ProxySettings) -> None:
    payload = draft.model_dump()
    payload["username"], payload["password"] = draft.auth
    if row is None:
        row = SystemConfig(key=KEY, value_type="secret")
        session.add(row)
    row.value = encrypt_secret(json.dumps(payload))
    await session.commit()
    metadata_proxy.activate(draft)
    logger.info("metadata_proxy_saved", enabled=draft.enabled)


async def test_proxy_connection(draft: ProxySettings) -> str | None:
    """Never spend a provider request or send an API credential as a connectivity test."""
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                proxy=draft.proxy(),
                trust_env=False,
                timeout=httpx.Timeout(8, connect=4),
                follow_redirects=False,
            ) as client,
        ):
            response = await client.head("https://pullbox.app/")
            if 200 <= response.status_code < 400:
                return None
            return "The proxy connected, but pullbox.app did not accept the test request."
    except (TimeoutError, httpx.TimeoutException):
        return "Proxy connection timed out. Check the host and port."
    except (httpx.HTTPError, OSError, ImportError):
        return "Proxy connection failed. Check the type, address and credentials."
