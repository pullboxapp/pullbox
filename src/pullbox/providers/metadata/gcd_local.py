"""GCD local series discovery and exact catalog reads, without cover or crosswalk claims."""

from __future__ import annotations

import html
import re
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, case, column, func, literal_column, not_, or_, select

from pullbox.core.catalog_page_count import gcd_catalog_pages
from pullbox.core.edition_evidence import (
    EditionConflictError,
    EditionPrinting,
    EditionReading,
    agrees,
    text_fact,
    title_key,
)
from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.issue_publication_date import gcd_publication_date
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.providers.metadata import gcd_local_arcs
from pullbox.providers.metadata.edition_choices import gcd_choices
from pullbox.providers.metadata.gcd_cast import load_local_cast
from pullbox.providers.metadata.gcd_creator_registry import (
    no_creator_links,
    read_creator_credits,
    read_creator_profile,
)
from pullbox.providers.metadata.gcd_local_contents import no_character_links, read_contents
from pullbox.providers.metadata.gcd_local_credits import read_credits
from pullbox.providers.metadata.gcd_local_database import (
    HAS_BARCODE,
    HAS_NO_BARCODE_FLAG,
    HAS_PAGE_CERTAINTY,
    HAS_PUBLICATION_DATE,
    HAS_SALE_CERTAINTY,
    ISSUE,
    LANGUAGE,
    PUBLISHER,
    SERIES,
    GcdDatabaseError,
    GcdSnapshot,
    assert_current,
    mounted_read,
    open_readonly,
    rows,
    with_page_certainty,
    with_publication_date,
)
from pullbox.providers.metadata.gcd_numbers import cover_label, normalize_gcd_issue
from pullbox.providers.metadata.gcd_publication_details import (
    local_keywords,
    local_publication_details,
    local_series_choices,
    series_publishers,
    set_store_date,
)
from pullbox.providers.metadata.gcd_variant_facts import Front, confirmed_fronts, read_front_credits
from pullbox.schemas.creator import CreatorDetails
from pullbox.schemas.metadata_sources import (
    CatalogCover,
    MetadataFetch,
    MetadataPage,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    SeriesDiscoveryQuery,
    SourceStatus,
    provider_content_rating,
)
from pullbox.services.metadata_discovery import MetadataSourceError, SourcePage
from pullbox.services.metadata_source_reads import MAX_PAGE, PAGE_SIZE, page_number, source_id

if TYPE_CHECKING:
    import sqlite3
    import threading
    from collections.abc import Callable

    from sqlalchemy.sql import Select

    from pullbox.core.publisher_names import PublisherNames
    from pullbox.core.publisher_relationships import CatalogPublisher
    from pullbox.schemas.metadata_credits import MetadataCredit

SOURCE = MetadataSource.GCD_LOCAL
BASE = ISSUE.alias("base_issue")
ISSUE_FROM = ISSUE.outerjoin(BASE, ISSUE.c.variant_of_id == BASE.c.id)
CANONICAL = or_(ISSUE.c.variant_of_id.is_(None), BASE.c.series_id != ISSUE.c.series_id)
# Official dumps lack planner statistics. Boolean NOT avoids the low-selectivity
# deleted index, letting these per-series reads use the existing series index.
ISSUE_PUBLIC = not_(ISSUE.c.deleted)
PUBLIC = (SERIES.c.deleted == 0) & (SERIES.c.is_comics_publication == 1)
SERIES_FROM = SERIES.outerjoin(
    PUBLISHER, (PUBLISHER.c.id == SERIES.c.publisher_id) & (PUBLISHER.c.deleted == 0)
).outerjoin(LANGUAGE, LANGUAGE.c.id == SERIES.c.language_id)


