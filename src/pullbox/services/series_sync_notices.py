"""Recheck actionable warnings against saved identities, without any provider requests."""

import json
import re
from datetime import UTC, datetime

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.series_metadata_links import ProviderMatch, SeriesSyncStatus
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
from pullbox.services.metadata_identity_review import unlinked_issue_ids
from pullbox.services.metadata_read_cache import cached_issue_details
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.series_metadata_links import SOURCE_LABELS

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
    state.notices.remove(notice)
    if reviews:
        state.matches.extend(
            ProviderMatch(issue_id=iid, number=n, source="locg", external_id=eid)
            for iid, n, eid in reviews
        )
        return
    # The oldest LOCG messages had only numbers. Keep their cache evidence requirement.
    numbers = re.findall(r"#([^,() ]+)", notice)
    if not numbers or notice != review_notice(numbers):
        state.notices.append(_RECHECK_MATCHES)
        return
    ids = {
        eid: n for _, n, eid in await db.execute(_links(sid, "locg", parent)) if n and n in numbers
    }
    dates = await peek_dates(db, int(parent), ids, datetime.now(UTC))
    confirmed = {ids[eid] for eid in dates}
    for number, iid in (await _numbers(db, sid)).items():
        if number in numbers and number not in confirmed:
            state.matches.append(ProviderMatch(issue_id=iid, number=number, source="locg"))


_RECHECK_MATCHES = (
    "An earlier refresh did not save every provider match. "
    "Choose Refresh metadata to check the remaining issues."
)
_OLD_MATCH = re.compile(
    r"Issue #(.+?) was not linked to (.+?) issue ID ([0-9]+)\. No shared issue ID was available\..*"
)
_OLD_MORE = re.compile(r"([0-9]+) more provider matches could not be verified\.")


async def _numbers(db: AsyncSession, sid: int) -> dict[str, int]:
    rows = await db.execute(
        select(Issue.issue_number_text, Issue.issue_number, Issue.id).where(Issue.series_id == sid)
    )
    result: dict[str, int] = {}
    for text, numeric, iid in rows:
        number = text or format_issue_number(numeric)
        if number in result:
            return {}
        result[number] = iid
    return result


async def _local_gcd_numbers(db: AsyncSession, parent: str) -> dict[str, str]:
    """Recover old samples from one complete, validated local page. Never go online."""
    runtime = await load_source_runtime(
        db, gcd_api_enabled=False, sources=frozenset({MetadataSource.GCD_LOCAL})
    )
    if not runtime or not runtime[0].gcd_snapshot:
        return {}
    try:
        result = await GcdLocalSource(runtime[0].gcd_snapshot).issues(parent)
        page = result.data
        if not page or page.truncated or page.next_page or len(page.results) != page.total:
            return {}
        numbers = {
            normalize_issue_number_text(row.issue_number_text): row.external_id
            for row in page.results
            if row.series_external_id == parent
        }
    except (MetadataSourceError, ValueError):
        return {}
    return numbers if len(numbers) == len(set(numbers.values())) == page.total else {}


async def _old_matches(
    db: AsyncSession,
    sid: int,
    parents: dict[str, str],
    state: SeriesSyncStatus,
    linked: dict[tuple[int, str], str],
) -> None:
    examples = [m for text in state.notices if (m := _OLD_MATCH.fullmatch(text))]
    more = next((m for text in state.notices if (m := _OLD_MORE.fullmatch(text))), None)
    if not examples and not more:
        return
    numbers = await _numbers(db, sid)
    sources = {label: source for source, label in SOURCE_LABELS.items()}
    sample = {}
    for match in examples:
        number, label, eid = match.groups()
        source = sources.get(label)
        if not source:
            continue
        state.notices.remove(match[0])
        if number not in numbers:
            if _RECHECK_MATCHES not in state.notices:
                state.notices.append(_RECHECK_MATCHES)
            continue
        state.matches.append(
            ProviderMatch(issue_id=numbers[number], number=number, source=source, external_id=eid)
        )
        if source is MetadataSource.GCD_LOCAL:
            sample[number] = eid
    if not more:
        return
    state.notices.remove(more[0])
    if sample and "gcd" in parents and examples[-1][2] == "GCD Local":
        catalog = await _local_gcd_numbers(db, parents["gcd"])
        if catalog.keys() == numbers.keys() and sample.items() <= catalog.items():
            missing = [
                ProviderMatch(
                    issue_id=numbers[n], number=n, source=MetadataSource.GCD_LOCAL, external_id=eid
                )
                for n, eid in catalog.items()
                if n not in sample and linked.get((numbers[n], "gcd")) != eid
            ]
            if len(missing) <= int(more[1]):
                state.matches.extend(missing)
                return
    if _RECHECK_MATCHES not in state.notices:
        state.notices.append(_RECHECK_MATCHES)


async def _matches(
    db: AsyncSession, sid: int, parents: dict[str, str], state: SeriesSyncStatus
) -> None:
    if not (
        state.matches
        or any(_OLD_MATCH.fullmatch(n) or _OLD_MORE.fullmatch(n) for n in state.notices)
        or any(f.code == "no_link" for f in state.failures)
    ):
        return
    active: dict[str, str] = {
        ns: eid
        for ns, eid in await db.execute(
            select(Parent.identity_namespace, Parent.external_id).where(
                Parent.series_id == sid, Parent.verification_state == _VERIFIED
            )
        )
        if parents.get(ns) == eid
    }
    rows = await db.execute(
        select(
            Issue.id,
            Issue.issue_number_text,
            Issue.issue_number,
            Link.identity_namespace,
            Link.external_id,
        )
        .outerjoin(Link, (Link.issue_id == Issue.id) & (Link.verification_state == _VERIFIED))
        .where(Issue.series_id == sid)
    )
    numbers = {}
    linked: dict[tuple[int, str], str] = {}
    for iid, number, numeric, namespace, eid in rows:
        numbers[iid] = number or format_issue_number(numeric)
        if namespace in active:
            linked[iid, namespace] = eid
    await _old_matches(db, sid, active, state, linked)
    removed = await unlinked_issue_ids(db, sid)
    remaining: dict[tuple[int, str, str | None], ProviderMatch] = {}
    for item in state.matches:
        iid, ns = item.issue_id, item.namespace
        if ns not in active or numbers.get(iid) != item.number:
            continue
        if any(
            r.namespace == ns and r.external_id == item.external_id for r in removed.get(iid, ())
        ):
            continue
        item.parent_id = active[ns]
        item.linked_id = linked.get((iid, ns))
        if item.external_id and item.linked_id == item.external_id:
            continue
        # Local and API are two transports for the same provider identity.
        remaining.setdefault((iid, ns, item.external_id), item)
    state.matches = list(remaining.values())
    if any(f.code == "no_link" for f in state.failures):
        pending = {(m.issue_id, m.namespace) for m in state.matches}
        available = set(linked) | pending
        covered = {iid for iid, _ in available}
        state.failures = [
            f
            for f in state.failures
            if f.code != "no_link"
            or not (
                (f.provider == "LOCG" and (f.issue_id, "locg") in available)
                or (f.provider == "Pullbox" and f.issue_id in covered)
            )
        ]
        issues = {f.issue_id: f.number for f in state.failures}
        state.review = len(issues)
        state.examples = list(issues.values())[:5]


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
    await _matches(db, sid, parents, state)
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
