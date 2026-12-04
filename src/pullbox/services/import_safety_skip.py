"""Commit a Step 3 single-file skip before acknowledging the decision."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from pullbox.core.exceptions import PullboxError
from pullbox.core.sqlite_lock import sqlite_lock_retry_delay
from pullbox.models.import_job import ImportedSeries

logger = structlog.get_logger(__name__)
_ATTEMPTS = 3


class ImportReviewSkipBusyError(PullboxError):
    retry_after_seconds = 1

    def __init__(self) -> None:
        super().__init__(
            "Couldn't skip this file. The library is busy. Try again.",
            "IMPORT_REVIEW_SKIP_BUSY",
            503,
        )


@asynccontextmanager
async def _sqlite_skip_writer(
    engine: AsyncEngine, factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[AsyncSession]:
    async with engine.connect() as conn:
        previous = int((await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one())
        try:
            await conn.exec_driver_sql("PRAGMA busy_timeout=250")
            # End the PRAGMA transaction so the write session owns its commit.
            await conn.commit()
            async with factory(bind=conn) as writer:
                yield writer
        finally:
            if not conn.invalidated:
                try:
                    # A failed commit can leave SQLAlchemy waiting for a rollback.
                    await conn.rollback()
                    await conn.exec_driver_sql(f"PRAGMA busy_timeout={previous}")
                    # A busy COMMIT in DELETE mode leaves the SQLite transaction open.
                    # Roll it back on this same connection before another attempt can see it.
                    await conn.rollback()
                except BaseException:
                    await conn.invalidate()
                    raise


async def commit_review_file_skip(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    skip: Callable[[AsyncSession, int, int], Awaitable[ImportedSeries]],
    job_id: int,
    file_id: int,
) -> None:
    if session.get_bind().dialect.name != "sqlite":
        await skip(session, job_id, file_id)
        await session.commit()
        return

    engine = (await session.connection()).engine
    # Release the authentication transaction before checking out the writer.
    await session.commit()
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            async with _sqlite_skip_writer(engine, factory) as writer:
                await skip(writer, job_id, file_id)
                await writer.commit()
            return
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", None)
            if not isinstance(code, int) or code & 0xFF not in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise
            if attempt == _ATTEMPTS:
                raise ImportReviewSkipBusyError() from exc
            logger.debug(
                "import_review_skip_retrying", job_id=job_id, file_id=file_id, attempt=attempt
            )
            await asyncio.sleep(sqlite_lock_retry_delay(attempt))
