"""Recheck actionable warnings against saved identities, without any provider requests."""

import json
import re
from datetime import UTC, datetime

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.series_metadata_links import SeriesSyncStatus
from pullbox.services.gcd_unnumbered import edition_date_warning
from pullbox.services.locg_cache import peek_dates
from pullbox.services.locg_catalog_refresh import (
    NEEDS_STANDALONE_ISSUE,
    PendingMatch,
    review_notice,
    standalone_format,
)
from pullbox.services.locg_editions import collected_series
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_read_cache import cached_issue_details
from pullbox.services.metadata_sources import load_source_runtime

_VERIFIED = IdentityVerificationState.VERIFIED
_API = MetadataSource.GCD_API_V2


def _links(sid: int, namespace: str, parent: str) -> Select[int, str | None, str]:
    return (
        select(Issue.id, Issue.issue_number_text, Link.external_id)
        .join(Link, Link.issue_id == Issue.id)
        .join(Parent, Parent.series_id == Issue.series_id)
        .where(
            Issue.series_id == sid,
            Parent.identity_namespace == namespace,
            Parent.external_id == parent,
            Parent.verification_state == _VERIFIED,
            Link.identity_namespace == namespace,
            Link.verification_state == _VERIFIED,
        )
    )


async def _standalone_linked(db: AsyncSession, sid: int, parent: str) -> bool:
    # Count unlinked siblings too. A single verified link is not necessarily a sole issue.
    sibling = aliased(Issue)
    siblings = select(sibling.id).where(sibling.series_id == sid, sibling.id != Issue.id)
    statement = (
        _links(sid, "locg", parent)
        .join(Series, Series.id == Issue.series_id)
        .add_columns(Series.series_type, Issue.issue_type, Link.evidence_locator)
        .where(~siblings.exists())
    )
    row = (await db.execute(statement)).one_or_none()
    if not row or not standalone_format(row.series_type, row.issue_type):
        return False
    # Use the saved confirmation, not a catalog page that can expire before this run.
    try:
        evidence = json.loads(row.evidence_locator or "{}")
    except ValueError:
        return False
    return (
        isinstance(evidence, dict)
        and evidence.get("local_id") == row.id
        and evidence.get("identity")
        == {"namespace": "locg", "entity_kind": "issue", "external_id": row.external_id}
        and evidence.get("parent_identity")
        == {"namespace": "locg", "entity_kind": "series", "external_id": parent}
    )


async def _locg(
    db: AsyncSession, sid: int, parent: str, state: SeriesSyncStatus, reviews: list[PendingMatch]
) -> None:
    if not parent.isdecimal():
        return
    if NEEDS_STANDALONE_ISSUE in state.notices:
        catalog = (
            await db.execute(
                select(Series.series_type, func.count(Issue.id))
                .join(Issue, Issue.series_id == Series.id)
                .join(Parent, Parent.series_id == Series.id)
                .where(
                    Series.id == sid,
                    Parent.identity_namespace == "locg",
                    Parent.external_id == parent,
                    Parent.verification_state == _VERIFIED,
                )
                .group_by(Series.series_type)
            )
        ).one_or_none()
        if catalog and collected_series(*catalog):
            state.notices.remove(NEEDS_STANDALONE_ISSUE)
            linked_count = await db.scalar(
                select(func.count()).select_from(_links(sid, "locg", parent).subquery())
            )
            if linked_count != catalog[1]:
                state.notices.append(
                    "LOCG: Choose Refresh metadata to check the volumes in this collection."
                )
        elif await _standalone_linked(db, sid, parent):
            state.notices.remove(NEEDS_STANDALONE_ISSUE)
    notice = next(
        (n for n in state.notices if n.startswith("LOCG: ") and " unconfirmed (" in n), None
    )
    if not notice:
        return
    numbers = [n for _, n, _ in reviews]
    if not reviews:
        # Old runs saved up to five examples, without IDs. Never infer a match
        # from a truncated notice, a missing catalog, or a number alone.
        numbers = re.findall(r"#([^,() ]+)", notice)
    if not numbers or notice != review_notice(numbers):
        return
    current = await db.execute(
        _links(sid, "locg", parent).where(Issue.issue_number_text.in_(numbers))
    )
    linked = {(iid, number, eid) for iid, number, eid in current if number}
    if reviews:
        reviews[:] = [entry for entry in reviews if entry not in linked]
        remaining = [n for _, n, _ in reviews]
    else:
        ids = {eid: n for _, n, eid in linked}
        dates = await peek_dates(db, int(parent), ids, datetime.now(UTC))
        confirmed = {ids[eid] for eid in dates}
        remaining = [n for n in numbers if n not in confirmed]
    if remaining:
        state.notices[state.notices.index(notice)] = review_notice(remaining)
    else:
        state.notices.remove(notice)


