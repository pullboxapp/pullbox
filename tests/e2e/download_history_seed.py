"""A second filtered History page for sorting and competing-input checks."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete

from pullbox.database import get_session_factory
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.e2e.conftest import _LiveServerURL


@contextmanager
def seed_history_pages(live_server: _LiveServerURL) -> Iterator[list[int]]:
    """Make the oldest record the largest, isolated from other tests in the module."""

    async def seed() -> list[int]:
        async with get_session_factory().begin() as session:
            rows = [
                DownloadHistory(
                    issue_id=1,
                    title=f"Batman & Flash + 東京 #{i:02} (Digital).cbz",
                    download_url=f"https://index.invalid/{i}",
                    state=DownloadState.FAILED,
                    download_client=DownloadClientType.SABNZBD,
                    file_size=100_000_000 if i == 1 else 5_000_000,
                    updated_at=datetime(2026, 4, 3, 18, 30, tzinfo=UTC),
                )
                for i in range(1, 27)
            ]
            session.add_all(rows)
            await session.flush()
            return [row.id for row in rows]

    async def cleanup(ids: list[int]) -> None:
        async with get_session_factory().begin() as session:
            await session.execute(delete(DownloadHistory).where(DownloadHistory.id.in_(ids)))

    ids = live_server.run_on_server(seed())
    try:
        yield ids
    finally:
        live_server.run_on_server(cleanup(ids))
