"""Opt-in, proxy-only LOCG discovery and exact issue details. Never follow arbitrary URLs."""

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from importlib import import_module
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from pullbox.core.metadata_proxy import ProxySettings, require_shared_proxy
from pullbox.core.provider_cooldown import retry_after_seconds
from pullbox.providers.metadata.locg import (
    CATALOG_ROW_LIMIT,
    SEARCH_ROW_LIMIT,
    CatalogPage,
    CatalogPreviewError,
    IssueDetails,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)
from pullbox.providers.metadata.search_thumbnail import ThumbnailCache, read_thumbnail

_ORIGIN = "https://leagueofcomicgeeks.com"
_BYTE_LIMIT = 2 * 1024 * 1024
_HOURLY_LIMIT = 60
_MIN_INTERVAL = 7.5
_THROTTLE_SECONDS = 15 * 60
_OUTAGE_SECONDS = 5 * 60
_COVER_ROOT = "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-"


def build_preview(*, browser_profile: bool) -> LocgDiscovery:
    """Check optional packages once before advertising the source. No network I/O."""
    import_module("selectolax.parser")
    import_module("curl_cffi.requests")
    return LocgDiscovery(LocgPreviewReader(browser_profile=browser_profile))


def _title(node: Any, path: str) -> tuple[str, int, str, str | None]:
    anchor = node.css_first(".title a[href]")
    if anchor is None:
        raise ValueError
    url = urlsplit(anchor.attributes["href"])
    if url.scheme not in ("", "https") or url.netloc not in (
        "",
        "leagueofcomicgeeks.com",
        "www.leagueofcomicgeeks.com",
    ):
        raise ValueError
    match = re.fullmatch(rf"/{path}/([1-9][0-9]*)(?:/[^/]*)?/?", url.path)
    if not match:
        raise ValueError
    slug = url.path.removeprefix(f"/{path}/{match[1]}/").rstrip("/")
    safe_slug = slug if re.fullmatch(r"[A-Za-z0-9_-]{1,200}", slug) else None
    return " ".join(anchor.text().split()), int(match[1]), url.query, safe_slug


def _cover_id(node: Any) -> int | None:
    image = node.css_first("img[data-src]") or node.css_first("img[src]")
    if image is None:
        return None
    url = image.attributes.get("data-src") or image.attributes.get("src") or ""
    match = re.fullmatch(re.escape(_COVER_ROOT) + r"([1-9][0-9]{0,17})\.jpg(?:\?[0-9]{1,16})?", url)
    return int(match[1]) if match else None


def _series(node: Any, *, standard: bool = False) -> SeriesHit:
    title, key, _, _ = _title(node, "comics/series")
    meta = [span.text().strip() for span in node.css(".copy-really-small span")]
    year = re.search(r"\b[0-9]{4}\b", " ".join(meta[1:]))
    counts = node.css(".count-issues") if standard else []
    count = counts[0].text().strip() if len(counts) == 1 else ""
    return SeriesHit(
        id=key,
        title=title,
        publisher=(meta[0] or None) if meta else None,
        year=int(year[0]) if year else None,
        cover_id=_cover_id(node),
        issue_count=int(count) if re.fullmatch(r"(?:[1-9][0-9]{0,3}|10000)", count) else None,
    )


def _publication(node: Any) -> Publication:
    title, base, query, slug = _title(node, "comic")
    variants = parse_qs(query, keep_blank_values=True, max_num_fields=8).get("variant")
    parent = node.attributes.get("data-parent")
    key = node.attributes["data-comic"]
    if not re.fullmatch(r"[1-9][0-9]*", key):
        raise ValueError
    is_variant = str(base) != key
    if variants is not None and variants != [key]:
        raise ValueError
    if parent not in (None, "", "0") and (parent != str(base) or not is_variant):
        raise ValueError
    if is_variant and parent != str(base) and variants != [key]:
        raise ValueError
    year = None
    if stamp := node.css_first(".date[data-date]"):
        epoch = int(stamp.attributes["data-date"])
        if epoch > 0:
            year = datetime.fromtimestamp(epoch, tz=UTC).year
    elif stamp := node.css_first("time[datetime]"):
        year = date.fromisoformat(stamp.attributes["datetime"][:10]).year
    cover = _cover_id(node)
    return Publication(
        id=int(key),
        title=title,
        variant_of=base if is_variant else None,
        slug=slug if not is_variant and not variants else None,
        year=year,
        cover_id=cover if not is_variant and cover == base else None,
    )


