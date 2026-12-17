"""Operator-managed metadata proxy. A single encrypted row keeps updates atomic."""

from __future__ import annotations

import asyncio
import json
import os
import ssl
from typing import TYPE_CHECKING, Any

import httpx
import structlog

from pullbox.core import metadata_proxy
from pullbox.core.config_resolver import get_runtime_settings
from pullbox.core.encryption import decrypt_secret, encrypt_secret, is_encrypted
from pullbox.core.metadata_proxy import DirectLocg, ProxySettings, TrawlRoute
from pullbox.models.config import SystemConfig

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

KEY = "metadata_proxy_secret"
LOCG_ACCESS_KEY = "metadata_locg_enabled"
TRAWL_KEY = "locg_trawl_route"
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
    await load_trawl(session)
    row = await session.get(SystemConfig, LOCG_ACCESS_KEY)
    metadata_proxy.activate_locg(row.value == "true" if row is not None else None)


def public_locg_access() -> dict[str, Any]:
    route = metadata_proxy.configured_locg_route()
    if isinstance(route, DirectLocg):
        name = "direct"
    elif isinstance(route, TrawlRoute):
        name = "trawl"
    else:
        name = "proxy" if route else "unavailable"
    return {"enabled": metadata_proxy.locg_enabled(), "route": name}


def _access_row(enabled: bool) -> SystemConfig:
    return SystemConfig(key=LOCG_ACCESS_KEY, value=json.dumps(enabled), value_type="bool")


async def save_locg_access(session: AsyncSession, enabled: bool) -> None:
    await session.merge(_access_row(enabled))
    await session.commit()
    metadata_proxy.activate_locg(enabled)
    logger.info("locg_access_saved", enabled=enabled)


def _preserve_locg_access(session: AsyncSession) -> bool | None:
    # Freeze the previous opt-in in the same transaction as the first route edit.
    # Otherwise adding a proxy could enable LOCG on the next startup.
    if metadata_proxy._locg_enabled is not None:
        return None
    enabled = metadata_proxy.locg_enabled()
    session.add(_access_row(enabled))
    return enabled


def trawl_enabled() -> bool:
    route = metadata_proxy._trawl
    return bool(route and route.enabled)


