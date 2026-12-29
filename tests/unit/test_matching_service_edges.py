"""Failure and fallback coverage for local library matching."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pullbox.core.events import EventBus
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.release_parser import parse_release_title
from pullbox.core.source_metadata import SourceMetadata
from pullbox.models.library import LibraryFile, MatchConfidence
from pullbox.services.matching_service import MatchingService, _find_issue, _get_candidate_series


def _library_file(path: str, *, name: str = "Unknown.cbz") -> LibraryFile:
    return LibraryFile(
        id=7,
        file_path=path,
        file_name=name,
        file_size=1,
        file_format="cbz",
        match_confidence=MatchConfidence.UNMATCHED,
        library_root_id=1,
    )


@pytest.mark.asyncio
async def test_match_file_keeps_unavailable_files_in_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pullbox.services.matching_service.inspect_file",
        AsyncMock(side_effect=ValidationError("Missing file")),
    )
    result = await MatchingService(EventBus()).match_file(
        AsyncMock(), _library_file("/missing.cbz")
    )
    assert result is MatchConfidence.UNMATCHED


@pytest.mark.asyncio
async def test_manual_match_and_unmatch_reject_missing_rows() -> None:
    session = AsyncMock()
    session.get.return_value = None
    service = MatchingService(EventBus())

    with pytest.raises(NotFoundError, match="LibraryFile"):
        await service.manual_match(session, 1, 2)
    with pytest.raises(NotFoundError, match="LibraryFile"):
        await service.unmatch_file(session, 1)

    library_file = _library_file("/missing.cbz")
    session.get.side_effect = [library_file, None]
    with pytest.raises(NotFoundError, match="Issue"):
        await service.manual_match(session, 1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["unknown", "Batman Omnibus (2025).cbz"])
async def test_no_candidate_can_suggest_but_not_assign(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = MatchingService(EventBus())
    parsed = parse_release_title(name) if name != "unknown" else None
    metadata = SourceMetadata(original_title=name, parsed_release=parsed)
    inspected = SimpleNamespace(evidence=SimpleNamespace(metadata=metadata))
    monkeypatch.setattr(
        "pullbox.services.matching_service.inspect_file", AsyncMock(return_value=inspected)
    )
    monkeypatch.setattr(
        "pullbox.services.matching_service.find_candidate", AsyncMock(return_value=None)
    )
    suggestion = AsyncMock()
    monkeypatch.setattr(service, "_create_suggestion_if_variant", suggestion)
    file = _library_file("/source.cbz")
    assert await service.match_file(AsyncMock(), file) is MatchConfidence.UNMATCHED
    assert file.issue_id is None
    assert suggestion.await_count == int(parsed is not None)


@pytest.mark.asyncio
async def test_variant_suggestion_stops_for_standard_same_base_and_missing_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MatchingService(EventBus())
    session = AsyncMock()
    library_file = _library_file("/source.cbz")
    standard = parse_release_title("Batman 001.cbz")
    same_base = parse_release_title("Batman Omnibus.cbz")
    no_parent = parse_release_title("Batman Annual 001.cbz")
    assert standard is not None and same_base is not None and no_parent is not None

    await service._create_suggestion_if_variant(session, library_file, standard)
    await service._create_suggestion_if_variant(session, library_file, same_base)
    monkeypatch.setattr(
        "pullbox.services.matching_service._get_candidate_series",
        AsyncMock(return_value=[]),
    )
    await service._create_suggestion_if_variant(session, library_file, no_parent)

    session.add.assert_not_called()


def test_apply_metadata_only_overwrites_present_signals() -> None:
    library_file = _library_file("/source.cbz")

    MatchingService._apply_metadata(
        library_file,
        SourceMetadata(
            original_title="Batman 001.cbz",
            series_name="Batman",
            publisher="DC Comics",
            year=2025,
            issue_number=1,
        ),
    )

    assert library_file.parsed_series == "Batman"
    assert library_file.parsed_publisher == "DC Comics"
    assert library_file.parsed_year == 2025
    assert library_file.parsed_issue_number == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["issue_id", "copy_issue_id"])
async def test_automatic_rematch_cannot_take_a_registered_copy(column: str) -> None:
    file = _library_file("/source.cbz")
    setattr(file, column, 42)
    file.match_confidence = MatchConfidence.MANUAL
    session = AsyncMock()
    result = await MatchingService(EventBus()).match_file(session, file)
    assert result is MatchConfidence.MANUAL
    assert getattr(file, column) == 42
    session.flush.assert_not_called()


@pytest.mark.asyncio
async def test_candidate_loader_falls_back_to_all_series() -> None:
    first_result = MagicMock()
    first_result.scalars.return_value.all.return_value = []
    fallback = [SimpleNamespace(title="Batman")]
    second_result = MagicMock()
    second_result.scalars.return_value.all.return_value = fallback
    session = AsyncMock()
    session.execute.side_effect = [first_result, second_result]

    assert await _get_candidate_series(session, "Batman") == fallback
    assert session.execute.await_count == 2


@pytest.mark.asyncio
async def test_exact_issue_lookup_fails_closed_on_bad_or_conflicting_text() -> None:
    session = AsyncMock()

    assert await _find_issue(session, 1, 1, issue_number_text="invalid") is None
    assert await _find_issue(session, 1, 1, issue_number_text="2") is None
    session.execute.assert_not_awaited()
