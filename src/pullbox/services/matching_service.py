"""Link library files only after verifying local evidence and ownership."""

from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select

from pullbox.core.events import EventBus, FileMatched
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.issue_numbers import (
    issue_number_text_matches_numeric,
    normalize_issue_number_text,
)
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.naming import (
    detect_series_type,
    extract_base_series_title,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, MatchConfidence
from pullbox.models.matching_suggestion import MatchingSuggestion, SuggestionStatus
from pullbox.models.series import Series
from pullbox.services.library_match_identity import find_candidate
from pullbox.services.library_match_ownership import (
    InspectedFile,
    claim_file,
    inspect_file,
    release_file,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.release_parser import ParsedRelease
    from pullbox.core.source_metadata import SourceMetadata
    from pullbox.services.library_match_ownership import ReviewGuard

logger = structlog.get_logger(__name__)

_COMICVINE_URL_RE = re.compile(r"comicvine\.gamespot\.com/.*?/4\d+-(\d+)", re.IGNORECASE)


# ── Service ───────────────────────────────────────────────────────────


class MatchingService:
    """Matches library files to known series and issues.

    Args:
        event_bus: For emitting match-related events.
    """

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._name_matcher = NameMatcher()

    async def match_file(self, session: AsyncSession, library_file: LibraryFile) -> MatchConfidence:
        """Automatic matching cannot reassign a file or overrule contrary evidence."""
        if library_file.issue_id is not None or library_file.copy_issue_id is not None:
            return library_file.match_confidence
        inspected = None
        issue = None
        try:
            inspected = await inspect_file(session, library_file)
            issue = await find_candidate(session, inspected.evidence)
            if issue is not None:
                await self._accept_match(
                    session, library_file, issue, inspected, MatchConfidence.HIGH
                )
                return MatchConfidence.HIGH
        except ValidationError as exc:
            logger.info("matching_review", file_id=library_file.id, reason=exc.message)
        if library_file.issue_id is None and library_file.copy_issue_id is None:
            library_file.match_confidence = MatchConfidence.UNMATCHED
            if inspected is not None:
                metadata = inspected.evidence.metadata
                self._apply_metadata(library_file, metadata)
                if issue is None and metadata.parsed_release:
                    await self._create_suggestion_if_variant(
                        session, library_file, metadata.parsed_release
                    )
        return library_file.match_confidence

    async def manual_match(
        self,
        session: AsyncSession,
        library_file_id: int,
        issue_id: int,
        *,
        revision: str | None = None,
        review_guard: ReviewGuard | None = None,
    ) -> LibraryFile:
        """An explicit choice can supply missing evidence, not contradict it."""
        file = await session.get(LibraryFile, library_file_id)
        if not file:
            raise NotFoundError("LibraryFile", library_file_id)
        issue = await session.get(Issue, issue_id)
        if not issue:
            raise NotFoundError("Issue", issue_id)
        inspected = await inspect_file(session, file, revision=revision)
        await self._accept_match(
            session, file, issue, inspected, MatchConfidence.MANUAL, review_guard=review_guard
        )
        return file

    @staticmethod
    async def unmatch_file(
        session: AsyncSession,
        library_file_id: int,
    ) -> LibraryFile:
        """Remove the match from a library file."""
        library_file = await session.get(LibraryFile, library_file_id)
        if not library_file:
            raise NotFoundError("LibraryFile", library_file_id)

        if library_file.copy_issue_id is not None:
            raise ValidationError("Unlink this additional digital copy from Issue Details instead.")
        await release_file(session, library_file)
        library_file.issue_id = None
        library_file.match_confidence = MatchConfidence.UNMATCHED
        await session.flush()

        logger.info("matching_removed", file_id=library_file_id)
        # noinspection PyTypeChecker
        return library_file

    async def _create_suggestion_if_variant(
        self,
        session: AsyncSession,
        library_file: LibraryFile,
        parsed: ParsedRelease,
    ) -> None:
        """If the file looks like a variant type, suggest the related series.

        Detects whether the filename indicates an annual, TPB, etc. then
        checks if a matching base (standard) series exists in the DB.  If
        so, creates a :class:`MatchingSuggestion` for one-click resolution.
        """
        parsed_title = parsed.series_name or ""
        parsed_year = parsed.year

        # Use the ParsedRelease issue_type if available; fall back to title detection
        detected_type = parsed.issue_type.value
        if detected_type == "issue":
            title_type = detect_series_type(parsed_title)
            if title_type == "standard":
                return  # Not a variant, nothing to suggest
            detected_type = title_type

        if detected_type in ("issue", "standard"):
            return  # Not a variant, nothing to suggest

        # Extract the base series name
        base_title = extract_base_series_title(parsed_title)
        if base_title == parsed_title:
            return  # Couldn't extract a different base title

        # Check if a parent series exists locally
        candidates = await _get_candidate_series(session, base_title)
        parent: Series | None = None
        for series in candidates:
            match_result = self._name_matcher.match(base_title, str(series.title))
            if match_result.is_match and match_result.similarity >= 0.80:
                parent = series
                break

        if not parent:
            return  # No good parent candidate

        # Don't duplicate existing pending suggestions for the same file
        existing = await session.execute(
            select(MatchingSuggestion).where(
                MatchingSuggestion.library_file_id == library_file.id,
                MatchingSuggestion.status == SuggestionStatus.PENDING,
            )
        )
        if existing.scalar_one_or_none():
            return

        suggestion = MatchingSuggestion(
            library_file_id=library_file.id,
            parent_series_id=parent.id,
            suggested_title=parsed_title,
            suggested_year=parsed_year or parent.year_start,
            suggested_publisher=(
                parent.publisher.name if hasattr(parent, "publisher") and parent.publisher else None
            ),
            suggested_series_type=detected_type,
            detection_source="filename",
            confidence_score=0.8,
            reason=(
                f"File appears to be a {detected_type} of '{parent.title}' "
                f"but no matching series exists."
            ),
            status=SuggestionStatus.PENDING,
        )
        session.add(suggestion)
        logger.info(
            "matching_suggestion_created",
            file_id=library_file.id,
            parent_series_id=parent.id,
            suggested_type=detected_type,
            suggested_title=parsed_title,
        )

    async def _accept_match(
        self,
        session: AsyncSession,
        file: LibraryFile,
        issue: Issue,
        inspected: InspectedFile,
        confidence: MatchConfidence,
        *,
        review_guard: ReviewGuard | None = None,
    ) -> None:
        await claim_file(session, file, issue, inspected, confidence, review_guard=review_guard)
        self._apply_metadata(file, inspected.evidence.metadata)
        await session.flush()
        await session.refresh(file, ["updated_at"])
        await self._event_bus.emit(
            FileMatched(library_file_id=file.id, issue_id=issue.id, confidence=confidence)
        )

    @staticmethod
    def _apply_metadata(library_file: LibraryFile, metadata: SourceMetadata) -> None:
        """Persist parsed metadata onto the library file row."""
        library_file.has_comicinfo = bool(metadata.diagnostics.get("has_comicinfo"))
        if metadata.series_name:
            library_file.parsed_series = metadata.series_name
        if metadata.publisher:
            library_file.parsed_publisher = metadata.publisher
        if metadata.year:
            library_file.parsed_year = metadata.year
        if metadata.issue_number is not None:
            library_file.parsed_issue_number = metadata.issue_number


# ── Helpers ───────────────────────────────────────────────────────────


def _extract_comicvine_id(web: str | None) -> int | None:
    """Extract a ComicVine issue ID from a URL string."""
    if not web:
        return None
    match = _COMICVINE_URL_RE.search(web)
    if match:
        with contextlib.suppress(ValueError):
            return int(match.group(1))
    return None


def _year_close(a: int | None, b: int | None) -> bool:
    """Return True if two years are within ±1 of each other."""
    if a is None or b is None:
        return False
    return abs(a - b) <= 1


async def _get_candidate_series(
    session: AsyncSession,
    title: str,
) -> list[Series]:
    """Load candidate series from the database for name matching.

    Uses a broad ILIKE filter to narrow the DB query, then returns
    all candidates for the caller to evaluate via NameMatcher.
    """
    # Use first word of the normalized title for a broad DB filter
    first_word = title.split()[0] if title.strip() else title
    result = await session.execute(select(Series).where(Series.title.ilike(f"%{first_word}%")))
    candidates = list(result.scalars().all())

    # If no candidates from the broad filter, fall back to all series
    if not candidates:
        result = await session.execute(select(Series))
        candidates = list(result.scalars().all())

    return candidates


def _confidence_from_match(
    match_type: str,
    similarity: float,
    parsed_year: int | None,
    series_year: int | None,
) -> MatchConfidence:
    """Compute match confidence from NameMatcher result and year data."""
    year_close = _year_close(parsed_year, series_year) if parsed_year and series_year else False

    if match_type in ("exact", "alternate"):
        confidence = MatchConfidence.HIGH if year_close else MatchConfidence.MEDIUM
    elif match_type == "token_set":
        confidence = MatchConfidence.MEDIUM
    elif similarity >= 0.85:
        confidence = MatchConfidence.MEDIUM if year_close else MatchConfidence.LOW
    else:
        confidence = MatchConfidence.LOW

    logger.debug(
        "matching_confidence_computed",
        match_type=match_type,
        similarity=round(similarity, 3),
        year_close=year_close,
        confidence=str(confidence),
    )
    return confidence


async def _find_issue(
    session: AsyncSession,
    series_id: int,
    issue_number: float,
    *,
    issue_number_text: str | None = None,
) -> Issue | None:
    """Find one exact issue, failing closed on ambiguous legacy numeric identity."""
    if issue_number_text is not None:
        try:
            normalized_text = normalize_issue_number_text(issue_number_text)
        except ValueError:
            return None
        if not issue_number_text_matches_numeric(issue_number, normalized_text):
            return None
        result = await session.execute(
            select(Issue).where(
                Issue.series_id == series_id,
                Issue.issue_number_text == normalized_text,
            )
        )
        return result.scalar_one_or_none()

    result = await session.execute(
        select(Issue)
        .where(
            Issue.series_id == series_id,
            Issue.issue_number == issue_number,
        )
        .limit(2)
    )
    candidates = list(result.scalars().all())
    return candidates[0] if len(candidates) == 1 else None