def public_settings(settings: ProxySettings | None) -> dict[str, Any]:
    current = settings or ProxySettings()
    return {
        **current.model_dump(exclude={"username", "password"}),
        "credentials_saved": bool(current.username),
        "locg_via_trawl": trawl_enabled(),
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


def _stage_proxy(session: AsyncSession, row: SystemConfig | None, draft: ProxySettings) -> None:
    payload = draft.model_dump()
    payload["username"], payload["password"] = draft.auth
    if row is None:
        row = SystemConfig(key=KEY, value_type="secret")
        session.add(row)
    row.value = encrypt_secret(json.dumps(payload))


async def save_proxy(session: AsyncSession, row: SystemConfig | None, draft: ProxySettings) -> None:
    access = _preserve_locg_access(session) if draft.locg or metadata_proxy.locg_proxy() else None
    _stage_proxy(session, row, draft)
    await session.commit()
    if access is not None:
        metadata_proxy.activate_locg(access)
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


# LOCG through TRAWL. The route holds no secrets, so it is stored as plain JSON.
# Its optional LOCG-only upstream proxy has credentials and is encrypted separately.

TRAWL_PROXY_KEY = "locg_trawl_proxy_secret"
_PROXY_SCHEMES = ("http", "https")


def read_trawl(row: SystemConfig | None) -> TrawlRoute | None:
    if row is None:
        return TrawlRoute()
    try:
        return TrawlRoute.model_validate_json(row.value)
    except ValueError:
        logger.warning("locg_trawl_settings_unreadable")
        return None


def read_trawl_proxy(row: SystemConfig | None) -> ProxySettings | None:
    if row is None:
        return ProxySettings()
    if is_encrypted(row.value):
        try:
            return ProxySettings.model_validate_json(decrypt_secret(row.value))
        except ValueError:
            pass
    logger.warning("locg_trawl_proxy_unreadable")
    return None


async def load_trawl(session: AsyncSession) -> None:
    metadata_proxy.activate_trawl(read_trawl(await session.get(SystemConfig, TRAWL_KEY)))
    metadata_proxy.activate_trawl_proxy(
        read_trawl_proxy(await session.get(SystemConfig, TRAWL_PROXY_KEY))
    )


def _ca_readable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _metadata_proxy_ready(shared: object) -> bool:
    return bool(
        isinstance(shared, ProxySettings)
        and shared.enabled
        and shared.host
        and shared.scheme in _PROXY_SCHEMES
    )


_ACTIVE = object()


def public_trawl(
    route: TrawlRoute | None,
    dedicated: ProxySettings | None = None,
    shared: ProxySettings | object | None = _ACTIVE,
) -> dict[str, Any]:
    """``shared`` defaults to the active Metadata proxy, which is what LOCG would use."""
    if shared is _ACTIVE:
        shared = metadata_proxy._active
    current = route or TrawlRoute()
    upstream = dedicated or ProxySettings()
    warnings = []
    if route is None:
        warnings.append("The saved TRAWL route cannot be read. LOCG lookups are paused.")
    if dedicated is None:
        warnings.append("The saved LOCG proxy cannot be read. Re-enter it before using it.")
    return {
        **current.model_dump(),
        "ca_readable": _ca_readable(current.ca_file),
        "metadata_proxy_ready": _metadata_proxy_ready(shared),
        "proxy": {
            "scheme": upstream.scheme,
            "host": upstream.host,
            "port": upstream.port,
            "credentials_saved": bool(upstream.username),
        },
        "unreadable": route is None or dedicated is None,
        "warning": " ".join(warnings),
    }


def resolve_trawl(
    raw: bytes, saved_proxy: ProxySettings | None
) -> tuple[TrawlRoute, ProxySettings | None]:
    """Return the route and, when the request includes one, the LOCG-only proxy draft."""
    message = "Check the TRAWL host, ports, CA certificate path and LOCG proxy."
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        proxy = data.pop("proxy", None)
        route = TrawlRoute.model_validate(data)
        if proxy is None:
            return route, None
        if not isinstance(proxy, dict):
            raise ValueError
        clear = proxy.pop("clear_credentials", False)
        if not isinstance(clear, bool):
            raise ValueError
        draft = ProxySettings.model_validate(
            {**proxy, "enabled": bool(proxy.get("host")), "locg": bool(proxy.get("host"))}
        )
    except (ValueError, RecursionError):
        raise ValueError(message) from None
    if draft.enabled and draft.scheme not in _PROXY_SCHEMES:
        raise ValueError("LOCG through TRAWL needs an HTTP or HTTPS proxy, not SOCKS5.")
    if clear and draft.username:
        raise ValueError("Clear saved credentials or enter a new pair, not both.")
    if saved_proxy and saved_proxy.username and not draft.username and not clear:
        if saved_proxy.endpoint != draft.endpoint:
            raise ValueError("Re-enter or remove the saved credentials for a different proxy.")
        draft = draft.model_copy(
            update={"username": saved_proxy.username, "password": saved_proxy.password}
        )
    return route, draft


def check_upstream(route: TrawlRoute, dedicated: ProxySettings | None) -> ProxySettings | None:
    """The upstream a proxy-mode route would use. Raises ValueError with a safe message."""
    if not route.proxied:
        return None
    if route.proxy_source == "metadata":
        shared = metadata_proxy._active
        if not _metadata_proxy_ready(shared):
            raise ValueError(
                "Enable an HTTP or HTTPS Metadata proxy first, or use a separate LOCG proxy."
            )
        return shared
    if not (dedicated and dedicated.enabled and dedicated.host):
        raise ValueError("Enter the LOCG proxy host to route TRAWL through a proxy.")
    return dedicated


async def save_trawl(
    session: AsyncSession,
    row: SystemConfig | None,
    draft: TrawlRoute,
    proxy_row: SystemConfig | None = None,
    proxy: ProxySettings | None = None,
) -> None:
    # Resolver precedence is applied at lookup time, not by rewriting the shared proxy.
    access = _preserve_locg_access(session)
    if row is None:
        row = SystemConfig(key=TRAWL_KEY, value_type="json")
        session.add(row)
    row.value = draft.model_dump_json()
    if proxy is not None:
        if proxy_row is None:
            proxy_row = SystemConfig(key=TRAWL_PROXY_KEY, value_type="secret")
            session.add(proxy_row)
        payload = proxy.model_dump()
        payload["username"], payload["password"] = proxy.auth
        proxy_row.value = encrypt_secret(json.dumps(payload))
    await session.commit()
    if access is not None:
        metadata_proxy.activate_locg(access)
    if proxy is not None:
        metadata_proxy.activate_trawl_proxy(proxy)
    metadata_proxy.activate_trawl(draft)
    logger.info("locg_trawl_route_saved", enabled=draft.enabled, mode=draft.mode)


async def test_locg_connection() -> str | None:
    """Check only the saved route. Never probe LOCG or clear a provider pause."""
    route = metadata_proxy.locg_route()
    if isinstance(route, TrawlRoute):
        return await test_trawl_connection(route, metadata_proxy.trawl_upstream(route))
    if isinstance(route, ProxySettings):
        return await test_proxy_connection(route)
    if not isinstance(route, DirectLocg):
        raise ValueError("Enable LOCG and check its saved network settings first.")
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                trust_env=False, timeout=httpx.Timeout(8, connect=4), follow_redirects=False
            ) as client,
        ):
            response = await client.head("https://pullbox.app/")
            if 200 <= response.status_code < 400:
                return None
    except (TimeoutError, httpx.HTTPError, OSError):
        pass
    return "Pullbox could not connect directly to pullbox.app. Check your network settings."