def _count(value: object) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", str(value)):
        raise ValueError
    return int(str(value))


def _catalog_total(data: dict[str, Any], count: int, *, lazy: bool) -> int | None:
    cfg = data["configurator"]
    total = _count(data["result_count"]) if data.get("result_count") is not None else None
    # Lazy series responses repeat this page's raw row count in the configurator,
    # including variants. Only a separate envelope total spans those pages.
    if lazy:
        if (
            "list_mode_offset" not in cfg
            or cfg.get("result_count") is None
            or _count(cfg["result_count"]) != count
        ):
            raise CatalogPreviewError("LOCG did not confirm the page offset and row count.")
        return total
    if cfg.get("result_count") is None:
        return total
    reported = _count(cfg["result_count"])
    if total is not None and reported != total:
        raise CatalogPreviewError("LOCG supplied conflicting catalog totals.")
    return reported


def _parse(
    raw: bytearray, series_id: int | None, offset: int | None = None, *, standard: bool = False
) -> SeriesPage | PublicationPage | CatalogPage:
    data = json.loads(raw)
    cfg = data["configurator"]
    grouped = series_id is None
    if str(cfg.get("series_id") or 0) != str(series_id or 0):
        raise CatalogPreviewError("LOCG did not confirm the selected series ID.")
    if (
        cfg["list"] != ("search" if offset is None else "series")
        or (offset is None and cfg["list_option"] != ("series" if grouped else ""))
        or str(cfg["extendable"]) not in ("0", "1")
        or not isinstance(data["list"], str)
    ):
        raise ValueError
    count = _count(data["count"])
    limit = SEARCH_ROW_LIMIT if offset is None else CATALOG_ROW_LIMIT
    if count > limit:
        raise CatalogPreviewError(
            f"LOCG returned more than the {limit}-row limit for one response."
        )
    more = str(cfg["extendable"]) == "1"
    lazy = offset is not None and str(cfg.get("lazy")) == "1"
    # LOCG resets the echoed cursor to zero on the last lazy page. Keep the
    # requested offset: the catalog still verifies continuity and ID disjointness.
    terminal_reset = (
        lazy
        and offset is not None
        and offset > 0
        and not more
        and count > 0
        and str(cfg.get("list_mode_offset")) == "0"
    )
    if not terminal_reset and str(cfg.get("list_mode_offset", 0)) != str(offset or 0):
        raise CatalogPreviewError(
            "LOCG returned a different page offset. The list was not extended."
        )
    tree = import_module("selectolax.parser").HTMLParser(data["list"])
    nodes = tree.css("#comic-list-titles > li" if grouped else "#comic-list-issues > li")
    if len(nodes) != count:
        raise CatalogPreviewError("The publication rows did not match LOCG's page count.")
    if offset is not None:
        if series_id is None:
            raise CatalogPreviewError("LOCG did not confirm the selected series ID.")
        total = _catalog_total(data, count, lazy=lazy)
        try:
            items = tuple(map(_publication, nodes))
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            raise CatalogPreviewError(
                "A publication's identity, title or date could not be verified."
            ) from None
        return CatalogPage(
            series_id=series_id,
            offset=offset,
            items=items,
            more=more,
            lazy=lazy,
            total=total,
        )
    total = _count(cfg["result_count"])
    if series_id is None:
        if _count(data.get("series_count", total)) != total:
            raise ValueError
        verified_filter = standard and cfg.get("format") == ["1"]
        return SeriesPage(
            items=tuple(_series(node, standard=verified_filter) for node in nodes),
            total=total,
            more=more,
        )
    return PublicationPage(
        series_id=series_id, items=tuple(map(_publication, nodes)), total=total, more=more
    )