def _variants(
    db: sqlite3.Connection, base: int, series: int, columns: set[str]
) -> tuple[CatalogCover, ...]:
    # Same-series variants are separate records in the dump, not additional issues.
    fields = [
        literal_column("gcd_issue." + name, type_=String())
        for name in ("variant_name", "price", "barcode", "isbn", "publication_date")
        if name in columns
    ]
    if "no_barcode" in columns:
        fields.append(literal_column("gcd_issue.no_barcode"))
    if "no_isbn" in columns:
        fields.append(literal_column("gcd_issue.no_isbn"))
    data = rows(
        db,
        select(ISSUE.c.id, ISSUE.c.number, *fields)
        .where(
            ISSUE.c.variant_of_id == base,
            ISSUE.c.series_id == series,
            ISSUE.c.id != base,
            ISSUE_PUBLIC,
        )
        .order_by(ISSUE.c.id)
        .limit(1001),
    )
    if len(data) > 1000:
        return ()
    covers = []
    for raw in data:
        row = dict(raw)
        try:
            key = str(row["id"])
            covers.append(
                CatalogCover(
                    external_id=key,
                    category="other",
                    name=row.get("variant_name")
                    or cover_label(row["number"])
                    or f"GCD variant {key}",
                    resource_url=f"https://www.comics.org/issue/{key}/",
                    price=row.get("price") or None,
                    barcode=None if row.get("no_barcode") else row.get("barcode") or None,
                    isbn=None if row.get("no_isbn") else row.get("isbn") or None,
                    publication_date=row.get("publication_date") or None,
                )
            )
        except ValueError:
            continue
    return tuple(covers)


def _catalog_barcodes(
    db: sqlite3.Connection,
    series: int,
    issues: list[ProviderIssueRead],
    *,
    has_no_barcode_flag: bool,
) -> None:
    """Collect base and sibling barcodes in one bounded read per catalog page."""
    by_id = {int(issue.external_id): issue for issue in issues}
    barcode = literal_column("gcd_issue.barcode", type_=String())
    query = select(ISSUE.c.id, ISSUE.c.variant_of_id, barcode).where(
        ISSUE.c.series_id == series,
        ISSUE_PUBLIC,
        func.length(barcode).between(12, 40),
        or_(ISSUE.c.id.in_(by_id.keys()), ISSUE.c.variant_of_id.in_(by_id.keys())),
    )
    if has_no_barcode_flag:
        query = query.where(literal_column("gcd_issue.no_barcode") == 0)
    found = rows(db, query.limit(10001))
    if len(found) > 10000:
        return
    variants: dict[int, list[str]] = {}
    for row in found:
        if row["variant_of_id"] is None:
            by_id[row["id"]].catalog_upc = exact_cover_code(row["barcode"])
        elif row["variant_of_id"] in by_id and (code := exact_cover_code(row["barcode"])):
            variants.setdefault(row["variant_of_id"], []).append(code)
    for parent, codes in variants.items():
        if len(codes) <= 1000:
            by_id[parent].alternate_upcs = tuple(codes)
        else:
            by_id[parent].catalog_upc = None


def issue_query() -> Select[Any]:
    return select(ISSUE).select_from(ISSUE_FROM).where(ISSUE_PUBLIC, CANONICAL)


def series_query() -> Select[Any]:
    count = (
        select(func.count())
        .select_from(ISSUE_FROM)
        .where(
            ISSUE.c.series_id == SERIES.c.id,
            ISSUE_PUBLIC,
            CANONICAL,
        )
        .correlate(SERIES)
        .scalar_subquery()
    )
    return (
        select(
            SERIES,
            PUBLISHER.c.name.label("publisher"),
            LANGUAGE.c.code.label("language"),
            count.label("issue_count"),
        )
        .select_from(SERIES_FROM)
        .where(PUBLIC)
    )


def _date(value: str | None) -> date | None:
    if value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass  # GCD legitimately stores partial dates, including YYYY-MM-00.
    return None


def _series(row: sqlite3.Row, snapshot: GcdSnapshot) -> ProviderSeriesRead:
    return ProviderSeriesRead(
        source=SOURCE,
        identity_namespace=SOURCE.identity_namespace,
        external_id=str(row["id"]),
        title=row["name"],
        sort_title=row["sort_name"],
        year_start=row["year_began"] or None,
        year_end=row["year_ended"] or None,
        publisher=row["publisher"],
        issue_count=row["issue_count"],
        language=row["language"],
        status="continuing" if row["is_current"] else "ended",
        description=html.escape(row["notes"][:20000]) if row["notes"] else None,
        resource_url=f"https://www.comics.org/series/{row['id']}/",
        source_updated_at=snapshot.validated_at,
    )