def trawl_ssl_context(route: TrawlRoute) -> ssl.SSLContext:
    """Trust only TRAWL's CA. Raises ValueError with a safe message."""
    if not _ca_readable(route.ca_file):
        raise ValueError(
            f"Pullbox can't read TRAWL's CA certificate at {route.ca_file}. "
            "Mount TRAWL's proxy-ca folder into the Pullbox container."
        )
    try:
        return ssl.create_default_context(cafile=route.ca_file)
    except (OSError, ssl.SSLError):
        raise ValueError(f"The file at {route.ca_file} is not a readable CA certificate.") from None


async def _test_trawl_api(route: TrawlRoute) -> str | None:
    url = httpx.URL(scheme="http", host=route.host, port=route.api_port, path="/health")
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(8, connect=4)) as client,
        ):
            response = await client.get(url)
    except (TimeoutError, httpx.HTTPError, OSError):
        return "Could not reach TRAWL's API. Check the host and API port."
    if response.status_code != 200:
        return "TRAWL's API answered, but its health check failed."
    return None


async def test_trawl_connection(
    draft: TrawlRoute, upstream: ProxySettings | None = None
) -> str | None:
    """Check TRAWL (and the upstream proxy in proxy mode). Never spends an LOCG request."""
    if draft.proxied:
        if problem := await _test_trawl_api(draft):
            return problem
        if upstream is None:
            return "Choose the proxy TRAWL should leave through."
        if problem := await test_proxy_connection(upstream):
            return f"TRAWL answered, but the LOCG proxy failed: {problem}"
        return None
    try:
        context = trawl_ssl_context(draft)
    except ValueError as exc:
        return str(exc)
    try:
        async with (
            asyncio.timeout(20),
            httpx.AsyncClient(
                proxy=draft.proxy(),
                verify=context,
                trust_env=False,
                timeout=httpx.Timeout(18, connect=4),
                follow_redirects=False,
            ) as client,
        ):
            response = await client.head("https://pullbox.app/")
            if 200 <= response.status_code < 400:
                return None
            return "TRAWL connected, but pullbox.app did not accept the test request."
    except (TimeoutError, httpx.TimeoutException):
        return "TRAWL timed out. Check the host and port, and that its forward proxy is enabled."
    except httpx.ProxyError:
        return "TRAWL refused the connection. Check that MITM_ENABLED is on and the port is right."
    except httpx.ConnectError as exc:
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return (
                "TRAWL answered, but its certificate didn't match the CA file. "
                "Use the CA from this TRAWL instance."
            )
        return "Could not connect to TRAWL. Check the host and port."
    except (httpx.HTTPError, OSError):
        return "Could not connect to TRAWL. Check the host and port."