def _detail_date(value: str) -> str | None:
    value = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", value, flags=re.I)
    for pattern in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _parse_detail(raw: bytes | bytearray, parent_id: int, row: Publication) -> IssueDetails | None:
    tree = import_module("selectolax.parser").HTMLParser(bytes(raw))
    headings = tree.css("h1")
    if (
        len(headings) != 1
        or " ".join(headings[0].text().split()).casefold() != row.title.casefold()
    ):
        return None
    # Check the selected publication and its series, not links to related comics.
    for link in tree.css('link[rel="canonical"], meta[property="og:url"]'):
        url = link.attributes.get("href") or link.attributes.get("content") or ""
        if not re.fullmatch(
            rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/comic/{row.id}(?:/[\w-]+)?/?", url
        ):
            return None
    parents = tree.css(
        '.series-meta a[href*="/comics/series/"], .header-intro a[href*="/comics/series/"]'
    )
    if not parents or any(
        not re.fullmatch(
            rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/comics/series/{parent_id}(?:/[\w-]+)?/?",
            link.attributes["href"],
        )
        for link in parents
    ):
        return None

    pages = None
    price = None
    line = tree.css_first(".font-italic")
    if line:
        for part in line.text().split("\N{MIDDLE DOT}"):
            part = part.strip()
            if count := re.fullmatch(r"([1-9][0-9]{0,4})\s+pages?", part, flags=re.I):
                pages = int(count[1])
            elif re.fullmatch(r"\$[0-9]{1,5}(?:\.[0-9]{2})?", part):
                price = part
    stamp = tree.css_first(".release-date")
    released = _detail_date(" ".join(stamp.text().split())) if stamp else None
    return IssueDetails(page_count=pages, release_date=released, price=price)


async def _fetch(
    query: str,
    series_id: int | None,
    proxy: ProxySettings,
    browser_profile: bool,
    offset: int | None = None,
    *,
    standard: bool = False,
) -> bytearray:
    formats = (1,) if standard else range(1, 7) if series_id is None else (3, 4, 6)
    params = (
        [
            ("addons", "1"),
            ("list", "series"),
            ("list_mode_offset", str(offset)),
            ("series_id", str(series_id)),
            ("user_id", "0"),
            ("order", "date-desc"),
        ]
        if offset is not None
        else [
            ("addons", "1"),
            ("list", "search"),
            ("list_mode_offset", "0"),
            ("list_option", "series" if series_id is None else ""),
            ("user_id", "0"),
            ("view", "thumbs"),
            ("order", "date-desc"),
            # Publication titles often omit the parent series title. Scope those
            # searches by parent ID and edition formats, not by keyword.
            ("title", query if series_id is None else ""),
            ("series_id", str(series_id or 0)),
            ("view_series", "thumbs"),
            *(("format[]", str(i)) for i in formats),
        ]
    )
    return await _download(proxy, browser_profile, params=params)


async def _download(
    proxy: ProxySettings,
    browser_profile: bool,
    *,
    params: list[tuple[str, str]] | None = None,
    publication: Publication | None = None,
) -> bytearray:
    curl = import_module("curl_cffi")
    requests = import_module("curl_cffi.requests")
    scheme, host, port = proxy.endpoint
    route = httpx.URL(scheme="socks5h" if scheme == "socks5" else scheme, host=host, port=port)
    buf = bytearray()

    def receive(chunk: bytes) -> int:
        if len(buf) + len(chunk) > _BYTE_LIMIT:
            raise ValueError("LOCG response exceeded preview limit")
        buf.extend(chunk)
        return len(chunk)

    # Explicit NOPROXY prevents host environment exclusions from enabling direct traffic.
    async with requests.AsyncSession(
        proxy=str(route),
        proxy_auth=proxy.auth if proxy.username else None,
        trust_env=False,
        curl_options={curl.CurlOpt.NOPROXY: b""},
        retry=0,
        allow_redirects=False,
        timeout=20,
        impersonate="chrome" if browser_profile else None,
    ) as client:
        if publication is not None:
            response = await client.get(
                f"{_ORIGIN}/comic/{publication.id}/{publication.slug}",
                content_callback=receive,
                headers={"Accept": "text/html"},
            )
            if response.status_code in (404, 410):
                return bytearray()
        else:
            response = await client.get(
                _ORIGIN + "/comic/get_comics",
                params=params,
                content_callback=receive,
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": _ORIGIN + "/",
                },
            )
        if response.status_code == 429 or 500 <= response.status_code < 600:
            minimum = _THROTTLE_SECONDS if response.status_code == 429 else _OUTAGE_SECONDS
            requested = retry_after_seconds(response.headers.get("Retry-After"), default=minimum)
            raise LocgPausedError(max(requested, minimum))
        if response.status_code != 200:
            raise CatalogPreviewError(
                f"LOCG returned HTTP {response.status_code}. Live lookups stopped."
            )
    return buf


