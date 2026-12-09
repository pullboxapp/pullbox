"""Explicit, file-bound coverage review for an unnumbered GetComics one-shot."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import ValidationError
from sqlalchemy import func, or_, select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.partial_issue import is_story_extract
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import IssueCatalogState, Series
from pullbox.providers.direct.contract import DirectArtifactRoute
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_discovery import MetadataSourceError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
    from pullbox.providers.direct.contract import DirectArtifact


def _title_key(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(re.sub(r"[:\u2013\u2014-]", " ", normalized).split())


def artifact_fingerprint(artifact: DirectArtifact) -> str:
    # Do not bind ephemeral signed URLs or header values to a review.
    info = artifact.model_dump(exclude={"mirrors", "magnet_uri"})
    info["mirrors"] = sorted(
        ((m.host_kind, m.mirror_id, m.size_bytes, m.checksum) for m in artifact.mirrors), key=repr
    )
    return hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="direct-one-shot-review-v1")


@dataclass(frozen=True, slots=True)
class OneShotFile:
    label: str
    size: int | None
    fingerprint: str


def review_file(artifacts: Sequence[DirectArtifact]) -> OneShotFile | None:
    if len(artifacts) != 1:
        return None
    artifact = artifacts[0]
    if (
        artifact.route != DirectArtifactRoute.DIRECT_ARTIFACT
        or artifact.limitations
        or artifact.coverage.issue_numbers
        or artifact.coverage.issue_ids
        or artifact.coverage.volume
        or not artifact.coverage.description
        or is_story_extract(artifact.coverage.description)
    ):
        return None
    return OneShotFile(
        artifact.coverage.description, artifact.size_bytes, artifact_fingerprint(artifact)
    )


@dataclass(frozen=True, slots=True)
class OneShotReview:
    title: str
    year: int
    gcd_series_id: str
    artifact_label: str
    size_bytes: int | None
    token: str
    evidence: str

    def accepts(self, token: str) -> bool:
        try:
            return len(token) <= 1024 and _signer().loads(token, max_age=900) == self.evidence
        except BadSignature:
            return False


async def preview_one_shot(
    session: AsyncSession,
    attempt: DirectAcquisitionAttempt,
    pending_id: int,
    file: OneShotFile,
) -> OneShotReview | None:
    if (
        attempt.provider_identity != "pullbox.getcomics"
        or attempt.replace_existing_file
        or attempt.requested_coverage.get("issue_numbers") != ["1"]
        or attempt.requested_coverage.get("issue_type") not in {"issue", "one_shot"}
        or attempt.requested_coverage.get("volume")
    ):
        return None
    issue = await session.get(Issue, attempt.issue_id)
    if (
        not issue
        or issue.status in {IssueStatus.OWNED, IssueStatus.DOWNLOADING}
        or issue.issue_type not in {IssueType.ISSUE, IssueType.ONE_SHOT}
        or issue.issue_number != 1
        or issue.issue_number_text not in {None, "1"}
    ):
        return None
    series = await session.get(Series, issue.series_id)
    if (
        not series
        or not series.year_start
        or series.issue_count != 1
        or series.issue_catalog_state != IssueCatalogState.COMPLETE
    ):
        return None
    title = _title_key(series.title)
    snapshot = attempt.candidate_snapshot
    parsed = snapshot.get("parsed")
    display_key = f"{title} ({series.year_start})"
    if (
        not title
        or not isinstance(parsed, dict)
        or parsed.get("year") != series.year_start
        or parsed.get("issue_numbers") != []
        or parsed.get("volume")
        or _title_key(str(parsed.get("series_title") or "")) != title
        or _title_key(str(snapshot.get("display_title") or "")) != display_key
        or ("raw_title" in snapshot and _title_key(str(snapshot["raw_title"])) != display_key)
        or _title_key(file.label) != title
    ):
        return None
    link = await session.scalar(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id == series.id,
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.GCD,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if not link or not await session.scalar(
        select(MetadataSourceConfig.enabled).where(MetadataSourceConfig.source == "gcd_local")
    ):
        return None
    if await session.scalar(
        select(func.count(Issue.id)).where(Issue.series_id == series.id)
    ) != 1 or await session.scalar(
        select(LibraryFile.id).where(LibraryFile.issue_id == issue.id).limit(1)
    ):
        return None
    try:
        catalog = await active_snapshot(session)
        if not catalog:
            return None
        verified = await GcdLocalSource(catalog).one_shot_issue(link.external_id, series.year_start)
    except (MetadataSourceError, ValidationError):
        return None
    if not verified or verified[1].strip().casefold() not in {"1", "[nn]"}:
        return None
    issue_links = await session.scalars(
        select(IssueExternalIdentity).where(
            IssueExternalIdentity.identity_namespace == IdentityNamespace.GCD,
            or_(
                IssueExternalIdentity.issue_id == issue.id,
                IssueExternalIdentity.external_id == verified[0],
            ),
        )
    )
    if any(
        identity.issue_id != issue.id
        or identity.external_id != verified[0]
        or identity.verification_state != IdentityVerificationState.VERIFIED
        for identity in issue_links
    ):
        return None
    binding = [
        pending_id,
        attempt.id,
        attempt.provider_config_id,
        attempt.provider_candidate_id,
        issue.id,
        series.id,
        title,
        series.year_start,
        link.external_id,
        link.revision,
        verified[0],
        catalog.sha256,
        file.fingerprint,
    ]
    evidence = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
    return OneShotReview(
        series.title,
        series.year_start,
        link.external_id,
        file.label,
        file.size,
        _signer().dumps(evidence),
        evidence,
    )