def _issue(
    row: sqlite3.Row,
    snapshot: GcdSnapshot,
    credits: tuple[MetadataCredit, ...] | None = None,
    *,
    detail: bool = False,
) -> ProviderIssueRead:
    fields = dict(row)
    pages, choice = gcd_catalog_pages(row["page_count"], fields.get("page_count_uncertain"))
    result = ProviderIssueRead(
        content_rating=provider_content_rating(fields.get("rating")),
        credits=credits,
        source=SOURCE,
        identity_namespace=SOURCE.identity_namespace,
        external_id=str(row["id"]),
        series_external_id=str(row["series_id"]),
        issue_number_text=row["number"],
        title=row["title"] or None,
        cover_date=_date(row["key_date"]),
        publication_date_choice=gcd_publication_date(
            fields.get("publication_date"), row["key_date"]
        ),
        page_count=pages,
        page_count_choice=choice,
        resource_url=f"https://www.comics.org/issue/{row['id']}/",
        source_updated_at=snapshot.validated_at,
    )
    set_store_date(result, row["on_sale_date"], fields.get("on_sale_date_uncertain"))
    if detail:
        result.edition_choices = gcd_choices(fields)
    return normalize_gcd_issue(result, detail=detail)


def _same_day_cover(base: sqlite3.Row, other: sqlite3.Row, sale: date | None) -> bool:
    """GCD uses variant_of for both cover alternatives and later printings."""
    row = dict(other)
    label = row.get("variant_name") or ""
    return bool(
        sale
        and base["on_sale_date"]
        and sale.isoformat().startswith(base["on_sale_date"])
        and other["variant_of_id"] == base["id"]
        and other["number"] == base["number"]
        and re.search(r"\bcover\b", label, re.I)
        and not re.search(r"print|edition|facsimile|reissue|\?", label, re.I)
        and row.get("on_sale_date_uncertain") == 0
        and other["on_sale_date"] == sale.isoformat()
        and other["page_count"] == base["page_count"]
        and base["page_count"]
        and not row.get("page_count_uncertain")
        and not row.get("isbn")
        and not row.get("barcode")
    )


