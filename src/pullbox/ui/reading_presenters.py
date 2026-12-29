"""Presentation models for private reading surfaces."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pullbox.services.cover_cache_service import thumbnail_url
from pullbox.ui.formatters import format_issue_number

if TYPE_CHECKING:
    from pullbox.services.reader_state_service import ReaderStateSnapshot
    from pullbox.services.reading_query_service import ReadingIssueRecord, ReadingStateProjection

ReadingCardView = Literal["continue", "want-to-read", "read"]


@dataclass(frozen=True, slots=True)
class ReadingIssueCardView:
    """One reusable, path-free card for the dashboard and Reading workspace."""

    issue_id: int
    series_id: int
    series_title: str
    issue_label: str
    issue_title: str | None
    cover_url: str | None
    fallback_covers: tuple[str, ...]
    readable: bool
    state_label: str
    progress_percent: int
    primary_label: str
    primary_url: str
    completion_action_label: str | None
    completion_action_value: bool | None
    queue_action_label: str | None
    queue_action_value: bool | None
    completed: bool
    want_to_read: bool
    density: str
    view: ReadingCardView


@dataclass(frozen=True, slots=True)
class IssueReadingView:
    """Private reading-state labels and commands for an existing issue surface."""

    state_label: str | None
    progress_label: str | None
    progress_percent: int
    primary_label: str | None
    completion_action_label: str | None
    completion_action_value: bool | None
    queue_action_label: str
    queue_action_value: bool
    completed: bool
    want_to_read: bool


def present_issue_reading(
    state: ReaderStateSnapshot | ReadingStateProjection | None,
    *,
    readable: bool,
) -> IssueReadingView:
    """Present private state without mixing it with acquisition status."""
    completed = state.is_completed if state is not None else False
    want_to_read = state.want_to_read if state is not None else False
    state_label: str | None = None
    progress_label: str | None = None
    progress_percent = 0
    if state is not None:
        if completed:
            state_label = "Read"
        elif (
            state.is_continue_candidate
            and state.last_page_index is not None
            and state.page_count is not None
        ):
            state_label = f"Page {state.last_page_index + 1} of {state.page_count}"
            progress_label = f"Page {state.last_page_index + 1}/{state.page_count}"
            progress_percent = state.position_percent
        else:
            state_label = "Unread"

    if not readable:
        primary_label = None
        completion_action_label = None
        completion_action_value = None
    elif completed:
        primary_label = "Read again"
        completion_action_label = "Mark unread"
        completion_action_value = False
    else:
        primary_label = "Continue" if state is not None and state.is_continue_candidate else "Read"
        completion_action_label = "Mark read"
        completion_action_value = True

    return IssueReadingView(
        state_label=state_label,
        progress_label=progress_label,
        progress_percent=progress_percent,
        primary_label=primary_label,
        completion_action_label=completion_action_label,
        completion_action_value=completion_action_value,
        queue_action_label="In Want to Read" if want_to_read else "Want to Read",
        queue_action_value=not want_to_read,
        completed=completed,
        want_to_read=want_to_read,
    )


def _cover_choices(record: ReadingIssueRecord) -> tuple[str, ...]:
    """Public cards use local grid endpoints, never provider URLs or fetch tickets."""
    issue = f"/api/v1/issues/{record.issue_id}"
    choices = []
    if record.readable and record.variant_key:
        choices.append(f"{issue}/variants/{record.variant_key}/cover")
    for path, url, resource in (
        (record.issue_cover_path, record.issue_cover_url, issue),
        (record.series_cover_path, record.series_cover_url, f"/api/v1/series/{record.series_id}"),
    ):
        if path and path.startswith("/covers/") and "\\" not in path:
            choices.append(path)
        elif path or url:
            choices.append(f"{resource}/cover")
    return tuple(src for choice in choices if (src := thumbnail_url(choice)))


def present_reading_issue(
    record: ReadingIssueRecord,
    *,
    density: str = "workspace",
    view: ReadingCardView = "continue",
) -> ReadingIssueCardView:
    """Convert a query projection into the canonical reading-card contract."""
    state = record.state
    state_label = _state_label(record)
    primary_label = _primary_label(record)
    primary_url = (
        f"/issues/{record.issue_id}?read=1" if record.readable else f"/issues/{record.issue_id}"
    )
    completion_action_label: str | None
    completion_action_value: bool | None
    if not record.readable:
        completion_action_label = None
        completion_action_value = None
    elif state.is_completed:
        completion_action_label = "Mark unread"
        completion_action_value = False
    else:
        completion_action_label = "Mark read"
        completion_action_value = True

    if view == "want-to-read":
        queue_action_label = "Remove"
        queue_action_value = False
    elif state.want_to_read:
        queue_action_label = None
        queue_action_value = None
    else:
        queue_action_label = "Want to Read"
        queue_action_value = True

    covers = _cover_choices(record)
    identity = record.identity
    number = format_issue_number(record.issue_number, record.issue_number_text)
    label = f"#{number}"
    series = record.series_title
    title = record.issue_title
    if identity and identity.book:
        label, title = identity.subtitle, None
    elif identity:
        title = identity.title if identity.title != f"{series} {label}" else None
        if record.series_year:
            series = f"{series} ({record.series_year})"
    return ReadingIssueCardView(
        issue_id=record.issue_id,
        series_id=record.series_id,
        series_title=series,
        issue_label=label,
        issue_title=title,
        cover_url=covers[0] if covers else None,
        fallback_covers=covers[1:],
        readable=record.readable,
        state_label=state_label,
        progress_percent=state.position_percent if state.is_continue_candidate else 0,
        primary_label=primary_label,
        primary_url=primary_url,
        completion_action_label=completion_action_label,
        completion_action_value=completion_action_value,
        queue_action_label=queue_action_label,
        queue_action_value=queue_action_value,
        completed=state.is_completed,
        want_to_read=state.want_to_read,
        density=density,
        view=view,
    )


def present_reading_issues(
    records: tuple[ReadingIssueRecord, ...],
    *,
    density: str = "workspace",
    view: ReadingCardView = "continue",
) -> tuple[ReadingIssueCardView, ...]:
    """Present a bounded tuple without leaking ORM or content details."""
    return tuple(present_reading_issue(record, density=density, view=view) for record in records)


def _state_label(record: ReadingIssueRecord) -> str:
    state = record.state
    if state.is_completed:
        return "Read"
    if not record.readable and state.want_to_read:
        return "File unavailable"
    if (
        state.is_continue_candidate
        and state.last_page_index is not None
        and state.page_count is not None
    ):
        position = f"Page {state.last_page_index + 1} of {state.page_count}"
        return f"{position} · {state.position_percent}%"
    if state.is_explicitly_unread or state.has_progress:
        return "Unread"
    if state.want_to_read:
        return "Not started"
    return "Unread"


def _primary_label(record: ReadingIssueRecord) -> str:
    if not record.readable:
        return "Open issue"
    if record.state.is_completed:
        return "Reread"
    if record.state.is_continue_candidate:
        return "Continue"
    return "Read"
