"""Explicit outbound routing, limited to metadata APIs and their artwork hosts."""

import ipaddress
import re
from typing import Literal
from urllib.request import getproxies, proxy_bypass

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator, model_validator

logger = structlog.get_logger(__name__)
LABELS = {"comicvine": "Comic Vine", "metron": "Metron", "gcd": "GCD API"}


class ProxySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    enabled: bool = False
    scheme: Literal["http", "https", "socks5"] = "http"
    host: str = ""
    port: int = 8080
    username: SecretStr = SecretStr("")
    password: SecretStr = SecretStr("")
    comicvine: bool = False
    metron: bool = False
    gcd: bool = False

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        host = value.strip().lower()
        if not host:
            return ""
        if "%" in host or len(host) > 253:
            raise ValueError("Invalid proxy host")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            labels = host.split(".")
            if all(re.fullmatch(r"(?:0x[\da-f]+|\d+)", label) for label in labels) or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
            ):
                raise ValueError("Use a hostname without a scheme, port or path") from None
            return host
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise ValueError("Invalid proxy address")
        return str(address)

    @model_validator(mode="after")
    def validate_route(self) -> "ProxySettings":
        if not 1 <= self.port <= 65535:
            raise ValueError("Invalid port")
        user, password = self.auth
        if bool(user) != bool(password) or ":" in user:
            raise ValueError("Enter both username and password or neither")
        if any(len(s.encode()) > 255 or not s.isprintable() for s in (user, password) if s):
            raise ValueError("Invalid proxy credentials")
        if not self.host and (self.enabled or user):
            raise ValueError("Enter a proxy host")
        if self.enabled and not (self.comicvine or self.metron or self.gcd):
            raise ValueError("Choose at least one provider")
        return self

    @property
    def auth(self) -> tuple[str, str]:
        return self.username.get_secret_value(), self.password.get_secret_value()

    @property
    def endpoint(self) -> tuple[str, str, int]:
        return self.scheme, self.host, self.port

    def proxy(self) -> httpx.Proxy:
        url = httpx.URL(scheme=self.scheme, host=self.host, port=self.port)
        return httpx.Proxy(url, auth=self.auth if self.username else None)


# Like the display settings, load once before workers start and swap only after commit.
# None means a saved route was unreadable, NOT permission to connect directly.
_active: ProxySettings | None = ProxySettings()
_failures: dict[str, str] = {}


def activate(settings: ProxySettings | None) -> None:
    global _active
    _active = settings
    _failures.clear()


def warning() -> str:
    return " ".join(_failures.values())


def require_shared_proxy() -> ProxySettings:
    """For opt-in readers that must never fall back to a direct connection."""
    if _active is None or not _active.enabled:
        raise RuntimeError("An enabled metadata proxy is required.")
    return _active


def provider_for(host: str) -> str | None:
    host = host.lower().rstrip(".")
    if host in {"metron.cloud", "static.metron.cloud"}:
        return "metron"
    if host in {"comicvine.gamespot.com", "comicvine.com"} or host.endswith(".cbsistatic.com"):
        return "comicvine"
    if host in {"www.comics.org", "files1.comics.org"}:
        return "gcd"
    return None


def requires_proxy(host: str) -> bool:
    provider = provider_for(host)
    return bool(provider and (_active is None or (_active.enabled and getattr(_active, provider))))


class MetadataTransport(httpx.AsyncBaseTransport):
    """Choose the route at send time, including for queued or long-lived clients."""

    def __init__(self, *, limits: httpx.Limits | None = None, trust_env: bool = True) -> None:
        self.limits = limits or httpx.Limits()
        self._trust_env = trust_env
        self._environment = getproxies() if trust_env else {}
        self._defaults: dict[str, httpx.AsyncHTTPTransport] = {}
        self.proxied: httpx.AsyncHTTPTransport | None = None
        self.route: ProxySettings | None = None

    def _default_transport(self, url: httpx.URL) -> httpx.AsyncHTTPTransport:
        # Passing a custom transport disables HTTPX's normal environment proxy mounts.
        # Preserve existing Docker proxy routes for providers without an explicit override.
        address = self._environment.get(url.scheme) or self._environment.get("all")
        host = url.netloc.decode("ascii")
        if address and proxy_bypass(host):
            address = None
        key = url.scheme if address else "direct"
        if key not in self._defaults:
            proxy = None
            if address:
                proxy = httpx.Proxy(address if "://" in address else f"http://{address}")
            self._defaults[key] = httpx.AsyncHTTPTransport(
                proxy=proxy, limits=self.limits, trust_env=self._trust_env
            )
        return self._defaults[key]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        provider = provider_for(host)
        if not provider or not requires_proxy(host):
            if request.extensions.get("require_metadata_proxy"):
                raise httpx.ProxyError("Proxy route changed")
            return await self._default_transport(request.url).handle_async_request(request)

        current = _active
        if current is None or request.url.scheme != "https" or request.url.port not in (None, 443):
            raise httpx.ProxyError("Metadata proxy route unavailable")
        try:
            if self.proxied is None or self.route is not current:
                previous = self.proxied
                self.proxied = httpx.AsyncHTTPTransport(
                    proxy=current.proxy(), trust_env=False, limits=self.limits
                )
                self.route = current
                if previous is not None:
                    await previous.aclose()
            response = await self.proxied.handle_async_request(request)
        except (httpx.HTTPError, ImportError, OSError) as exc:
            if _active is current:
                _failures[provider] = (
                    f"{LABELS[provider]} could not connect through the proxy. "
                    "Test the proxy and check the provider's availability."
                )
            logger.warning(
                "metadata_proxy_request_failed", provider=provider, kind=type(exc).__name__
            )
            if isinstance(exc, httpx.TimeoutException):
                raise httpx.TimeoutException("Metadata proxy request timed out") from None
            raise httpx.ProxyError("Metadata proxy connection failed") from None
        if _active is current:
            _failures.pop(provider, None)
        return response

    async def aclose(self) -> None:
        for transport in (*self._defaults.values(), self.proxied):
            if transport is not None:
                await transport.aclose()
