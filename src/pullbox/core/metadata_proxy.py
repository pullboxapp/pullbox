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


def _normalize_host(value: str) -> str:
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
    locg: bool = False

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return _normalize_host(value)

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
        if self.enabled and not (self.comicvine or self.metron or self.gcd or self.locg):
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

    @property
    def ca_file(self) -> str | None:
        """The shared proxy relays TLS end to end, so the system trust store applies."""
        return None


TRAWL_CA_FILE = "/config/trawl-ca/ca.crt"


class TrawlRoute(BaseModel):
    """LOCG through an operator-run TRAWL instance, separate from the shared proxy.

    ``direct``: Pullbox uses TRAWL's forward proxy (``port``). TRAWL terminates TLS and
    re-signs responses, so Pullbox must trust its CA (``ca_file``). TRAWL reaches LOCG
    from its own network.

    ``proxy``: Pullbox calls TRAWL's API (``api_port``) in one named session. TRAWL leaves
    through Pullbox's forwarder (``forwarder_port``), which adds the upstream proxy's
    credentials, because TRAWL's browser cannot authenticate to a proxy itself.
    The forward proxy and API have no credentials. Keep TRAWL on a private network.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    enabled: bool = False
    host: str = "trawl"
    port: int = 8192
    ca_file: str = TRAWL_CA_FILE
    mode: Literal["direct", "proxy"] = "direct"
    proxy_source: Literal["metadata", "dedicated"] = "dedicated"
    api_port: int = 8191
    forwarder_port: int = 8193

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return _normalize_host(value)

    @field_validator("ca_file")
    @classmethod
    def validate_ca_file(cls, value: str) -> str:
        path = value.strip()
        if (
            not path.startswith("/")
            or len(path) > 1024
            or not path.isprintable()
            or "/../" in f"{path}/"
        ):
            raise ValueError("Enter the absolute path of TRAWL's CA certificate")
        return path

    @model_validator(mode="after")
    def validate_route(self) -> "TrawlRoute":
        if not all(1 <= port <= 65535 for port in (self.port, self.api_port, self.forwarder_port)):
            raise ValueError("Invalid port")
        if self.enabled and not self.host:
            raise ValueError("Enter the TRAWL host")
        return self

    @property
    def proxied(self) -> bool:
        return self.mode == "proxy"

    @property
    def auth(self) -> tuple[str, str]:
        return "", ""

    @property
    def endpoint(self) -> tuple[str, str, int]:
        return "http", self.host, self.port

    def proxy(self) -> httpx.Proxy:
        return httpx.Proxy(httpx.URL(scheme="http", host=self.host, port=self.port))


class DirectLocg:
    """An explicitly selected connection from Pullbox, not TRAWL's direct mode."""

    __slots__ = ()


_DIRECT_LOCG = DirectLocg()
LocgRoute = ProxySettings | TrawlRoute | DirectLocg


# Like the display settings, load once before workers start and swap only after commit.
# None means a saved route was unreadable, NOT permission to connect directly.
_active: ProxySettings | None = ProxySettings()
_failures: dict[str, str] = {}
# None means a saved TRAWL route was unreadable. LOCG then stops rather than falling back.
_trawl: TrawlRoute | None = TrawlRoute()
# LOCG's own upstream for TRAWL proxy mode. None means the saved secret was unreadable.
_trawl_proxy: ProxySettings | None = ProxySettings()
# Only installations predating the access switch inherit an existing routed opt-in.
_locg_enabled: bool | None = None


def activate_locg(enabled: bool | None) -> None:
    global _locg_enabled
    _locg_enabled = enabled


def activate(settings: ProxySettings | None) -> None:
    global _active
    _active = settings
    _failures.clear()


def activate_trawl(route: TrawlRoute | None) -> None:
    global _trawl
    _trawl = route


def activate_trawl_proxy(settings: ProxySettings | None) -> None:
    global _trawl_proxy
    _trawl_proxy = settings


def trawl_upstream(route: TrawlRoute) -> ProxySettings | None:
    """The proxy TRAWL leaves through in proxy mode, or None when it is not usable."""
    if not route.proxied:
        return None
    upstream = _active if route.proxy_source == "metadata" else _trawl_proxy
    return upstream if upstream and upstream.enabled and upstream.host else None


def warning() -> str:
    return " ".join(_failures.values())


def locg_proxy() -> ProxySettings | TrawlRoute | None:
    """Configured proxy, independent of whether the provider is enabled.

    An enabled TRAWL route takes precedence over the shared proxy's LOCG switch.
    An unreadable TRAWL route stops LOCG instead of silently changing its route.
    """
    trawl = _trawl
    if trawl is None:
        return None
    if trawl.enabled:
        return trawl
    route = _active
    return route if route and route.enabled and route.locg else None


def locg_enabled() -> bool:
    return locg_proxy() is not None if _locg_enabled is None else _locg_enabled


def configured_locg_route() -> LocgRoute | None:
    if proxy := locg_proxy():
        return proxy
    # A corrupt configuration must never expose a previously proxied connection.
    if _trawl is None or _active is None:
        return None
    return _DIRECT_LOCG


def locg_route() -> LocgRoute | None:
    return configured_locg_route() if locg_enabled() else None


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