class GcdLocalSource:
    def __init__(self, snapshot: GcdSnapshot | None) -> None:
        if snapshot is None:
            raise MetadataSourceError(SourceStatus.UNCONFIGURED)
        self.snapshot = snapshot

    async def _read[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        def read(stop: threading.Event, deadline: float) -> T:
            observed = assert_current(self.snapshot)
            with open_readonly(Path(self.snapshot.path), stop, deadline) as db:
                result = operation(db)
            assert_current(self.snapshot, expected=observed)
            return result

        try:
            return await mounted_read(read)
        except GcdDatabaseError as exc:
            raise MetadataSourceError(exc.status) from exc

    async def check(self) -> None:
        await self._read(lambda db: rows(db, series_query().limit(1)))

    async def issue_search_labels(self, ids: list[int]) -> dict[str, tuple[str, str]]:
        """Look up the printed number and a bounded notes prefix for exact issue IDs only."""
        query = select(
            ISSUE.c.id, ISSUE.c.number, func.substr(ISSUE.c.notes, 1, 512).label("notes")
        ).where(ISSUE.c.id.in_(ids), ISSUE_PUBLIC, ISSUE.c.variant_of_id.is_(None))
        result = await self._read(lambda db: rows(db, query))
        return {str(r["id"]): (r["number"], r["notes"] or "") for r in result}

    async def cover_facts(self, expected: dict[int, tuple[int, int | None]]) -> dict[int, Front]:
        return await self._read(lambda db: confirmed_fronts(db, expected))

    async def creator(self, identifier: str) -> MetadataFetch[CreatorDetails]:
        profile = await self._read(lambda db: read_creator_profile(db, int(identifier)))
        return MetadataFetch[CreatorDetails](
            status=SourceStatus.OK if profile else SourceStatus.NOT_FOUND, data=profile
        )

    async def confirm_missing_credits(
        self, external_id: str, *, absent: bool, creators: bool
    ) -> bool:
        """Don't cache filtered editions, malformed rosters or unreadable dumps as empty."""
        identifier = int(source_id(SOURCE, MetadataEntityKind.ISSUE, external_id))
        if absent:
            query = select(ISSUE.c.id).where(ISSUE.c.id == identifier)
            return not await self._read(lambda db: rows(db, query))
        check = no_creator_links if creators else no_character_links
        return await self._read(lambda db: check(db, identifier))

    async def series_publishers(self, ids: set[int]) -> dict[int, CatalogPublisher]:
        if len(ids) > 200:
            raise ValueError("Select at most 200 GCD series at a time.")
        return await self._read(lambda db: series_publishers(db, ids))

    async def verified_cover_brand(
        self, series_id: str, issue_id: str, brand: str, publisher: str, names: PublisherNames
    ) -> bool:
        from pullbox.providers.metadata.gcd_publication_details import verified_cover_brand

        return await self._read(
            lambda db: verified_cover_brand(db, series_id, issue_id, brand, publisher, names)
        )

    async def one_shot_issue(self, series_id: str, year: int) -> tuple[str, str] | None:
        """Require explicit one-shot format and one canonical issue in the linked volume."""
        return await self._standalone_issue(series_id, year, require_one_shot=True)

    async def standalone_edition(
        self,
        series_id: str,
        *,
        require_single_printing: bool = False,
        review_base: bool = False,
        cover_sale: date | None = None,
        numbered: bool = False,
    ) -> tuple[ProviderSeriesRead, ProviderIssueRead] | None:
        """Read edition facts without fetching credits or artwork."""

        def read(db: sqlite3.Connection) -> tuple[ProviderSeriesRead, ProviderIssueRead] | None:
            profile_query = (
                series_query()
                .add_columns(HAS_PAGE_CERTAINTY.label("has_certainty"))
                .where(SERIES.c.id == series_id)
            )
            strict = require_single_printing or review_base
            if strict and not numbered:
                profile_query = profile_query.where(
                    SERIES.c.is_current == 0, column("is_singleton") == 1
                )
            found = rows(db, profile_query)
            if not found or found[0]["issue_count"] != 1:
                return None
            query = issue_query()
            if require_single_printing:
                # A catalog page omits variants. Without a date, never infer
                # which printing the user owns from that filtered list.
                query = select(ISSUE).where(ISSUE_PUBLIC)
            if strict:
                columns = {
                    r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")
                }
                for key in (
                    "on_sale_date_uncertain",
                    "isbn",
                    "no_isbn",
                    "barcode",
                    "no_barcode",
                    "variant_name",
                ):
                    if key in columns:
                        query = query.add_columns(literal_column(f"gcd_issue.{key}"))
            query = with_page_certainty(query, found[0]["has_certainty"])
            limit = 101 if require_single_printing and cover_sale else 2
            members = rows(db, query.where(ISSUE.c.series_id == series_id).limit(limit))
            bases = [m for m in members if m["variant_of_id"] is None]
            if (
                len(members) >= limit
                or len(bases) != 1
                or bases[0]["number"] != ("1" if numbered else "[nn]")
            ):
                return None
            base = bases[0]
            if any(not _same_day_cover(base, m, cover_sale) for m in members if m is not base):
                return None
            if strict:
                row = dict(base)
                if row["variant_of_id"] is not None or row.get("variant_name"):
                    return None
                if row["on_sale_date"] and row.get("on_sale_date_uncertain") is None:
                    return None
            profile = _series(found[0], self.snapshot)
            profile.publication_choices = local_series_choices(db, found[0], profile)
            if (
                require_single_printing
                and profile.publication_choices.get("binding") == "saddle-stitched"
            ):
                if not db.execute(
                    "SELECT 1 FROM pragma_table_info('gcd_series') WHERE name='publishing_format'"
                ).fetchone():
                    return None
                publication = rows(
                    db,
                    select(column("publishing_format"))
                    .select_from(SERIES)
                    .where(SERIES.c.id == series_id),
                )
                if text_fact(publication[0][0]) not in {"one-shot", "one shot"}:
                    return None
            return profile, _issue(base, self.snapshot, detail=strict)

        return await self._read(read)

    async def unnumbered_issue_id(
        self, series_id: str, year: int, *, store_date: date | None = None, automatic: bool = False
    ) -> str | None:
        """A standalone publication need not be marketed as a one-shot to link its issue."""
        member = await self._standalone_issue(
            series_id, year, require_one_shot=False, store_date=store_date, automatic=automatic
        )
        return member[0] if member and member[1] == "[nn]" else None

    async def _standalone_issue(
        self,
        series_id: str,
        year: int,
        *,
        require_one_shot: bool,
        store_date: date | None = None,
        automatic: bool = False,
    ) -> tuple[str, str] | None:

        def read(db: sqlite3.Connection) -> tuple[str, str] | None:
            query = series_query().where(
                SERIES.c.id == series_id,
                SERIES.c.is_current == 0,
                column("is_singleton") == 1,
            )
            if require_one_shot:
                query = query.add_columns(column("publishing_format"))
            matches = rows(db, query)
            if not matches or matches[0]["issue_count"] != 1:
                return None
            if require_one_shot:
                publication = matches[0]["publishing_format"]
                if not isinstance(publication, str):
                    return None
                formats = publication.casefold().split(";")
                if not any(term.strip() in {"one-shot", "one shot"} for term in formats):
                    return None
            members = issue_query().where(ISSUE.c.series_id == series_id).limit(2)
            different_year = matches[0]["year_began"] != year
            if automatic and different_year:
                return None
            if automatic or different_year:
                # Only a reviewed link can bridge publication years. Automatic
                # matches always need a certain sale date, even in the same year.
                if (
                    require_one_shot
                    or store_date is None
                    or (different_year and store_date.year != matches[0]["year_began"])
                ):
                    return None
                columns = {
                    r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")
                }
                if "on_sale_date_uncertain" not in columns:
                    return None
                members = members.where(
                    ISSUE.c.on_sale_date == store_date.isoformat(),
                    literal_column("gcd_issue.on_sale_date_uncertain") == 0,
                    ISSUE.c.variant_of_id.is_(None),
                )
            issues = rows(db, members)
            if len(issues) != 1:
                return None
            return str(issues[0]["id"]), str(issues[0]["number"])

        return await self._read(read)

    async def collected_edition_member(
        self, series_id: str, year: int, binding: str, title: str
    ) -> EditionReading | None:
        """Read the sole printing, not the numbered stories it reprints."""

        def read(db: sqlite3.Connection) -> EditionReading | None:
            titles = rows(
                db,
                select(
                    SERIES.c.name,
                    SERIES.c.year_began,
                    SERIES.c.is_current,
                    column("is_singleton"),
                    column("publishing_format"),
                    column("binding"),
                ).where(PUBLIC, SERIES.c.id == series_id),
            )
            if not titles:
                return None
            series = titles[0]
            valid = all(
                (
                    agrees(title_key(series["name"]), title),
                    agrees(series["year_began"], year),
                    agrees(series["is_current"], 0),
                    agrees(series["is_singleton"], 1),
                    agrees(text_fact(series["publishing_format"]), "collected edition"),
                    agrees(text_fact(series["binding"]), binding),
                )
            )
            # Include variants in the ambiguity check; never silently choose a printing.
            members = rows(
                db,
                select(ISSUE, column("volume"), column("valid_isbn"))
                .where(ISSUE_PUBLIC, ISSUE.c.series_id == series_id)
                .limit(2),
            )
            if not members:
                return EditionReading(series["name"], None, None, False)
            if len(members) != 1:
                raise EditionConflictError
            member = members[0]
            printing = EditionPrinting.gcd(
                {**member, "variant_of": member["variant_of_id"], "isbn": member["valid_isbn"]}
            )
            if member["number"] not in (None, "", "[nn]", "1"):
                raise EditionConflictError
            ready = all(
                (
                    agrees(printing.base_printing, True),
                    agrees(printing.first_volume, True),
                    agrees(printing.year, year),
                    bool(member["number"]),
                    valid,
                )
            )
            return EditionReading(series["name"], str(member["id"]), printing.isbn, ready)

        return await self._read(read)

    async def cache_token(self) -> str:
        return await self._read(
            lambda db: self.snapshot.sha256 + ":" + self.snapshot.validated_at.isoformat()
        )

    async def close(self) -> None:
        return None

    async def story_arcs(self, query: str, *, page: int = 1) -> MetadataPage[ProviderStoryArcRead]:
        page_number(page)
        if page > 100:
            raise ValueError("Story arc search is bounded to 100 pages")
        return await self._read(
            lambda db: gcd_local_arcs.search_arcs(db, self.snapshot, query, page)
        )

    async def story_arc(
        self, external_id: str, *, validator: str | None = None
    ) -> MetadataFetch[ProviderStoryArcRead]:
        identifier = source_id(SOURCE, MetadataEntityKind.STORY_ARC, external_id)
        result = await self._read(lambda db: gcd_local_arcs.read_arc(db, self.snapshot, identifier))
        return MetadataFetch(
            status=SourceStatus.OK if result else SourceStatus.NOT_FOUND, data=result
        )

    async def story_arc_issues(
        self, external_id: str, *, page: int = 1, validator: str | None = None
    ) -> MetadataFetch[MetadataPage[ProviderIssueRead]]:
        identifier = source_id(SOURCE, MetadataEntityKind.STORY_ARC, external_id)
        page_number(page)
        if page > 50:
            raise ValueError("Story arc membership is bounded to 5000 issues")

        def read(db: sqlite3.Connection) -> MetadataPage[ProviderIssueRead] | None:
            result = gcd_local_arcs.read_members(db, identifier, page)
            if result is None:
                return None
            found, total = result
            credits = read_credits(db, [row["id"] for row in found])
            return MetadataPage(
                results=[_issue(row, self.snapshot, credits.get(row["id"])) for row in found],
                total=total,
                next_page=page + 1 if page * PAGE_SIZE < total else None,
            )

        result = await self._read(read)
        return MetadataFetch(
            status=SourceStatus.OK if result else SourceStatus.NOT_FOUND, data=result
        )

    async def search(self, query: SeriesDiscoveryQuery, offset: int) -> SourcePage:
        terms = re.findall(r"\w+", query.query, flags=re.UNICODE)[:16]
        if not terms:
            return SourcePage([], 0)
        conditions = [SERIES.c.name.icontains(term, autoescape=True) for term in terms]
        if query.year is not None:
            conditions.append(SERIES.c.year_began == query.year)

        def read(db: sqlite3.Connection) -> SourcePage:
            total = rows(db, select(func.count()).select_from(SERIES).where(PUBLIC, *conditions))[
                0
            ][0]
            found = rows(
                db,
                series_query()
                .where(*conditions)
                .order_by(
                    case((func.lower(SERIES.c.name) == query.query.lower(), 0), else_=1),
                    SERIES.c.sort_name,
                    SERIES.c.year_began,
                    SERIES.c.id,
                )
                .limit(query.limit_per_source)
                .offset(offset),
            )
            more = offset + len(found) < total
            next_offset = (
                offset + query.limit_per_source
                if more and offset + query.limit_per_source <= 10000
                else None
            )
            return SourcePage(
                [_series(row, self.snapshot) for row in found],
                total,
                next_offset,
                truncated=more and next_offset is None,
            )

        return await self._read(read)

    async def series(
        self, external_id: str, *, validator: str | None = None
    ) -> MetadataFetch[ProviderSeriesRead]:
        identifier = int(source_id(SOURCE, MetadataEntityKind.SERIES, external_id))

        def read(db: sqlite3.Connection) -> ProviderSeriesRead | None:
            found = rows(db, series_query().where(SERIES.c.id == identifier))
            if not found:
                return None
            profile = _series(found[0], self.snapshot)
            profile.publication_choices = local_series_choices(db, found[0], profile)
            profile.keyword_choices = local_keywords(db, found[0]["id"], "series")
            return profile

        profile = await self._read(read)
        return MetadataFetch(
            status=SourceStatus.OK if profile else SourceStatus.NOT_FOUND,
            data=profile,
        )

    async def issues(
        self, external_id: str, *, page: int = 1, validator: str | None = None
    ) -> MetadataFetch[MetadataPage[ProviderIssueRead]]:
        identifier = int(source_id(SOURCE, MetadataEntityKind.SERIES, external_id))
        page_number(page)

        def read(db: sqlite3.Connection) -> MetadataFetch[MetadataPage[ProviderIssueRead]]:
            profile = rows(
                db,
                series_query()
                .add_columns(
                    HAS_PAGE_CERTAINTY.label("has_certainty"),
                    HAS_PUBLICATION_DATE.label("has_publication_date"),
                    HAS_SALE_CERTAINTY.label("has_sale_certainty"),
                    HAS_BARCODE.label("has_barcode"),
                    HAS_NO_BARCODE_FLAG.label("has_no_barcode_flag"),
                )
                .where(SERIES.c.id == identifier),
            )
            if not profile:
                return MetadataFetch(status=SourceStatus.NOT_FOUND)
            total = profile[0]["issue_count"]
            query = with_page_certainty(issue_query(), profile[0]["has_certainty"])
            query = with_publication_date(query, profile[0]["has_publication_date"])
            if profile[0]["has_sale_certainty"]:
                query = query.add_columns(literal_column("gcd_issue.on_sale_date_uncertain"))
            found = rows(
                db,
                query.where(ISSUE.c.series_id == identifier)
                .order_by(ISSUE.c.sort_code, ISSUE.c.id)
                .limit(PAGE_SIZE)
                .offset((page - 1) * PAGE_SIZE),
            )
            more = page * PAGE_SIZE < total
            credits = read_credits(db, [row["id"] for row in found])
            issues = [_issue(row, self.snapshot, credits.get(row["id"])) for row in found]
            if issues and profile[0]["has_barcode"]:
                _catalog_barcodes(
                    db, identifier, issues, has_no_barcode_flag=profile[0]["has_no_barcode_flag"]
                )
            return MetadataFetch(
                status=SourceStatus.OK,
                data=MetadataPage(
                    results=issues,
                    total=total,
                    next_page=page + 1 if more and page < MAX_PAGE else None,
                    truncated=more and page == MAX_PAGE,
                ),
            )

        return await self._read(read)

    async def issue(
        self, external_id: str, *, validator: str | None = None, include_contents: bool = False
    ) -> MetadataFetch[ProviderIssueRead]:
        identifier = int(source_id(SOURCE, MetadataEntityKind.ISSUE, external_id))

        def read(db: sqlite3.Connection) -> ProviderIssueRead | None:
            columns = {r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")}
            query = with_publication_date(issue_query(), "publication_date" in columns)
            for name, limit in (
                ("rating", 128),
                ("indicia_frequency", 255),
                ("variant_name", 120),
                ("price", 512),
                ("isbn", 40),
                ("barcode", 40),
            ):
                if name not in columns:
                    continue
                value = literal_column(f"gcd_issue.{name}", type_=String())
                query = query.add_columns(case((func.length(value) <= limit, value)).label(name))
            if "indicia_publisher_id" in columns:
                query = query.add_columns(
                    literal_column("gcd_issue.indicia_publisher_id").label("indicia_publisher_id")
                )
            for flag in (
                "no_isbn",
                "no_barcode",
                "page_count_uncertain",
                "on_sale_date_uncertain",
                "indicia_pub_not_printed",
                "no_indicia_frequency",
                "no_brand",
            ):
                if flag in columns:
                    query = query.add_columns(
                        (literal_column(f"gcd_issue.{flag}") != 0).label(flag)
                    )
            found = rows(
                db,
                query.join(SERIES, SERIES.c.id == ISSUE.c.series_id).where(
                    ISSUE.c.id == identifier, PUBLIC
                ),
            )
            if not found:
                return None
            credits = read_credits(db, [identifier])
            profile = _issue(found[0], self.snapshot, credits.get(identifier), detail=True)
            row = dict(found[0])
            profile.alternate_covers = _variants(db, identifier, row["series_id"], columns)
            load_local_cast(db, identifier, profile)
            local_publication_details(db, profile, row)
            if include_contents:
                ids = [
                    identifier,
                    *(int(c.external_id) for c in profile.alternate_covers if c.external_id),
                ]
                profile.front_credits = {str(k): v for k, v in read_front_credits(db, ids).items()}
                profile.indexed_contents = read_contents(db, identifier)
                profile.creator_credits = read_creator_credits(
                    db, identifier, profile.indexed_contents
                )
            return profile

        result = await self._read(read)
        return MetadataFetch(
            status=SourceStatus.OK if result else SourceStatus.NOT_FOUND,
            data=result,
        )
