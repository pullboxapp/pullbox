"""Explicit, file-bound coverage review for a single unnumbered GetComics publication."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.edition_evidence import title_key as _title_key
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.partial_issue import is_story_extract
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.series import IssueCatalogState, Series
from pullbox.providers.direct.contract import DirectArtifactRoute
from pullbox.services.one_shot_catalogs import EditionProof, one_shot_catalogs

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
    from pullbox.providers.direct.contract import DirectArtifact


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
    format: str | None = None
    edition: str | None = None


@dataclass(frozen=True, slots=True)
class SeriesLinkOffer:
    series_id: int
    token: str
    sources: tuple[MetadataSource, ...]
    edition_query: str = ""

    @property
    def label(self) -> str:
        if len({s.identity_namespace for s in self.sources}) > 1:
            return "Link series"
        return (
            "Link Metron series"
            if self.sources == (MetadataSource.METRON_API,)
            else "Link GCD series"
        )


def _link_signer() -> URLSafeTimedSerializer:
    # This token can resume a preview, never confirm a download.
    return URLSafeTimedSerializer(get_application_secret(), salt="one-shot-link-return-v1")


def _return_binding(
    attempt: DirectAcquisitionAttempt, pending_id: int, series_id: int
) -> list[object]:
    return [
        pending_id,
        attempt.id,
        attempt.issue_id,
        series_id,
        attempt.provider_config_id,
        attempt.provider_candidate_id,
        attempt.progress_revision,
    ]


def returned_file(
    token: str, attempt: DirectAcquisitionAttempt, pending_id: int, series_id: int
) -> OneShotFile | None:
    if not token or len(token) > 8192:
        return None
    try:
        binding, file = _link_signer().loads(token, max_age=900)
    except BadSignature:
        return None
    if binding != _return_binding(attempt, pending_id, series_id):
        return None
    return OneShotFile(**file)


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
        artifact.coverage.description,
        artifact.size_bytes,
        artifact_fingerprint(artifact),
        artifact.format,
        artifact.edition,
    )


@dataclass(frozen=True, slots=True)
class OneShotReview:
    title: str
    year: int
    provider_series_id: str
    artifact_label: str
    size_bytes: int | None
    token: str
    evidence: str
    source: MetadataSource
    publication_kind: str = "one-shot"
    issue_external_id: str | None = None
    isbn: str | None = None

    @property
    def provider_label(self) -> str:
        return {
            MetadataSource.METRON_API: "Metron",
            MetadataSource.GCD_LOCAL: "GCD Local",
            MetadataSource.GCD_API_V2: "GCD API",
        }[self.source]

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
    offer = await assess_one_shot(session, attempt, pending_id, file, offer_link=False)
    return offer if isinstance(offer, OneShotReview) else None


async def assess_one_shot(
    session: AsyncSession,
    attempt: DirectAcquisitionAttempt,
    pending_id: int,
    file: OneShotFile,
    *,
    offer_link: bool,
) -> OneShotReview | SeriesLinkOffer | None:
    coverage = attempt.requested_coverage
    requested_type = coverage.get("issue_type")
    if not isinstance(requested_type, str):
        return None
    collection_binding = {"tpb": "trade paperback", "hc": "hardcover"}.get(requested_type)
    if (
        attempt.provider_identity != "pullbox.getcomics"
        or attempt.replace_existing_file
        or coverage.get("issue_numbers") != ["1"]
        or (
            not collection_binding
            and (requested_type not in {"issue", "one_shot"} or coverage.get("volume"))
        )
        or (collection_binding and coverage.get("volume") != "1")
    ):
        return None
    issue = await session.get(Issue, attempt.issue_id)
    if (
        not issue
        or issue.status in {IssueStatus.OWNED, IssueStatus.DOWNLOADING}
        or (
            issue.issue_type.value != requested_type
            if collection_binding
            else issue.issue_type not in {IssueType.ISSUE, IssueType.ONE_SHOT}
        )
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
    if not isinstance(parsed, dict):
        return None
    if collection_binding:
        # The verified edition title can differ from the library display name. Before linking,
        # compare the sole file label with the dated release, never a fuzzy title score.
        title = _title_key(str(parsed.get("series_title") or ""))
        formats = (None, "", requested_type, collection_binding)
        if (
            file.format not in (*formats, "cbz", "cbr", "zip", "rar")
            or parsed.get("format") not in formats
            or file.edition
            or parsed.get("edition")
        ):
            return None
    display_key = f"{title} ({series.year_start})"
    if (
        not title
        or parsed.get("year") != series.year_start
        or parsed.get("issue_numbers") != []
        or parsed.get("volume")
        or _title_key(str(parsed.get("series_title") or "")) != title
        or _title_key(str(snapshot.get("display_title") or "")) != display_key
        or ("raw_title" in snapshot and _title_key(str(snapshot["raw_title"])) != display_key)
        or _title_key(file.label) not in ({title, display_key} if collection_binding else {title})
    ):
        return None
    if await session.scalar(
        select(func.count(Issue.id)).where(Issue.series_id == series.id)
    ) != 1 or await session.scalar(
        select(LibraryFile.id).where(LibraryFile.issue_id == issue.id).limit(1)
    ):
        return None
    proofs, sources = await one_shot_catalogs(
        session,
        series,
        issue,
        series.year_start,
        offer_link=offer_link,
        collection_binding=collection_binding,
        title=title,
    )
    if not proofs:
        if not sources:
            return None
        binding = _return_binding(attempt, pending_id, series.id)
        return SeriesLinkOffer(
            series.id,
            _link_signer().dumps([binding, asdict(file)]),
            sources,
            str(parsed["series_title"]) if collection_binding else "",
        )
    proof = proofs[0]
    if collection_binding and (
        not isinstance(proof, EditionProof) or _title_key(proof.title) != title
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
        [asdict(item) for item in proofs],
        file.fingerprint,
    ]
    if collection_binding:
        binding.extend(["collected edition", collection_binding])
    evidence = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
    return OneShotReview(
        proof.title if isinstance(proof, EditionProof) else series.title,
        series.year_start,
        proof.series_id,
        file.label,
        file.size,
        _signer().dumps(evidence),
        evidence,
        proof.source,
        "collected edition" if collection_binding else "one-shot",
        proof.issue_id,
        proof.isbn if isinstance(proof, EditionProof) else None,
    )