_EDITION = re.compile(
    r"^(GCD (?:API|Local) (?:lists )?issue ID (\d+)(?: as unnumbered \[nn\])?\. )"
)
_LEGACY_CATALOG = (
    "The provider issue catalog changed or disagrees with this series. "
    "Review the issue match before retrying."
)
_RECHECK_CATALOG = (
    "An earlier refresh could not verify the issue catalog. "
    "Choose Refresh metadata to check the current provider links."
)


async def _edition_notices(
    db: AsyncSession, sid: int, parent: str, state: SeriesSyncStatus
) -> None:
    # Only unlinked-edition guidance is resolved by a link. A catalog or
    # printing error about an already-linked issue still needs attention.
    notices = [
        (notice, match)
        for notice in state.notices
        if (match := _EDITION.match(notice)) and "Open #1 and choose Link provider" in notice
    ]
    legacy = _LEGACY_CATALOG in state.notices
    if not notices and not legacy:
        return
    books = (
        await db.execute(
            select(Series.year_start, Issue.issue_number_text, Issue.store_date)
            .join(Issue, Issue.series_id == Series.id)
            .join(Parent, Parent.series_id == Series.id)
            .where(
                Series.id == sid,
                Parent.identity_namespace == "gcd",
                Parent.external_id == parent,
                Parent.verification_state == _VERIFIED,
            )
            .limit(2)
        )
    ).all()
    if not books:
        for notice, _ in notices:
            state.notices.remove(notice)
        return
    if len(books) != 1 or books[0].issue_number_text != "1":
        return
    linked = (await db.execute(_links(sid, "gcd", parent))).one_or_none()
    outdated = []
    for notice, match in notices:
        if linked:
            if linked.external_id == match[2]:
                state.notices.remove(notice)
        elif "no verified GCD issue link" in notice or "publication year is missing" in notice:
            outdated.append((notice, match))
    if not outdated and not legacy:
        return
    # An old generic warning names neither provider nor issue. Only describe a
    # current conflict proven by the linked singleton in the enabled local dump.
    runtime = await load_source_runtime(
        db, gcd_api_enabled=False, sources=frozenset({MetadataSource.GCD_LOCAL})
    )
    if not runtime or not runtime[0].gcd_snapshot:
        return
    try:
        edition = await GcdLocalSource(runtime[0].gcd_snapshot).standalone_edition(
            parent, review_base=True
        )
    except MetadataSourceError:
        return
    if not edition:
        return
    series, issue = edition
    warning = edition_date_warning(
        books[0].year_start, books[0].store_date, series.year_start, issue
    )
    if not warning:
        return
    for notice, match in outdated:
        if issue.external_id == match[2]:
            state.notices[state.notices.index(notice)] = match[1] + warning
    if legacy:
        if linked is None:
            message = f"GCD Local lists issue ID {issue.external_id} as unnumbered [nn]. {warning}"
            state.notices[state.notices.index(_LEGACY_CATALOG)] = message
        elif linked.external_id == issue.external_id:
            state.notices.remove(_LEGACY_CATALOG)


async def reconcile_notices(
    db: AsyncSession,
    sid: int,
    parents: dict[str, str],
    state: SeriesSyncStatus,
    reviews: list[PendingMatch],
) -> None:
    if "locg" in parents:
        await _locg(db, sid, parents["locg"], state, reviews)
    if "gcd" in parents:
        await _edition_notices(db, sid, parents["gcd"], state)
    if _LEGACY_CATALOG in state.notices:
        state.notices[state.notices.index(_LEGACY_CATALOG)] = _RECHECK_CATALOG
    # Older runs treated a missing local row as a bad link even after the API
    # returned the verified issue. Require a current, exact cached response.
    stale = {
        f.issue_id: f.number
        for f in state.failures
        if f.provider == "GCD Local" and f.code == "not_found"
    }
    if not stale or "gcd" not in parents:
        return
    revision = await db.scalar(
        select(MetadataSourceConfig.revision).where(
            MetadataSourceConfig.source == _API, MetadataSourceConfig.enabled.is_(True)
        )
    )
    if revision is None:
        return
    rows = await db.execute(_links(sid, "gcd", parents["gcd"]).where(Issue.id.in_(stale)))
    ids = {eid: iid for iid, n, eid in rows if n == stale[iid]}
    resolved = set()
    async for item in cached_issue_details(db, _API, revision, set(ids)):
        if item.series_external_id != parents["gcd"]:
            continue
        iid = ids[item.external_id]
        try:
            if normalize_issue_number_text(item.issue_number_text) == stale[iid]:
                resolved.add(iid)
        except ValueError:
            continue
    if resolved:
        state.failures = [
            f
            for f in state.failures
            if not (f.issue_id in resolved and f.provider == "GCD Local" and f.code == "not_found")
        ]
        remaining = {f.issue_id: f.number for f in state.failures}
        state.review = len(remaining)
        state.examples = list(remaining.values())[:5]
