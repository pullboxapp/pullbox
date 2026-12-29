"""Acquisition decisions, chapter reconciliation and file repairs are separate work."""

from sqlalchemy import select

from pullbox.models import DownloadState, Issue, IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.services.story_arc_search_targets import load_story_arc_missing_search_targets
from pullbox.services.story_arc_service import StoryArcService
from pullbox.services.story_arc_sync_recovery import load_story_arc_file_sync_status
from pullbox.ui.story_arc_presenters import load_story_arc_detail, load_story_arc_list_page
from tests.integration.metadata_identity.test_dashboard_acquisition import download, pending
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare


async def test_arc_evidence_agrees_on_every_page_and_after_archiving(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    service = StoryArcService()
    path = _comic(tmp_path, "extra.cbz")
    original = path.read_bytes()
    async with factory.begin() as db:
        root, series, first = await prepare(db, tmp_path)
        series.monitored = False
        arc = await service.create(db, name="Separate decisions", monitored=False)
        items = [first] + [
            Issue(series_id=series.id, issue_number=n, status=IssueStatus.SKIPPED)
            for n in range(4, 10)
        ]
        db.add_all(items[1:])
        await db.flush()
        owned, busy, review, stale, skipped, eligible, replacement = items
        extra = _owned(root, owned, path)
        extra.issue_id, extra.copy_issue_id = None, owned.id
        extra.storage_mode = LibraryFileStorageMode.REFERENCED
        owned.status = IssueStatus.WANTED
        skipped.manual_skip = True
        stale.status = IssueStatus.OWNED
        db.add_all(
            [
                extra,
                download(busy, DownloadState.COMPLETED),
                pending(review, "match"),
                pending(review, "other match"),
                pending(review, "repair", source_kind="direct", failure_class="metadata"),
                _owned(root, replacement, _comic(tmp_path, "primary.cbz")),
                download(replacement, DownloadState.DOWNLOADING),
            ]
        )
        for n, item in enumerate(items, 1):
            await service.add_membership(db, arc.id, issue_id=item.id, sequence_number=n)
        await service.add_membership(
            db, arc.id, issue_id=None, sequence_number=8, source_issue_number_text="10"
        )
        aid = arc.id
        revision = arc.revision

    async def registry(db):
        return await load_story_arc_list_page(
            db, q=None, lifecycle=None, monitored=None, page=1, per_page=25, user_id=1
        )

    async def detail(db, page):
        return await load_story_arc_detail(db, story_arc_id=aid, page=page, per_page=4, user_id=1)

    async with factory() as db:
        arcs = await registry(db)
        pages = [await detail(db, p) for p in (1, 2)]
        assert arcs.owned_count == 2
        assert (
            arcs.review_count == (await load_story_arc_file_sync_status(db, aid)).review_count == 3
        )
        for view in [arcs.items[0], *pages]:
            assert view.review_count == 3 and view.owned_count == 2
            assert view.acquisition_review_count == 2 and view.search_eligible_count == 1
        assert len(await load_story_arc_missing_search_targets(db, aid, manual=True)) == 1
        rows = [m for page in pages for m in page.memberships]
        assert rows[0].issue_status == "owned" and rows[1].issue_status == "downloading"
        assert rows[2].action.match and rows[2].action.recovery
        assert rows[3].action.stale
        assert not rows[4].searchable and rows[5].searchable
        assert rows[6].issue_status == "owned" and rows[6].action.active
        assert not rows[7].action
        assert not db.dirty
    async with factory.begin() as db:
        await service.archive(db, aid, expected_revision=revision)
    async with factory() as db:
        arcs = await registry(db)
        history = await detail(db, 2)
        assert arcs.items[0].lifecycle == StoryArcLifecycle.ARCHIVED.value
        assert history.owned_count == 2 and history.membership_count == 8
        assert not history.search_eligible_count and not any(
            m.searchable for m in history.memberships
        )
        for view in [arcs, arcs.items[0], history, await load_story_arc_file_sync_status(db, aid)]:
            assert view.review_count == 0
        assert (
            await db.scalar(select(Issue.status).where(Issue.id == owned.id)) == IssueStatus.WANTED
        )
        assert (await db.get(Issue, skipped.id)).manual_skip
        assert (await db.get(Issue, eligible.id)).status == IssueStatus.SKIPPED
        assert not db.dirty
    assert path.read_bytes() == original
