"""Resume separate series and story arc positions after a populated SQLite cutover."""

import asyncio
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.models import IssueStoryArc, StoryArc, StoryArcResolutionState, User
from pullbox.services.reader_arc_bookmarks import save_arc_bookmark
from pullbox.services.reader_content_service import (
    ReaderContentService,
    load_reader_source_record,
    resolve_reader_source,
)
from pullbox.services.reader_state_service import save_series_bookmark, update_reader_progress

SERIES, ARC = 1002, 56
FIRST, THIRD = 10032, 10034
ARC_NAME = "Reverse shelf"


async def save_in_sqlite():
    """Use the packaged SQLite reader to save two interior pages of real comics."""
    engine = create_async_engine("sqlite+aiosqlite:////data/pullbox.db")
    try:
        content = ReaderContentService(cache_dir=Path("/tmp/cutover-reader"))
        async with async_sessionmaker(engine).begin() as session:
            user = (await session.scalars(select(User.id).where(User.username == "reader"))).one()
            session.add(StoryArc(id=ARC, name=ARC_NAME))
            await session.flush()
            for position, (issue, page_index) in enumerate(((THIRD, 2), (FIRST, 1)), start=1):
                entry = IssueStoryArc(
                    story_arc_id=ARC,
                    sequence_number=position,
                    source_ordinal=position - 1,
                    issue_id=issue,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
                session.add(entry)
                await session.flush()
                record = await load_reader_source_record(session, issue)
                manifest = await content.get_manifest(resolve_reader_source(record))
                assert manifest.page_count == 5
                await update_reader_progress(
                    session,
                    user_id=user,
                    issue_id=issue,
                    revision=manifest.revision,
                    expected_revision=manifest.revision,
                    page_count=5,
                    expected_page_count=5,
                    page_index=page_index,
                    completion_candidate=False,
                )
                if issue == THIRD:
                    assert await save_series_bookmark(
                        session, user_id=user, series_id=SERIES, issue_id=issue
                    )
                else:
                    assert await save_arc_bookmark(
                        session, user_id=user, arc_id=ARC, entry_id=entry.id, issue_id=issue
                    )
    finally:
        await engine.dispose()


def verify(sql, db, *, arc_page):
    assert (
        sql(
            db,
            "SELECT s.issue_id,a.issue_id,m.issue_id,m.sequence_number "
            "FROM series_reader_bookmarks s JOIN users u ON u.id=s.user_id "
            "JOIN story_arc_reader_bookmarks a ON a.user_id=u.id "
            "JOIN issue_story_arcs m ON m.id=a.entry_id AND m.story_arc_id=a.story_arc_id "
            f"WHERE u.username='reader' AND s.series_id={SERIES} AND a.story_arc_id={ARC}",
        )
        == f"{THIRD}|{FIRST}|{FIRST}|2"
    )
    assert sql(
        db,
        "SELECT issue_id,last_page_index,page_count,completed_at IS NULL "
        "FROM issue_reader_states s JOIN users u ON u.id=s.user_id "
        f"WHERE u.username='reader' AND issue_id IN ({FIRST},{THIRD}) ORDER BY issue_id",
    ).splitlines() == [f"{FIRST}|{arc_page - 1}|5|t", f"{THIRD}|2|5|t"]


async def exercise(page, sql, db):
    from playwright.async_api import expect

    verify(sql, db, arc_page=2)
    status = page.get_by_test_id("comic-reader-page-status")
    arc = page.get_by_test_id("comic-reader-arc-position")

    async def continue_reading(path, label, issue, page_number):
        await page.goto(path)
        action = page.get_by_role("link", name=label, exact=True)
        await expect(action).to_have_attribute("href", re.compile(rf"^/issues/{issue}\?"))
        await action.click()
        await expect(status).to_have_text(f"Page {page_number} of 5")

    await continue_reading(f"/series/{SERIES}", "Continue series", THIRD, 3)
    await expect(arc).to_be_hidden()
    await continue_reading(f"/story-arcs/{ARC}", "Continue story arc", FIRST, 2)
    await expect(arc).to_have_text(f"Reading: {ARC_NAME} · 2 of 2")
    async with page.expect_response(
        lambda r: (
            r.request.method == "PUT"
            and r.url.endswith(f"/{FIRST}/progress")
            and r.request.post_data_json["page_index"] == 2
        )
    ) as saved:
        await page.get_by_test_id("comic-reader-next").click()
    assert (await saved.value).ok
    await expect(status).to_have_text("Page 3 of 5")
    await continue_reading(f"/series/{SERIES}", "Continue series", THIRD, 3)
    await expect(arc).to_be_hidden()
    verify(sql, db, arc_page=3)


if __name__ == "__main__":
    asyncio.run(save_in_sqlite())