class LocgPreviewReader:
    """One paced reader per app, shared by all queries, users and edition lookups."""

    def __init__(
        self, *, browser_profile: bool = False, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._browser_profile = browser_profile
        self._clock = clock
        self._attempts: deque[float] = deque()
        self._paused_until = 0.0
        self._stopped = False
        self._next = 0.0
        self._lock = asyncio.Lock()
        self._covers = ThumbnailCache()
        self._covers_paused_until = 0.0

    def cached_thumbnail(self, cover_id: int) -> bytes | None:
        return self._covers.peek(("locg", cover_id, "medium"))

    async def thumbnail(self, cover_id: int) -> bytes | None:
        """Read only static cover assets, never an issue detail page or a supplied URL."""

        async def load() -> bytes | None:
            if self._stopped or self._clock() < max(self._paused_until, self._covers_paused_until):
                return None
            try:
                transport = httpx.AsyncHTTPTransport(
                    proxy=require_shared_proxy().proxy(), trust_env=False
                )
                async with (
                    asyncio.timeout(10),
                    httpx.AsyncClient(
                        transport=transport, trust_env=False, follow_redirects=False, timeout=8
                    ) as client,
                    client.stream(
                        "GET",
                        f"{_COVER_ROOT}{cover_id}.jpg",
                        headers={"Accept": "image/jpeg", "Accept-Encoding": "identity"},
                    ) as response,
                ):
                    if response.status_code in (401, 403, 429) or response.status_code >= 500:
                        pause = retry_after_seconds(
                            response.headers.get("Retry-After"), default=_THROTTLE_SECONDS
                        )
                        self._covers_paused_until = self._clock() + max(_THROTTLE_SECONDS, pause)
                    return await read_thumbnail(response, allow_jpg=True)
            except (httpx.HTTPError, OSError, RuntimeError, ImportError, ValueError):
                return None

        return await self._covers.get(("locg", cover_id, "medium"), load)

    async def series(self, query: str) -> SeriesPage:
        page = await self._read(query, None)
        assert isinstance(page, SeriesPage)
        return page

    async def standard_series(self, query: str) -> SeriesPage:
        page = await self._read(query, None, standard=True)
        assert isinstance(page, SeriesPage)
        return page

    async def publications(self, query: str, series_id: int) -> PublicationPage:
        page = await self._read(query, series_id)
        assert isinstance(page, PublicationPage)
        return page

    async def catalog(self, series_id: int, offset: int) -> CatalogPage:
        page = await self._read("", series_id, offset)
        assert isinstance(page, CatalogPage)
        return page

    async def issue_details(self, series_id: int, row: Publication) -> IssueDetails | None:
        if not row.slug or row.variant_of or row.format_label:
            return None
        async with self._paced() as proxy:
            raw = await _download(proxy, self._browser_profile, publication=row)
            if not raw:
                return None
            return _parse_detail(raw, series_id, row)

    async def _read(
        self,
        query: str,
        series_id: int | None,
        offset: int | None = None,
        *,
        standard: bool = False,
    ) -> SeriesPage | PublicationPage | CatalogPage:
        async with self._paced() as proxy:
            raw = await _fetch(
                query, series_id, proxy, self._browser_profile, offset, standard=standard
            )
            return _parse(raw, series_id, offset, standard=standard)

    @asynccontextmanager
    async def _paced(self) -> AsyncIterator[ProxySettings]:
        async with self._lock:
            if self._stopped:
                raise CatalogPreviewError("Live LOCG lookups stopped after an unverified response.")
            now = self._clock()
            while self._attempts and self._attempts[0] <= now - 3600:
                self._attempts.popleft()
            if now < self._paused_until:
                raise LocgPausedError(self._paused_until - now)
            if len(self._attempts) >= _HOURLY_LIMIT:
                raise LocgPausedError(self._attempts[0] + 3600 - now, hourly=True)
            if (delay := self._next - now) > 0:
                await asyncio.sleep(delay)
            proxy = require_shared_proxy()
            # Charge every attempt, including failed and cancelled network requests.
            self._attempts.append(self._clock())
            try:
                yield proxy
            except LocgPausedError as exc:
                self._paused_until = self._clock() + exc.seconds
                raise
            except CatalogPreviewError:
                self._stopped = True
                raise
            except OSError:
                self._paused_until = self._clock() + _OUTAGE_SECONDS
                raise LocgPausedError(_OUTAGE_SECONDS) from None
            except Exception:
                # The client may include proxy details in errors. Never log or forward them.
                self._stopped = True
                raise CatalogPreviewError(
                    "LOCG did not return the expected response. Live lookups stopped."
                ) from None
            finally:
                self._next = self._clock() + _MIN_INTERVAL
