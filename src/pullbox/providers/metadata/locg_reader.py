"""Opt-in LOCG discovery and exact issue details. Never follow arbitrary URLs."""

import asyncio
import json
import math
import os
import re
import ssl
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import structlog
from pydantic import ValidationError

from pullbox.config import get_settings
from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core.featured_names import MAX_NAMES, list_choices
from pullbox.core.metadata_proxy import (
    DirectLocg,
    LocgRoute,
    ProxySettings,
    TrawlRoute,
    locg_route,
    trawl_upstream,
)
from pullbox.core.provider_cooldown import retry_after_seconds
from pullbox.providers.metadata import locg_artwork, locg_contents
from pullbox.providers.metadata.locg import (
    CATALOG_ROW_LIMIT,
    DETAIL_BYTE_LIMIT,
    SEARCH_ROW_LIMIT,
    CatalogPage,
    CatalogPreviewError,
    IssueDetails,
    LinkedPublication,
    LocgDeniedError,
    LocgDetailTooLargeError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
    LocgResponseLimitError,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
    denial_message,
)
from pullbox.providers.metadata.search_thumbnail import ThumbnailCache, read_thumbnail
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredits, parse_credits
from pullbox.schemas.metadata_issue_universes import IssueUniverseList, universe_choices
from pullbox.services.locg_budget import (
    ARTWORK_INTERVAL,
    ArtworkDeferredError,
    ArtworkUsage,
    Operation,
    check_priority,
    hourly_limit,
    interactive_search,
    metadata_interval,
    search_interval,
    wait_for_spacing,
)
from pullbox.services.locg_cache import LocgStore

if TYPE_CHECKING:
    from pullbox.schemas.creator import CreatorEvidence

logger = structlog.get_logger(__name__)

_ORIGIN = "https://leagueofcomicgeeks.com"
_BYTE_LIMIT = 2 * 1024 * 1024
_THROTTLE_SECONDS = 15 * 60
_ARTWORK_COOLDOWN_SECONDS = 5 * 60
_OUTAGE_SECONDS = 5 * 60
_COVER_ROOT = "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-"


