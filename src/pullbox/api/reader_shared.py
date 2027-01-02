"""Reader adapter helpers shared by the browser and scoped API."""

from fastapi import Request

from pullbox.config import get_settings
from pullbox.core.events import EventBus, ReaderCompletionChanged, ReaderWantToReadChanged
from pullbox.core.page_sources import ReaderResourceLimits
from pullbox.schemas.reader import ReaderStateResponse
from pullbox.services.reader_content_service import ReaderContentService
from pullbox.services.reader_state_service import (
    ReaderStateEventDescriptor,
    ReaderStateEventKind,
    ReaderStateSnapshot,
)
from pullbox.services.reading_query_service import ReadingStateProjection


def content_service(request: Request) -> ReaderContentService:
    app = request.app
    service = getattr(app.state, "reader_content_service", None)
    if isinstance(service, ReaderContentService):
        return service
    settings = get_settings()
    service = ReaderContentService(
        cache_dir=settings.data_dir / "reader-cache",
        limits=ReaderResourceLimits.from_settings(settings),
        max_open_sources=settings.reader_open_source_cache_size,
        max_cache_bytes=settings.reader_cache_max_mb * 1024 * 1024,
        max_workers=settings.reader_worker_count,
        worker_wait_seconds=settings.reader_worker_wait_seconds,
    )
    app.state.reader_content_service = service
    return service


def manifest_initial_page(
    state: ReaderStateSnapshot | None,
    *,
    current_page_count: int,
) -> int:
    if state is None or not state.is_continue_candidate or state.page_count != current_page_count:
        return 0
    return state.last_page_index or 0


def state_response(
    state: ReaderStateSnapshot | ReadingStateProjection | None,
) -> ReaderStateResponse:
    if state is None:
        return ReaderStateResponse(
            page_index=None,
            page_count=None,
            progress_updated_at=None,
            last_opened_at=None,
            completed_at=None,
            completion_updated_at=None,
            want_to_read=False,
            want_to_read_updated_at=None,
            state_version=0,
        )
    return ReaderStateResponse(
        page_index=state.last_page_index,
        page_count=state.page_count,
        progress_updated_at=state.progress_updated_at,
        last_opened_at=state.last_opened_at,
        completed_at=state.completed_at,
        completion_updated_at=state.completion_updated_at,
        want_to_read=state.want_to_read,
        want_to_read_updated_at=state.want_to_read_updated_at,
        state_version=state.state_version,
    )


async def emit_reader_events(
    descriptors: tuple[ReaderStateEventDescriptor, ...],
    event_bus: EventBus,
) -> None:
    for descriptor in descriptors:
        if descriptor.kind is ReaderStateEventKind.COMPLETION_CHANGED:
            if descriptor.completed is None or descriptor.origin is None:
                continue
            await event_bus.emit(
                ReaderCompletionChanged(
                    user_id=descriptor.user_id,
                    issue_id=descriptor.issue_id,
                    state_version=descriptor.state_version,
                    completed=descriptor.completed,
                    occurred_at=descriptor.occurred_at,
                    origin=descriptor.origin.value,
                )
            )
        elif descriptor.kind is ReaderStateEventKind.WANT_TO_READ_CHANGED:
            if descriptor.want_to_read is None:
                continue
            await event_bus.emit(
                ReaderWantToReadChanged(
                    user_id=descriptor.user_id,
                    issue_id=descriptor.issue_id,
                    state_version=descriptor.state_version,
                    enabled=descriptor.want_to_read,
                    occurred_at=descriptor.occurred_at,
                )
            )
