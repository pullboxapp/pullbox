"""Read-only issue state for releases under an explicitly confirmed series."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import and_, case, desc, literal, or_, select, tuple_, union_all

from pullbox.core.issue_numbers import normalize_issue_number_text, parse_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    positive_id,
    release_base_id,
    release_series_id,
)
from pullbox.services.whats_new_editions import edition_of, primary_id
from pullbox.services.whats_new_library_matches import LibrarySeriesBadge

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


class ReleaseIssueStatus(StrEnum):
    OWNED = "owned"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    PAUSED = "paused"
    MISSING = "missing"
    SKIPPED = "skipped"
    NEEDS_REVIEW = "needs_review"
    UNRESOLVED = "unresolved"
    EDITION = "edition"
    PRINTING = "printing"
    VARIANT = "variant"


@dataclass(frozen=True)
class ReleaseIssueState:
    state: ReleaseIssueStatus
    issue_id: int | None = None
    inferred_series: LibrarySeriesBadge | None = None

    @property
    def label(self) -> str:
        return {
            ReleaseIssueStatus.EDITION: "Different edition",
            ReleaseIssueStatus.PRINTING: "Additional printing",
            ReleaseIssueStatus.VARIANT: "Variant release",
            ReleaseIssueStatus.OWNED: "Issue owned",
            ReleaseIssueStatus.NEEDS_REVIEW: "Needs review",
            ReleaseIssueStatus.UNRESOLVED: "Issue not linked",
        }.get(self.state, self.state.value.capitalize())


_PROVIDERS = {
    "comicvine_issue_id": IdentityNamespace.COMICVINE,
    "metron_issue_id": IdentityNamespace.METRON,
    "gcd_issue_id": IdentityNamespace.GCD,
}
_DOWNLOAD_STATES = {
    DownloadState.QUEUED: ReleaseIssueStatus.QUEUED,
    DownloadState.SENT: ReleaseIssueStatus.QUEUED,
    DownloadState.RETRY_PENDING: ReleaseIssueStatus.QUEUED,
    DownloadState.DOWNLOADING: ReleaseIssueStatus.DOWNLOADING,
    DownloadState.PAUSED: ReleaseIssueStatus.PAUSED,
    DownloadState.FINALIZING: ReleaseIssueStatus.PROCESSING,
    DownloadState.POST_PROCESSING: ReleaseIssueStatus.PROCESSING,
    DownloadState.COMPLETED: ReleaseIssueStatus.PROCESSING,
}
_DIRECT_STATES = {
    DirectAcquisitionState.RESOLVING: ReleaseIssueStatus.QUEUED,
    DirectAcquisitionState.PLANNED: ReleaseIssueStatus.QUEUED,
    DirectAcquisitionState.QUEUED: ReleaseIssueStatus.QUEUED,
    DirectAcquisitionState.DOWNLOADING: ReleaseIssueStatus.DOWNLOADING,
    DirectAcquisitionState.VALIDATING: ReleaseIssueStatus.PROCESSING,
    DirectAcquisitionState.POST_PROCESSING: ReleaseIssueStatus.PROCESSING,
    DirectAcquisitionState.RETRY_PENDING: ReleaseIssueStatus.QUEUED,
    DirectAcquisitionState.PAUSED: ReleaseIssueStatus.PAUSED,
    DirectAcquisitionState.INTERVENTION: ReleaseIssueStatus.NEEDS_REVIEW,
}


def _sources(release: Mapping[str, object]) -> list[Mapping[str, object]]:
    group = release.get("_discovery_releases")
    if isinstance(group, list):
        return list(group) if group and all(isinstance(source, dict) for source in group) else []
    return [release]


def _number(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize_issue_number_text(value)
    except ValueError:
        return None


def _date(value: object) -> date | None:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _refs(release: Mapping[str, object]) -> dict[IdentityNamespace, str | None]:
    return {
        namespace: _provider_id(release[field])
        for field, namespace in _PROVIDERS.items()
        if release.get(field) is not None
    }


def _provider_id(value: object) -> str | None:
    return str(value) if type(value) is int and 0 < value < 2**63 else None


def _base(source: Mapping[str, object]) -> str | None:
    return release_base_id(source.get("locg_url"), source.get("locg_issue_id"))


def ambiguous_primary_ids(sources: Sequence[dict[str, object]]) -> set[str]:
    """Find competing primaries before filtering or paging can hide one."""
    by_release: dict[tuple[str, str, date], set[str]] = defaultdict(set)
    for source in sources:
        base = primary_id(source)
        if not base:
            continue
        number = _number(source.get("issue_number"))
        day = _date(source.get("store_date"))
        try:
            parent = release_series_id(source)
        except WhatsNewSelectionError:
            continue
        if parent and number and day and (edition := edition_of(source)) and not edition.printing:
            by_release[parent, number, day].add(base)
    return {base for bases in by_release.values() if len(bases) > 1 for base in bases}


@dataclass(frozen=True)
class _IssueIndex:
    claims: Mapping[tuple[IdentityNamespace, str], IssueExternalIdentity]
    disputed: set[int]
    issues: Mapping[int, Issue]
    by_number: Mapping[tuple[int, str], list[Issue]]
    by_cv_id: Mapping[int, Issue]
    locg_by_issue: Mapping[int, str]


async def local_release_issues(
    session: AsyncSession,
    releases: Sequence[Mapping[str, object]],
    owners: Mapping[str, Series],
) -> list[ReleaseIssueState | None]:
    """Resolve visible rows in three SELECTs, without provider/file I/O or persistence.

    Number/date is discovery evidence only under a confirmed LOCG series. An
    explicit unknown, disputed or contradictory cross-ID never falls back to it.
    """
    if not releases:
        return [None for _ in releases]
    sources = [source for release in releases for source in _sources(release)]
    pairs: set[tuple[int, str]] = set()
    for source in sources:
        try:
            identity = release_series_id(dict(source))
        except WhatsNewSelectionError:
            continue
        owner = owners.get(identity or "")
        number = _number(source.get("issue_number"))
        if owner and number:
            pairs.add((owner.id, number))
    legacy_pairs = {
        (series_id, parse_issue_number_text(number)[0])
        for series_id, number in pairs
        if number == normalize_issue_number_text(parse_issue_number_text(number)[0])
    }
    requested = {
        (namespace, external_id)
        for source in sources
        for namespace, external_id in _refs(source).items()
        if external_id
    }
    requested.update(
        (IdentityNamespace.LOCG, base) for source in sources if (base := _base(source))
    )
    if not owners and not requested:
        return [None for _ in releases]
    legacy_cv_ids = {
        int(value) for namespace, value in requested if namespace is IdentityNamespace.COMICVINE
    }
    candidate = or_(
        tuple_(Issue.series_id, Issue.issue_number_text).in_(pairs),
        and_(
            Issue.issue_number_text.is_(None),
            tuple_(Issue.series_id, Issue.issue_number).in_(legacy_pairs),
        ),
        Issue.comicvine_id.in_(legacy_cv_ids),
    )
    # Read sibling claims too: a direct ID hit must not bypass a disputed link
    # just because a sparse feed omitted the parent or issue number.
    direct = select(IssueExternalIdentity.issue_id).where(
        tuple_(IssueExternalIdentity.identity_namespace, IssueExternalIdentity.external_id).in_(
            requested
        )
    )
    claims = list(
        (
            await session.scalars(
                select(IssueExternalIdentity)
                .execution_options(populate_existing=True)
                .where(
                    or_(
                        IssueExternalIdentity.issue_id.in_(select(Issue.id).where(candidate)),
                        IssueExternalIdentity.issue_id.in_(direct),
                    )
                )
            )
        ).all()
    )
    claimed = {(claim.identity_namespace, claim.external_id): claim for claim in claims}
    linked = {
        claim.issue_id: claim.external_id
        for claim in claims
        if claim.identity_namespace is IdentityNamespace.LOCG
    }
    disputed = {
        claim.issue_id
        for claim in claims
        if claim.verification_state is not IdentityVerificationState.VERIFIED
    }
    if not owners and not claims:
        return [None for _ in releases]
    has_file = (
        select(LibraryFile.id)
        .where(or_(LibraryFile.issue_id == Issue.id, LibraryFile.copy_issue_id == Issue.id))
        .exists()
    )
    pending = (
        select(PendingMatch.id)
        .where(PendingMatch.issue_id == Issue.id, PendingMatch.status == PendingMatchStatus.PENDING)
        .exists()
    )
    rows = (
        await session.execute(
            select(Issue, has_file, pending, Series.monitored, SeriesExternalIdentity.external_id)
            .join(Series, Series.id == Issue.series_id)
            .outerjoin(
                SeriesExternalIdentity,
                and_(
                    SeriesExternalIdentity.series_id == Series.id,
                    SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                    SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                ),
            )
            .execution_options(populate_existing=True)
            .where(or_(candidate, Issue.id.in_({claim.issue_id for claim in claims})))
        )
    ).all()
    issues = {issue.id: issue for issue, *_ in rows}
    files = {issue.id for issue, registered, *_ in rows if registered}
    pending_issues = {issue.id for issue, _, held, *_ in rows if held}
    parents = {
        issue.id: (external, LibrarySeriesBadge(issue.series_id, monitored))
        for issue, _, _, monitored, external in rows
        if external
    }
    by_number: dict[tuple[int, str], list[Issue]] = defaultdict(list)
    by_cv_id = {issue.comicvine_id: issue for issue in issues.values() if issue.comicvine_id}
    for issue in issues.values():
        by_number[(issue.series_id, issue.effective_issue_number_text)].append(issue)
    index = _IssueIndex(claimed, disputed, issues, by_number, by_cv_id, linked)
    downloads = (
        await session.execute(
            union_all(
                select(
                    DownloadHistory.issue_id,
                    case(
                        *[
                            (DownloadHistory.state == key, value.value)
                            for key, value in _DOWNLOAD_STATES.items()
                        ]
                    ).label("state"),
                    literal(0).label("priority"),
                    DownloadHistory.id.label("id"),
                ).where(
                    DownloadHistory.issue_id.in_(issues),
                    DownloadHistory.imported_at.is_(None),
                    DownloadHistory.state.in_(_DOWNLOAD_STATES),
                ),
                select(
                    DirectAcquisitionAttempt.issue_id,
                    case(
                        *[
                            (DirectAcquisitionAttempt.state == key, value.value)
                            for key, value in _DIRECT_STATES.items()
                        ]
                    ).label("state"),
                    literal(1).label("priority"),
                    DirectAcquisitionAttempt.id.label("id"),
                ).where(
                    DirectAcquisitionAttempt.issue_id.in_(issues),
                    DirectAcquisitionAttempt.state.in_(_DIRECT_STATES),
                ),
            ).order_by("priority", desc("id"))
        )
    ).all()
    active: dict[int, ReleaseIssueStatus] = {}
    for issue_id, state, _priority, _id in downloads:
        active.setdefault(issue_id, ReleaseIssueStatus(state))
    result: list[ReleaseIssueState | None] = []
    for release in releases:
        nested = release.get("series")
        identity = positive_id(nested.get("locg_series_id")) if isinstance(nested, dict) else None
        identity = identity or positive_id(release.get("locg_series_id"))
        owner = owners.get(identity or "")
        group = _sources(release)
        # Only an actual primary listing can explain date drift. Same-day covers
        # must point back to it; a separately released variant is not proof.
        edition = edition_of(release)
        primary = bool(edition and any(primary_id(source) == edition.base for source in group))
        # A later printing or variant-only drop is not an offer of the base issue.
        # Never infer its ownership or authorize Grab from the issue number/date.
        if edition and (edition.printing or not primary):
            kind = ReleaseIssueStatus.PRINTING if edition.printing else ReleaseIssueStatus.VARIANT
            result.append(ReleaseIssueState(kind) if owner else None)
            continue
        base_id = _base(release)
        anchor = claimed.get((IdentityNamespace.LOCG, base_id)) if base_id and primary else None
        if release.get("_ambiguous_primary") and not anchor and not any(_refs(s) for s in group):
            result.append(ReleaseIssueState(ReleaseIssueStatus.UNRESOLVED) if owner else None)
            continue
        inferred = None
        if owner is not None:
            series_id = owner.id
        elif not identity and anchor and anchor.issue_id in parents:
            identity, inferred = parents[anchor.issue_id]
            series_id = inferred.id
        else:
            result.append(None)
            continue
        group_date = _date(release.get("store_date"))
        resolved = [
            _resolve(source, series_id, identity, index, anchor, group_date) for source in group
        ]
        if not resolved or None in resolved or len(set(resolved)) != 1:
            separate_book = (
                edition
                and edition.binding
                and not anchor
                and not any(_refs(source) for source in group)
            )
            result.append(
                ReleaseIssueState(
                    ReleaseIssueStatus.EDITION if separate_book else ReleaseIssueStatus.UNRESOLVED
                )
            )
            continue
        issue_id = resolved[0]
        assert issue_id is not None
        issue = issues[issue_id]
        state = active.get(issue_id)
        if state is None:
            if issue_id in files:
                state = ReleaseIssueStatus.OWNED
            elif issue_id in pending_issues or issue.status in {
                IssueStatus.OWNED,
                IssueStatus.DOWNLOADING,
                IssueStatus.UNKNOWN,
            }:
                state = ReleaseIssueStatus.NEEDS_REVIEW
            else:
                state = (
                    ReleaseIssueStatus.SKIPPED
                    if issue.status is IssueStatus.SKIPPED
                    else ReleaseIssueStatus.MISSING
                )
        result.append(ReleaseIssueState(state, issue_id, inferred))
    return result


def _resolve(
    release: Mapping[str, object],
    series_id: int,
    locg_series_id: str | None,
    index: _IssueIndex,
    anchor: IssueExternalIdentity | None,
    group_date: date | None,
) -> int | None:
    nested = release.get("series")
    for value in (
        release.get("locg_series_id"),
        nested.get("locg_series_id") if isinstance(nested, dict) else None,
    ):
        if value is not None and not positive_id(value):
            return None
    try:
        parent = release_series_id(dict(release))
        if parent != locg_series_id and (parent is not None or anchor is None):
            return None
        if not positive_id(release.get("locg_issue_id")):
            return None
    except WhatsNewSelectionError:
        return None
    number = _number(release.get("issue_number"))
    if release.get("issue_number") not in (None, "") and not number:
        return None
    base = _base(release)
    base_claim = index.claims.get((IdentityNamespace.LOCG, base)) if base else None
    linked = index.locg_by_issue
    refs = _refs(release)
    if anchor:
        if base != anchor.external_id or _date(release.get("store_date")) != group_date:
            return None
        refs[IdentityNamespace.LOCG] = base
    if refs:
        matches = []
        for namespace, external_id in refs.items():
            claim = index.claims.get((namespace, external_id)) if external_id else None
            issue = index.issues.get(claim.issue_id) if claim else None
            if claim and claim.verification_state is not IdentityVerificationState.VERIFIED:
                return None
            if claim is None and namespace is IdentityNamespace.COMICVINE and external_id:
                issue = index.by_cv_id.get(int(external_id))
            if issue is None or issue.series_id != series_id or issue.id in index.disputed:
                return None
            if base_claim and base_claim.issue_id != issue.id:
                return None
            if issue.id in linked and linked[issue.id] != base:
                return None
            if namespace is IdentityNamespace.COMICVINE and issue.comicvine_id not in {
                None,
                int(external_id or "0"),
            }:
                return None
            if number and issue.effective_issue_number_text != number:
                return None
            matches.append(issue.id)
        return matches[0] if matches and len(set(matches)) == 1 else None
    observed = _date(release.get("store_date"))
    candidates = [
        issue
        for issue in index.by_number.get((series_id, number or ""), [])
        if observed
        and (issue.store_date or issue.release_date) == observed
        and issue.issue_type is IssueType.ISSUE
        and (issue.id not in linked or linked[issue.id] == base)
        and (not base_claim or base_claim.issue_id == issue.id)
        and issue.id not in index.disputed
    ]
    return candidates[0].id if len(candidates) == 1 else None