def build_preview(*, browser_profile: bool, store: LocgStore) -> LocgDiscovery:
    """Check optional packages once before advertising the source. No network I/O."""
    import_module("selectolax.parser")
    import_module("curl_cffi.requests")
    return LocgDiscovery(
        LocgPreviewReader(browser_profile=browser_profile, store=store), store=store
    )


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
    title, key, query, slug = _title(node, "comics/series")
    meta = [span.text().strip() for span in node.css(".copy-really-small span")]
    year = re.search(r"\b[0-9]{4}\b", " ".join(meta[1:]))
    counts = node.css(".count-issues") if standard else []
    count = counts[0].text().strip() if len(counts) == 1 else ""
    return SeriesHit(
        id=key,
        title=title,
        slug=slug if not query and slug and slug[0].isalnum() else None,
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
    day = None
    if stamp := node.css_first(".date[data-date]"):
        epoch = int(stamp.attributes["data-date"])
        if epoch > 0:
            day = datetime.fromtimestamp(epoch, tz=UTC).date()
    elif stamp := node.css_first("time[datetime]"):
        day = date.fromisoformat(stamp.attributes["datetime"][:10])
    cover = _cover_id(node)
    return Publication(
        id=int(key),
        title=title,
        variant_of=base if is_variant else None,
        slug=slug if not is_variant and not variants else None,
        year=day.year if day else None,
        store_date=day,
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


def _check_field_limit(
    exc: ValidationError, operation: Operation, series_id: int | None, issue_id: int | None = None
) -> None:
    # Only known descriptive size constraints are local. Never downgrade an
    # identity, type, missing-field or mixed validation error.
    fields = IssueDetails.model_fields.keys() if issue_id is not None else {"title", "publisher"}
    errors = exc.errors(include_input=False, include_url=False)
    if not errors or not all(
        e["type"] in {"string_too_long", "too_long"}
        and len(e["loc"]) == 1
        and e["loc"][0] in fields
        for e in errors
    ):
        return
    field = str(errors[0]["loc"][0])
    logger.warning(
        "locg_response_field_limit",
        operation=operation,
        http_status=200,
        locg_series_id=series_id,
        locg_issue_id=issue_id,
        field=field,
        limit=errors[0].get("ctx", {}).get("max_length"),
    )
    raise LocgResponseLimitError(
        f"LOCG returned more {field.replace('_', ' ')} data than Pullbox can store. "
        "Only this lookup was skipped."
    ) from None


def _parse(
    raw: bytearray,
    series_id: int | None,
    offset: int | None,
    *,
    operation: Operation,
    diagnostics: "_ListDiagnostics",
) -> SeriesPage | PublicationPage | CatalogPage:
    diagnostics.stage = "json"
    data = json.loads(raw)
    diagnostics.stage = "envelope"
    cfg = data["configurator"]
    grouped = series_id is None
    catalog = operation == "Catalog"
    diagnostics.stage = "series_id"
    if str(cfg.get("series_id") or 0) != str(series_id or 0):
        raise CatalogPreviewError("LOCG did not confirm the selected series ID.")
    diagnostics.stage = "envelope"
    if (
        cfg["list"] != ("series" if catalog else "search")
        or (not catalog and cfg["list_option"] != ("series" if grouped else ""))
        or str(cfg["extendable"]) not in ("0", "1")
        or not isinstance(data["list"], str)
    ):
        raise ValueError
    diagnostics.stage = "row_count"
    count = diagnostics.reported_rows = _count(data["count"])
    limit = CATALOG_ROW_LIMIT if catalog else SEARCH_ROW_LIMIT
    more = diagnostics.more = str(cfg["extendable"]) == "1"
    lazy = catalog and str(cfg.get("lazy")) == "1"
    # On a final page the next cursor can reset to zero (or be absent on
    # grouped searches). Both consumers reject any overlap with earlier IDs.
    echoed = cfg.get("list_mode_offset")
    if re.fullmatch(r"[0-9]{1,9}", str(echoed)):
        diagnostics.reported_offset = int(str(echoed))
    terminal_reset = (
        offset is not None
        and offset > 0
        and not more
        and count > 0
        and (
            (lazy and str(echoed) == "0")
            or (operation == "Search" and (echoed is None or str(echoed) == "0"))
        )
    )
    diagnostics.stage = "offset"
    if not terminal_reset and str(cfg.get("list_mode_offset", 0)) != str(offset or 0):
        raise CatalogPreviewError(
            "LOCG returned a different page offset. The list was not extended."
        )
    diagnostics.stage = "markup"
    tree = import_module("selectolax.parser").HTMLParser(data["list"])
    nodes = tree.css("#comic-list-titles > li" if grouped else "#comic-list-issues > li")
    diagnostics.observed_rows = len(nodes)
    if max(count, len(nodes)) > limit:
        logger.warning(
            "locg_response_row_limit",
            operation=operation,
            http_status=200,
            reported_rows=count,
            observed_rows=len(nodes),
            row_limit=limit,
            response_bytes=len(raw),
            locg_series_id=series_id,
            offset=offset,
        )
    diagnostics.stage = "row_count"
    if len(nodes) != count:
        raise CatalogPreviewError("The publication rows did not match LOCG's page count.")
    if count > limit:
        if operation == "Catalog":
            guidance = "The catalog page was skipped. No partial results were used."
        elif operation == "Editions":
            guidance = "Only the edition list was skipped. Series matches are still available."
        else:
            guidance = "Narrow your search with a more specific title or year."
        raise LocgResponseLimitError(
            f"LOCG returned {count:,} rows, above the {limit:,}-row limit. {guidance}"
        )
    diagnostics.stage = "total"
    if catalog:
        if series_id is None or offset is None:
            raise CatalogPreviewError("LOCG did not confirm the selected series ID.")
        total = diagnostics.reported_total = _catalog_total(data, count, lazy=lazy)
        try:
            items = diagnostics.rows("publication_row", nodes, _publication)
        except (ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            if isinstance(exc, ValidationError):
                _check_field_limit(exc, operation, series_id)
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
    total = diagnostics.reported_total = _count(cfg["result_count"])
    if series_id is None:
        diagnostics.stage = "series_count"
        diagnostics.series_count = _count(data.get("series_count", total))
        if diagnostics.series_count != total:
            raise ValueError
        verified_filter = operation == "Issue counts" and cfg.get("format") == ["1"]
        return SeriesPage(
            items=diagnostics.rows(
                "series_row", nodes, lambda node: _series(node, standard=verified_filter)
            ),
            total=count if offset and not more and total == offset + count else total,
            more=more,
        )
    return PublicationPage(
        series_id=series_id,
        items=diagnostics.rows("publication_row", nodes, _publication),
        total=total,
        more=more,
    )


def _detail_date(value: str) -> str | None:
    value = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", value, flags=re.I)
    for pattern in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _description(tree: Any, exceeded: locg_contents.LimitCheck) -> str | None:
    node = tree.css_first(".listing-description")
    if not node:
        return None
    for unsafe in node.css("script, style, noscript"):
        unsafe.decompose()
    for br in node.css("br"):
        br.replace_with("\n")
    paragraphs = [
        "\n".join(" ".join(line.split()) for line in block.text().splitlines() if line.strip())
        for block in node.css("p") or [node]
    ]
    text = "\n\n".join(filter(None, paragraphs))
    return (
        text
        if text and not exceeded("description", len(text), locg_contents.MAX_DESCRIPTION)
        else None
    )


def _extra_fields(tree: Any) -> dict[str, str]:
    values: dict[str, set[str]] = {}
    for block in tree.css(".details-addtl-block"):
        key = block.css_first(".name")
        value = block.css_first(".value")
        if key and value:
            name = key.text().strip().rstrip(":").casefold()
            values.setdefault(name, set()).add(value.text().strip())
    return {key: next(iter(items)) for key, items in values.items() if len(items) == 1}


def _appearances(
    tree: Any, exceeded: locg_contents.LimitCheck
) -> tuple[tuple[str, ...] | None, IssueUniverseList | None]:
    # The overview includes a heading column and an avatar column inside each card.
    cards = [
        card
        for card in tree.css('section[id^="characters-"] .col-auto:not(.avatar)')
        if card.css_first('.name, .avatar, .character-type, .universe, a[href*="/character/"]')
    ]
    if not cards or exceeded("characters", len(cards), MAX_NAMES):
        return None, None
    characters: dict[str, str] = {}
    worlds: dict[str, str] = {}
    for card in cards:
        links = card.css(".name a")
        if len(links) != 1:
            return None, None
        match = re.fullmatch(
            r"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/character/([1-9][0-9]{0,31})/[\w-]+/?",
            links[0].attributes.get("href") or "",
        )
        name = " ".join(links[0].text().split())
        if not match or characters.setdefault(match[1], name) != name:
            return None, None
        for node in card.css(".universe"):
            world = " ".join(node.text().split())
            if world:
                worlds.setdefault(world.casefold(), world)
    choices, _ = list_choices([{"name": name} for name in characters.values()], None, None)
    if not choices:
        return None, None
    return choices["characters"], universe_choices([{"name": name} for name in worlds.values()])


def _credits(grids: list[Any], exceeded: locg_contents.LimitCheck) -> MetadataCredits | None:
    """One descriptive list for the verified edition, never a partial or variant roster."""
    stories, covers = [], []
    for grid in grids:
        stories.extend(grid.css('section[id^="creators-"]'))
        covers.extend(grid.css("section#top-level-credits #cover-artists"))
    # Separate stories must not be flattened to a single issue-wide billing.
    if len(stories) != 1 or len(covers) > 1:
        return None
    main = stories[0].css(".col-auto:not(.avatar)")
    jacket = covers[0].css(".col-auto:not(.avatar)") if covers else []
    if not main or exceeded("credits", len(main) + len(jacket), MAX_CREDITS):
        return None
    credits = []
    people: dict[str, str] = {}
    names: dict[str, str] = {}
    for index, card in enumerate([*main, *jacket]):
        links, roles = card.css(".name a"), card.css(".role")
        if len(links) != 1 or len(roles) != 1:
            return None
        match = re.fullmatch(
            r"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/people/([1-9][0-9]{0,31})/[\w-]+/?",
            links[0].attributes.get("href") or "",
        )
        name = " ".join(links[0].text().split())
        role = " ".join(roles[0].text().split()).casefold()
        if not match or any(
            text.casefold() in {"", "-", "?", "unknown", "n/a"} or "|" in text
            for text in (name, role)
        ):
            return None
        # The library groups roles by name. Never merge two people with the same billing.
        if (
            people.setdefault(match[1], name) != name
            or names.setdefault(name.casefold(), match[1]) != match[1]
        ):
            return None
        if index >= len(main) and role not in {"cover artist", "cover", "cover colorist"}:
            return None
        credits.append({"name": name, "role": "cover" if role == "cover artist" else role})
    try:
        return parse_credits(credits)
    except ValueError:
        return None


_EDITION_TERM = re.compile(
    r"\b(?:issue|variant|printing|reprint|edition|annual|omnibus|facsimile|"
    r"tpb|hardcover|vol(?:ume)?|cover [a-z])\b"
)
_CONTENT_HEADINGS = (
    ".listing-description h1, .review-content h1, .review-body h1, .review-text h1, "
    "#reviews h1, .user-review h1, .comment-body h1, .comment-content h1, .post-content h1, "
    ".discussion-feed h1, #discussion-feed h1"
)


def _parse_detail(raw: bytes | bytearray, parent_id: int, row: Publication) -> IssueDetails | None:
    tree = import_module("selectolax.parser").HTMLParser(bytes(raw))
    headings = tree.css("h1")
    addresses = tree.css('link[rel="canonical"], meta[property="og:url"]')
    parents = tree.css(
        '.series-meta a[href*="/comics/series/"], .header-intro a[href*="/comics/series/"]'
    )
    navigation = tree.css(".comic-cover-view .series-pagination > a.series")

    title = row.title.casefold()
    texts = [" ".join(h.text().split()).casefold() for h in headings]
    # Prose can refer to any issue. It cannot confirm or contradict the title.
    # A variant heading cannot establish the main issue's identity either.
    variant_heading_ids = {h.mem_id for h in tree.css(".variants h1")}
    content = {h.mem_id for h in tree.css(_CONTENT_HEADINGS)}
    main = [
        text
        for h, text in zip(headings, texts, strict=True)
        if h.mem_id not in variant_heading_ids and h.mem_id not in content
    ]
    expected = title
    # Snapshot the evidence before removing variant subtrees for field extraction.
    issue_urls = [
        node.attributes.get("href") or node.attributes.get("content") or "" for node in addresses
    ]
    series = [node.attributes.get("href") or "" for node in (*parents, *navigation)]
    evidence = {node.mem_id for node in (*parents, *navigation)}

    def conflicts() -> list[str]:
        return [
            text
            for text in main
            if text != expected and (re.search(r"[#\d]", text) or _EDITION_TERM.search(text))
        ]

    def report(reason: str, detail: IssueDetails | None = None) -> None:
        # Only counts, public numeric identities and comparisons. Never log page
        # content, user-entered titles, URLs or query strings.
        def ids(urls: list[str], path: str) -> list[int]:
            pattern = (
                rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/{path}/([0-9]{{1,10}})(?:[/?#]|$)"
            )
            return sorted({int(m[1]) for url in urls if (m := re.match(pattern, url))})[:8]

        other_links = tree.css(f'a[href*="/comics/series/{parent_id}/"]')
        competing = conflicts()
        emit = logger.info if detail is not None else logger.warning
        emit(
            "locg_issue_detail_verified" if detail is not None else "locg_issue_detail_rejected",
            parser_version=2,
            reason=reason,
            locg_series_id=parent_id,
            locg_issue_id=row.id,
            linked_address=isinstance(row, LinkedPublication),
            response_bytes=len(raw),
            headings=len(headings),
            variant_headings=len(variant_heading_ids),
            content_headings=len(content),
            matching_headings=main.count(expected),
            conflicting_headings=len(competing),
            conflict_has_issue_marker=any("#" in t for t in competing),
            conflict_has_number=any(re.search(r"\d", t) for t in competing),
            conflict_contains_title=any(expected in t for t in competing),
            conflict_has_edition_term=any(_EDITION_TERM.search(t) for t in competing),
            heading_matches=title in texts,
            heading_starts_with_title=any(t.startswith(title) for t in texts),
            addresses=len(addresses),
            issue_ids=ids(issue_urls, "comic"),
            address_has_query=any("?" in url for url in issue_urls),
            parent_links=len(parents),
            navigators=len(navigation),
            parent_ids=ids(series, "comics/series"),
            other_parent_links=sum(node.mem_id not in evidence for node in other_links),
            has_release_date=tree.css_first(".release-date") is not None,
            fields=sorted(k for k in IssueDetails.model_fields if getattr(detail, k) is not None)
            if detail is not None
            else [],
        )

    if not main:
        report("heading_count" if not headings else "no_main_heading")
        return None
    if len(headings) > 1 and not addresses:
        report("missing_issue_evidence")
        return None
    # Check the selected publication and its series, not links to related comics.
    for url in issue_urls:
        if isinstance(row, LinkedPublication) and not re.fullmatch(
            rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/comic/{row.id}/{row.slug}/?", url
        ):
            report("linked_address")
            return None
        if not re.fullmatch(
            rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/comic/{row.id}(?:/[\w-]+)?/?", url
        ):
            report("issue_address")
            return None
    # The cover navigator labels its parent simply "Series". Require an issue
    # URL to corroborate it, and never use that generic label as the series title.
    if len(navigation) > 1 or (not parents and not (navigation and addresses)):
        report("multiple_navigators" if len(navigation) > 1 else "missing_parent_evidence")
        return None
    if any(
        not re.fullmatch(
            rf"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?/comics/series/{parent_id}(?:/[\w-]+)?/?",
            url,
        )
        for url in series
    ):
        report("parent_address")
        return None

    if expected not in main:
        # A custom library title is not authority to relax a catalog match. A
        # saved address must be corroborated by the page and its parent link.
        if not isinstance(row, LinkedPublication) or not addresses:
            report(
                "catalog_heading"
                if not isinstance(row, LinkedPublication)
                else "missing_issue_evidence"
            )
            return None
        names = {" ".join(link.text().split()).casefold() for link in parents}
        if len(names) != 1 or not (name := names.pop()):
            report("linked_heading")
            return None
        expected = f"{name} #{row.expected_number}".casefold()
        if expected not in main:
            report("linked_heading")
            return None
    # Repeating a title or adding a section heading is harmless only when the
    # issue URL and parent agree and no heading identifies another edition.
    if conflicts():
        report("conflicting_heading")
        return None

    warned: set[str] = set()

    def exceeded(field: str, observed: int, limit: int) -> bool:
        if observed <= limit:
            return False
        if field not in warned:
            warned.add(field)
            logger.warning(
                "locg_issue_field_limit",
                locg_series_id=parent_id,
                locg_issue_id=row.id,
                field=field,
                observed=observed,
                limit=limit,
            )
        return True

    covers = locg_contents.alternate_covers(tree, row.id, row.slug, exceeded)
    # Keep the cover listings, but never take the main issue's fields from them.
    for variant_section in reversed(tree.css(".variants")):
        variant_section.decompose()
    pages = None
    price = None
    line = tree.css_first(".font-italic")
    parts = [part.strip() for part in line.text().split("\N{MIDDLE DOT}")] if line else []
    if parts:
        for part in parts[1:]:
            if count := re.fullmatch(r"([1-9][0-9]{0,4})\s+pages?", part, flags=re.I):
                pages = int(count[1])
            elif re.fullmatch(r"\$[0-9]{1,5}(?:\.[0-9]{2})?", part):
                price = part
    stamp = tree.css_first(".release-date")
    released = _detail_date(" ".join(stamp.text().split())) if stamp else None
    extra = _extra_fields(tree)
    entries = locg_contents.contents(tree, exceeded)
    # Older pages have no typed index. Only then fall back to the overview.
    overviews = tree.css("#stories details.story-item-overview")
    credits = characters = universes = None
    creator_credits: tuple[CreatorEvidence, ...] = ()
    if entries is not None:
        characters, universes = locg_contents.issue_cast(entries, exceeded)
        credits, creator_credits = locg_contents.issue_credits(entries, tree, exceeded)
    elif len(overviews) <= 1:
        scope = overviews[0] if overviews else tree
        grids = scope.css(
            ".inner-grid"
            if overviews
            else ".contributors .inner-grid, #stories details.story-item .inner-grid"
        )
        credits = _credits(grids, exceeded)
        characters, universes = _appearances(scope, exceeded)
    entries = entries or ()
    # Only the parent links checked above may supply a direct series address.
    parent_slugs = {
        match[1]
        for url in series
        if (
            match := re.search(
                rf"/comics/series/{parent_id}/([A-Za-z0-9][A-Za-z0-9_-]{{0,199}})/?$", url
            )
        )
    }
    detail = IssueDetails(
        parent_slug=parent_slugs.pop() if len(parent_slugs) == 1 else None,
        creator_credits=creator_credits,
        contents=entries,
        story_titles=locg_contents.issue_titles(entries, exceeded),
        alternate_covers=covers,
        credits=credits,
        characters=characters,
        universes=universes,
        page_count=pages,
        release_date=released,
        price=price,
        description=_description(tree, exceeded),
        edition_format=parts[0] if parts and pages and parts[0] else None,
        cover_type=parts[3] if len(parts) == 4 and price and pages and parts[3] else None,
        foc_date=_detail_date(extra["final order cutoff"])
        if extra.get("final order cutoff")
        else None,
        distributor_sku=extra.get("distributor sku"),
        upc=extra.get("upc"),
        isbn=extra.get("isbn"),
    )
    if len(headings) > 1:
        report("multiple_headings", detail)
    elif len(raw) > _BYTE_LIMIT:
        report("large_detail", detail)
    return detail


def _require_proxy() -> LocgRoute:
    route = locg_route()
    if route is None:
        raise LocgProxyError(
            "Live LOCG lookups are off. Enable LOCG in Settings > Metadata "
            "and check the Metadata proxy or resolver route."
        )
    return route


_CA_UNREADABLE = (
    "Pullbox can't read TRAWL's CA certificate. Check the CA path in Settings > Metadata."
)


def _require_upstream(route: LocgRoute) -> ProxySettings | None:
    """The proxy behind TRAWL in proxy mode. A missing one is a configuration problem."""
    if not (isinstance(route, TrawlRoute) and route.proxied):
        return None
    upstream = trawl_upstream(route)
    if upstream is None:
        raise LocgProxyError("Choose the proxy TRAWL should leave through in Settings > Metadata.")
    if upstream.scheme not in ("http", "https"):
        raise LocgProxyError("LOCG through TRAWL needs an HTTP or HTTPS proxy, not SOCKS5.")
    return upstream


def _require_ca(route: ProxySettings | TrawlRoute) -> str | None:
    """TRAWL re-signs TLS. A missing CA is a configuration problem, not an LOCG outage."""
    if route.ca_file is None or (isinstance(route, TrawlRoute) and route.proxied):
        return None
    if not (os.path.isfile(route.ca_file) and os.access(route.ca_file, os.R_OK)):
        raise LocgProxyError(_CA_UNREADABLE)
    return route.ca_file


def _artwork_route(route: LocgRoute) -> tuple[httpx.Proxy | None, ssl.SSLContext | bool]:
    """Covers come from S3, not LOCG. In TRAWL proxy mode they use the proxy directly."""
    if isinstance(route, DirectLocg):
        return None, True
    if (upstream := _require_upstream(route)) is not None:
        return upstream.proxy(), True
    if (ca_file := _require_ca(route)) is None:
        return route.proxy(), True
    try:
        return route.proxy(), ssl.create_default_context(cafile=ca_file)
    except (OSError, ssl.SSLError):
        raise LocgProxyError(_CA_UNREADABLE) from None


class _LocgSession:
    """One in-memory HTTP session for the serialized reader, never shared with artwork."""

    def __init__(self, browser_profile: bool) -> None:
        self._browser_profile = browser_profile
        self._client: Any = None
        self._proxy: LocgRoute | None = None
        self._upstream: ProxySettings | None = None

    async def aclose(self) -> None:
        client, self._client = self._client, None
        self._proxy = None
        self._upstream = None
        if client is not None:
            try:
                await client.close()
            except Exception:
                # Preserve the original denial or cancellation, never log transport details.
                logger.warning("locg_session_close_failed")

    async def active_proxy(self) -> LocgRoute:
        try:
            proxy = _require_proxy()
        except LocgProxyError:
            await self.aclose()
            raise
        # The frozen settings objects are replaced on activation, including credential changes.
        upstream = trawl_upstream(proxy) if isinstance(proxy, TrawlRoute) else None
        if self._proxy is not None and (self._proxy is not proxy or self._upstream is not upstream):
            await self.aclose()
            proxy = _require_proxy()
        return proxy

    def client(self, proxy: LocgRoute) -> Any:
        if self._client is not None:
            return self._client
        if (upstream := _require_upstream(proxy)) is not None:
            from pullbox.providers.metadata.locg_trawl import TrawlApiSession

            assert isinstance(proxy, TrawlRoute)
            self._client = TrawlApiSession(proxy, upstream)
            self._proxy, self._upstream = proxy, upstream
            return self._client
        curl = import_module("curl_cffi")
        requests = import_module("curl_cffi.requests")
        if isinstance(proxy, DirectLocg):
            # libcurl also reads environment proxies independently of the Python client.
            self._client = requests.AsyncSession(
                verify=True,
                trust_env=False,
                curl_options={curl.CurlOpt.PROXY: b""},
                retry=0,
                allow_redirects=False,
                timeout=20,
                impersonate="chrome" if self._browser_profile else None,
            )
            self._proxy = proxy
            return self._client
        ca_file = _require_ca(proxy)
        scheme, host, port = proxy.endpoint
        route = httpx.URL(scheme="socks5h" if scheme == "socks5" else scheme, host=host, port=port)
        user, _ = proxy.auth
        # Explicit NOPROXY prevents host environment exclusions from enabling direct traffic.
        self._client = requests.AsyncSession(
            proxy=str(route),
            proxy_auth=proxy.auth if user else None,
            verify=ca_file or True,
            trust_env=False,
            curl_options={curl.CurlOpt.NOPROXY: b""},
            retry=0,
            allow_redirects=False,
            timeout=20,
            impersonate="chrome" if self._browser_profile else None,
        )
        self._proxy = proxy
        return self._client


async def _fetch(
    query: str,
    series_id: int | None,
    proxy: LocgRoute,
    session: _LocgSession,
    offset: int | None = None,
    *,
    standard: bool = False,
    diagnostics: "_ResponseDiagnostics",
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
        if series_id is not None and offset is not None
        else [
            ("addons", "1"),
            ("list", "search"),
            ("list_mode_offset", str(offset or 0)),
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
    return await _download(proxy, session, params=params, diagnostics=diagnostics)


class _MissingIssueError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


@dataclass(slots=True)
class _ResponseDiagnostics:
    observed_bytes: int = 0
    http_status: int | None = None

    def check_list_size(
        self, operation: Operation, series_id: int | None, offset: int | None
    ) -> None:
        if self.observed_bytes <= _BYTE_LIMIT:
            return
        logger.warning(
            "locg_response_byte_limit",
            operation=operation,
            locg_series_id=series_id,
            offset=offset,
            http_status=self.http_status,
            observed_bytes=self.observed_bytes,
            byte_limit=_BYTE_LIMIT,
        )
        guidance = (
            "Narrow your search with a more specific title or year."
            if operation in ("Search", "Issue counts")
            else "Only this lookup was skipped."
        )
        raise LocgResponseLimitError(
            f"LOCG {operation.lower()} exceeded the {_BYTE_LIMIT // (1024 * 1024)} MiB limit. "
            f"{guidance}"
        ) from None

    def report_detail(self, series_id: int, issue_id: int, exc: Exception) -> None:
        # Never log the response, exception text, arbitrary field names or validation inputs.
        field = code = None
        if self.observed_bytes > DETAIL_BYTE_LIMIT:
            reason = "response_too_large"
        elif self.http_status is None:
            reason = "transport_error"
        elif isinstance(exc, ValidationError):
            reason = "validation_error"
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            if errors:
                location = errors[0]["loc"]
                if location and location[0] in IssueDetails.model_fields:
                    field = location[0]
                kind = errors[0]["type"]
                if kind in {
                    "too_long",
                    "string_too_long",
                    "int_parsing",
                    "greater_than",
                    "less_than_equal",
                    "missing",
                    "extra_forbidden",
                    "value_error",
                }:
                    code = kind
        else:
            reason = "parse_error"
        logger.warning(
            "locg_issue_detail_failed",
            reason=reason,
            locg_series_id=series_id,
            locg_issue_id=issue_id,
            http_status=self.http_status,
            observed_bytes=self.observed_bytes,
            byte_limit=DETAIL_BYTE_LIMIT,
            validation_field=field,
            validation_code=code,
        )


@dataclass(slots=True)
class _ListDiagnostics(_ResponseDiagnostics):
    """Request-local parser progress. Never retain a query, row, or response body."""

    stage: str = "transport"
    reported_rows: int | None = None
    reported_offset: int | None = None
    observed_rows: int | None = None
    reported_total: int | None = None
    series_count: int | None = None
    more: bool | None = None
    row_number: int | None = None
    distinct_ids: int | None = None

    def rows[T: (SeriesHit, Publication)](
        self,
        stage: Literal["series_row", "publication_row"],
        nodes: list[Any],
        parse: Callable[[Any], T],
    ) -> tuple[T, ...]:
        self.stage = stage
        rows = []
        for index, node in enumerate(nodes, 1):
            self.row_number = index
            rows.append(parse(node))
        self.row_number = None
        self.stage = "page"
        self.distinct_ids = len({row.id for row in rows})
        return tuple(rows)

    def report(
        self,
        operation: Operation,
        series_id: int | None,
        offset: int | None,
        exc: Exception,
        raw: bytearray | None = None,
    ) -> None:
        field = code = None
        if self.http_status is None:
            reason = "transport_error"
        elif self.stage == "json":
            reason = (
                "unexpected_markup" if raw and raw.lstrip().startswith(b"<") else "invalid_json"
            )
        elif self.distinct_ids is not None and self.distinct_ids != self.observed_rows:
            reason = "duplicate_ids"
        elif isinstance(exc, KeyError):
            reason = "missing_field"
            if exc.args and exc.args[0] in (
                "configurator",
                "list",
                "list_option",
                "extendable",
                "count",
                "result_count",
                "data-comic",
                "href",
            ):
                field = exc.args[0]
        elif isinstance(exc, ValidationError):
            reason = "validation_error"
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            if errors:
                location = errors[0]["loc"]
                if location and location[0] in (
                    SeriesHit.model_fields | Publication.model_fields | CatalogPage.model_fields
                ):
                    field = location[0]
                kind = errors[0]["type"]
                if kind in {
                    "greater_than",
                    "greater_than_equal",
                    "less_than_equal",
                    "int_type",
                    "string_too_short",
                    "string_pattern_mismatch",
                    "value_error",
                    "missing",
                }:
                    code = kind
        elif (self.stage == "series_count" and self.series_count is not None) or (
            self.stage == "row_count" and self.observed_rows is not None
        ):
            reason = "count_mismatch"
        else:
            reason = "parse_error"
        logger.warning(
            "locg_list_failed",
            operation=operation,
            stage=self.stage,
            reason=reason,
            locg_series_id=series_id,
            offset=offset,
            http_status=self.http_status,
            observed_bytes=self.observed_bytes,
            byte_limit=_BYTE_LIMIT,
            reported_rows=self.reported_rows,
            reported_offset=self.reported_offset,
            observed_rows=self.observed_rows,
            reported_total=self.reported_total,
            series_count=self.series_count,
            more=self.more,
            row_number=self.row_number,
            distinct_ids=self.distinct_ids,
            validation_field=field,
            validation_code=code,
        )


async def _download(
    proxy: LocgRoute,
    session: _LocgSession,
    *,
    params: list[tuple[str, str]] | None = None,
    publication: Publication | None = None,
    series_address: tuple[int, str] | None = None,
    diagnostics: _ResponseDiagnostics | None = None,
) -> bytearray:
    buf = bytearray()
    limit = DETAIL_BYTE_LIMIT if publication is not None or series_address else _BYTE_LIMIT

    def receive(chunk: bytes) -> int:
        if diagnostics is not None:
            # The client may wrap a callback failure before handing control back.
            diagnostics.observed_bytes = len(buf) + len(chunk)
        if len(buf) + len(chunk) > limit:
            raise ValueError("LOCG response exceeded preview limit")
        buf.extend(chunk)
        return len(chunk)

    client = session.client(proxy)
    metrics.requests["locg"] += 1
    if publication is not None or series_address is not None:
        if series_address:
            url = f"{_ORIGIN}/comics/series/{series_address[0]}/{series_address[1]}"
        else:
            assert publication is not None
            url = f"{_ORIGIN}/comic/{publication.id}/{publication.slug}"
        response = await client.get(
            url,
            content_callback=receive,
            headers={"Accept": "text/html"},
        )
        if response.status_code in (404, 410):
            raise _MissingIssueError(response.status_code)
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
        requested = retry_after_seconds(
            response.headers.get("Retry-After") or response.headers.get("retry-after"),
            default=minimum,
        )
        raise LocgPausedError(max(requested, minimum), status=response.status_code)
    if response.status_code != 200:
        status = response.status_code
        confirmed = None
        if status == 403:
            confirmed = any(
                key.casefold() == "cf-mitigated" and value.strip().casefold() == "challenge"
                for key, value in response.headers.items()
            )
        raise LocgDeniedError(
            status, denial_message(status, confirmed), challenge_confirmed=confirmed
        )
    return buf


class LocgPreviewReader:
    """One paced reader per app, shared by all queries, users and edition lookups."""

    def __init__(
        self,
        *,
        browser_profile: bool = False,
        clock: Callable[[], float] = time.monotonic,
        store: LocgStore | None = None,
    ) -> None:
        self._store = store
        self._session = _LocgSession(browser_profile)
        self._clock = clock
        self._attempts: deque[float] = deque()
        self._paused_until = 0.0
        self._stopped = False
        self._next = 0.0
        self._next_search = 0.0
        self._lock = asyncio.Lock()
        self._covers = ThumbnailCache(get_settings().data_dir if store else None)
        self._cover_next = 0.0
        self._cover_lock = asyncio.Lock()
        self._covers_paused_until = 0.0
        self._cover_usage = ArtworkUsage()
        self._pending_cover_result: (
            tuple[datetime, int | None, float, bool, locg_artwork.ArtworkRequest] | None
        ) = None

    @property
    def spacing_remaining(self) -> int:
        return max(0, math.ceil(self._next - self._clock()))

    async def aclose(self) -> None:
        async with self._lock:
            await self._session.aclose()

    def cached_thumbnail(self, cover_id: int) -> bytes | None:
        return self._covers.peek(("locg", cover_id, "medium"))

    async def thumbnail(self, cover_id: int) -> bytes | None:
        """Read only static cover assets, never an issue detail page or a supplied URL."""

        requested = False

        async def fetch() -> bytes | None:
            nonlocal requested
            requested = True
            try:
                return await self._artwork(cover_id, full=False)
            except ArtworkDeferredError:
                # A search card can keep its placeholder. Only library repairs queue.
                return None

        pixels = await self._covers.get(("locg", cover_id, "medium"), fetch)
        if pixels and not requested and self._store:
            await self._store.artwork.hit()
        return pixels

    async def library_cover(self, cover_id: int) -> bytes | None:
        return await self._artwork(cover_id, full=True)

    async def character_portrait(self, character_id: int) -> bytes | None:
        return await self._artwork(character_id, full=True, portrait="character")

    async def creator_portrait(self, creator_id: int) -> bytes | None:
        return await self._artwork(creator_id, full=True, portrait="creator")

    async def _record_cover_result(self) -> ArtworkUsage:
        # If the ledger was busy, persist the previous response before any new CDN request.
        if self._store and self._pending_cover_result:
            started, status, pause, valid, request = self._pending_cover_result
            usage = await self._store.artwork.finish(
                started, status, pause=pause, valid=valid, request=request
            )
            self._pending_cover_result = None
            return usage
        return self._cover_usage

    async def _artwork(
        self, cover_id: int, *, full: bool, portrait: Literal["character", "creator"] | None = None
    ) -> bytes | None:
        if not 0 < cover_id < 10**18:
            return None
        async with self._cover_lock:
            if not self._store:
                if self._cover_usage.hold:
                    raise ArtworkDeferredError("access")
                remaining = max(self._paused_until, self._covers_paused_until) - self._clock()
                if remaining > 0:
                    raise ArtworkDeferredError(
                        "artwork_403" if self._cover_usage.last_status == 403 else "cooldown",
                        datetime.now(UTC) + timedelta(seconds=remaining),
                    )
            if (delay := self._cover_next - self._clock()) > 0:
                await asyncio.sleep(delay)
            try:
                await self._record_cover_result()
                if self._stopped:
                    raise ArtworkDeferredError("metadata")
                if self._store:
                    state = await self._store.diagnostics()
                    if state.hold or state.paused_until:
                        raise ArtworkDeferredError(
                            "metadata", None if state.hold else state.paused_until
                        )
                return await self._download_artwork(cover_id, full=full, portrait=portrait)
            except LocgProxyError:
                raise ArtworkDeferredError("proxy") from None
            except CatalogPreviewError:
                raise ArtworkDeferredError("history") from None

    async def _download_artwork(
        self, cover_id: int, *, full: bool, portrait: Literal["character", "creator"] | None = None
    ) -> bytes | None:
        root = _COVER_ROOT.removesuffix("medium-") + "large-" if full else _COVER_ROOT
        if portrait == "character":
            root = "https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-"
        elif portrait == "creator":
            root = "https://s3.amazonaws.com/comicgeeks/people/avatars/"
        kind: locg_artwork.ArtworkKind = (
            "Character portrait"
            if portrait == "character"
            else "Creator portrait"
            if portrait == "creator"
            else "Cover"
            if full
            else "Thumbnail"
        )
        key = f"{kind}:{cover_id}"
        ledger = self._store.artwork if self._store else None
        if ledger:
            started = await ledger.reserve(full=full, check_route=_require_proxy, key=key)
            if started is None:
                return None
        else:
            started = None
            self._cover_usage.trim(datetime.now(UTC))
            if self._cover_usage.exhausted(key):
                return None
        status = None
        pause = 0.0
        pixels = None
        missing = False
        route_name: locg_artwork.RouteLabel = "Unavailable"
        try:
            selected = _require_proxy()
            route_name = locg_artwork.route_label(selected)
            route, verify = _artwork_route(selected)
            transport = httpx.AsyncHTTPTransport(proxy=route, verify=verify, trust_env=False)
            async with (
                asyncio.timeout(10),
                httpx.AsyncClient(
                    transport=transport, trust_env=False, follow_redirects=False, timeout=8
                ) as client,
                client.stream(
                    "GET",
                    f"{root}{cover_id}.jpg",
                    headers={"Accept": "image/jpeg", "Accept-Encoding": "identity"},
                ) as response,
            ):
                status = response.status_code
                missing = status == 404 or (
                    status == 403 and await locg_artwork.missing_key(response)
                )
                if status == 403 and not missing:
                    pause = retry_after_seconds(response.headers.get("Retry-After"), default=0)
                elif status in (401, 429) or status >= 500:
                    pause = max(
                        _ARTWORK_COOLDOWN_SECONDS,
                        retry_after_seconds(
                            response.headers.get("Retry-After"), default=_ARTWORK_COOLDOWN_SECONDS
                        ),
                    )
                elif not missing:
                    pixels = await read_thumbnail(response, allow_jpg=True, full=full)
        except LocgProxyError:
            raise
        except (httpx.HTTPError, OSError, RuntimeError, ImportError, ValueError):
            pause = _ARTWORK_COOLDOWN_SECONDS
        finally:
            denied = status in (401, 403) and not missing
            sid, iid = locg_artwork.artwork_target.get()
            request = locg_artwork.ArtworkRequest(
                series_id=sid,
                issue_id=iid,
                image_id=cover_id,
                route=route_name,
                kind=kind,
                result=(
                    "Missing image"
                    if missing
                    else "Access denied"
                    if denied
                    else "Rate limited"
                    if status == 429
                    else "Service unavailable"
                    if status and status >= 500
                    else "Request failed"
                    if pause or not status
                    else "Saved response"
                    if pixels
                    else "Invalid image"
                ),
            )
            if ledger and started:
                self._pending_cover_result = started, status, pause, pixels is not None, request
                usage = await self._record_cover_result()
            else:
                usage = self._cover_usage
                now = datetime.now(UTC)
                usage.paused_until = None
                usage.record(now, status, pause, pixels is not None, request)
                pause = (usage.paused_until - now).total_seconds() if usage.paused_until else 0
                self._covers_paused_until = self._clock() + pause
            log = logger.warning if denied or pause else logger.info
            log(
                "locg_artwork_response",
                http_status=status,
                retry_at=usage.paused_until.isoformat() if usage.paused_until else None,
                **request.model_dump(),
            )
            self._cover_next = self._clock() + ARTWORK_INTERVAL
        if request.exhausted:
            return None
        if gate := usage.gate():
            raise gate
        return pixels

    async def series(self, query: str, *, offset: int | None = None) -> SeriesPage:
        page = await self._read(query, None, offset)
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

    async def series_details(self, series_id: int, slug: str) -> SeriesHit | None:
        from pullbox.providers.metadata.locg_series_profile import parse_series

        if not 0 < series_id < 10**19 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", slug):
            return None
        diagnostics = _ResponseDiagnostics()
        try:
            async with self._paced("Series details") as proxy:
                try:
                    raw = await _download(
                        proxy,
                        self._session,
                        series_address=(series_id, slug),
                        diagnostics=diagnostics,
                    )
                except Exception:
                    if diagnostics.observed_bytes > DETAIL_BYTE_LIMIT:
                        raise LocgResponseLimitError(
                            "LOCG series details exceeded the size limit. "
                            "Only this lookup was skipped."
                        ) from None
                    raise
        except _MissingIssueError:
            return None
        return await asyncio.to_thread(parse_series, bytes(raw), series_id, slug)

    async def issue_details(self, series_id: int, row: Publication) -> IssueDetails | None:
        if not row.slug or row.variant_of or row.format_label:
            return None
        try:
            async with self._paced("Issue details") as proxy:
                diagnostics = _ResponseDiagnostics()
                try:
                    raw = await _download(
                        proxy, self._session, publication=row, diagnostics=diagnostics
                    )
                    diagnostics.http_status = 200
                    if diagnostics.observed_bytes > DETAIL_BYTE_LIMIT:
                        raise LocgDetailTooLargeError()
                    return _parse_detail(raw, series_id, row)
                except (_MissingIssueError, LocgDeniedError, LocgPausedError, LocgProxyError):
                    raise
                except Exception as exc:
                    if isinstance(exc, ValidationError) and diagnostics.http_status == 200:
                        _check_field_limit(exc, "Issue details", series_id, row.id)
                    diagnostics.report_detail(series_id, row.id, exc)
                    if diagnostics.observed_bytes > DETAIL_BYTE_LIMIT:
                        raise LocgDetailTooLargeError() from None
                    raise
        except _MissingIssueError:
            return None

    async def _read(
        self,
        query: str,
        series_id: int | None,
        offset: int | None = None,
        *,
        standard: bool = False,
    ) -> SeriesPage | PublicationPage | CatalogPage:
        operation: Operation = (
            "Catalog"
            if series_id is not None and offset is not None
            else "Editions"
            if series_id is not None
            else "Issue counts"
            if standard
            else "Search"
        )
        async with self._paced(operation) as proxy:
            diagnostics = _ListDiagnostics()
            try:
                raw = await _fetch(
                    query,
                    series_id,
                    proxy,
                    self._session,
                    offset,
                    standard=standard,
                    diagnostics=diagnostics,
                )
            except (LocgPausedError, LocgDeniedError, LocgProxyError):
                raise
            except Exception as exc:
                # A client may wrap the callback error. Trust the byte counter, not its message.
                diagnostics.check_list_size(operation, series_id, offset)
                diagnostics.report(operation, series_id, offset, exc)
                raise
            diagnostics.http_status = 200
            diagnostics.check_list_size(operation, series_id, offset)
            try:
                return _parse(raw, series_id, offset, operation=operation, diagnostics=diagnostics)
            except LocgResponseLimitError:
                raise
            except Exception as exc:
                if isinstance(exc, ValidationError):
                    _check_field_limit(exc, operation, series_id)
                diagnostics.report(operation, series_id, offset, exc, raw)
                raise

    @asynccontextmanager
    async def _paced(self, operation: Operation) -> AsyncIterator[LocgRoute]:
        async with self._lock:
            if self._stopped:
                raise LocgDeniedError(
                    None, "Live LOCG lookups stopped after an unverified response."
                )
            now = self._clock()
            while self._attempts and self._attempts[0] <= now - 3600:
                self._attempts.popleft()
            if now < self._paused_until:
                raise LocgPausedError(self._paused_until - now)
            if not self._store:
                limit = hourly_limit()
                if len(self._attempts) >= limit:
                    raise LocgPausedError(self._attempts[-limit] + 3600 - now, hourly=True)
                check_priority()
                ready = self._next_search if interactive_search(operation) else self._next
                if (delay := ready - now) > 0:
                    await wait_for_spacing(delay)
                    check_priority()
            proxy = await self._session.active_proxy()
            # Commit admission before I/O. The local guard is also used by offline readers.
            started = None
            if self._store:
                try:
                    started = await self._store.reserve(operation, check_route=_require_proxy)
                except LocgProxyError:
                    await self._session.aclose()
                    raise
            else:
                check_priority()
                self._attempts.append(self._clock())
            status = None
            confirmed = None
            pause = 0.0
            try:
                # Reserving a slot can wait; never send over a superseded route.
                if self._store:
                    proxy = await self._session.active_proxy()
                yield proxy
                status = 200
            except _MissingIssueError as exc:
                status = exc.status
                raise
            except LocgPausedError as exc:
                status = exc.status
                pause = exc.seconds
                self._paused_until = self._clock() + exc.seconds
                raise
            except LocgProxyError:
                # Turning off a queued lookup must not create a provider denial hold.
                raise
            except LocgResponseLimitError:
                # Still account for this attempt and the full spacing in finally.
                raise
            except CatalogPreviewError as exc:
                if isinstance(exc, LocgDeniedError):
                    status = exc.status
                    confirmed = exc.challenge_confirmed
                self._stopped = True
                raise
            except OSError:
                pause = _OUTAGE_SECONDS
                self._paused_until = self._clock() + _OUTAGE_SECONDS
                raise LocgPausedError(_OUTAGE_SECONDS) from None
            except Exception:
                # The client may include proxy details in errors. Never log or forward them.
                self._stopped = True
                raise CatalogPreviewError(
                    "LOCG did not return the expected response. Live lookups stopped."
                ) from None
            finally:
                try:
                    if self._store and started:
                        interval = await self._store.finish(
                            started,
                            status,
                            pause=pause,
                            hold=self._stopped,
                            challenge_confirmed=confirmed,
                        )
                        # The shared hold now gates every reader until operator acknowledgement.
                        self._stopped = False
                    else:
                        interval = metadata_interval()
                        self._next_search = self._clock() + search_interval()
                    self._next = self._clock() + interval
                except CatalogPreviewError:
                    self._stopped = True
                    raise
                finally:
                    if status not in (200, 404, 410) or self._stopped:
                        await self._session.aclose()
