"""Release timing applies to automatic acquisition, not deliberate searches."""

from datetime import datetime, timedelta

from pullbox.core.timezone import get_timezone
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.services.search_targets import (
    load_issue_search_target,
    load_series_wanted_search_targets,
    load_wanted_issue_search_targets,
)
from pullbox.services.wanted_search_sweep import (
    create_wanted_search_sweep,
    load_wanted_search_batch,
    load_wanted_search_sweep,
)


async def test_scheduled_and_search_on_add_share_the_store_date_window(identity_probe_db):
    _, factory, _ = identity_probe_db
    today = datetime.now(get_timezone()).date()
    cutoff = today + timedelta(days=2)
    later = cutoff + timedelta(days=1)
    async with factory.begin() as db:
        series = Series(title="Lantern", sort_title="lantern", monitored=True)
        db.add(series)
        await db.flush()
        issues = [
            Issue(
                series_id=series.id,
                issue_number=i,
                status=IssueStatus.WANTED,
                store_date=store,
                release_date=cover,
            )
            for i, (store, cover) in enumerate(
                [(cutoff, later), (later, today), (None, None), (None, cutoff), (None, later)],
                start=1,
            )
        ]
        db.add_all(issues)
        await db.flush()
        expected = [issues[i].id for i in (0, 2, 3)]
        scheduled = await load_wanted_issue_search_targets(db)
        assert [t.issue_id for t in scheduled] == expected
        on_add = await load_series_wanted_search_targets(db, series.id)
        assert [t.issue_id for t in on_add] == expected
        manual = await load_series_wanted_search_targets(db, series.id, manual=True)
        assert [t.issue_id for t in manual] == [i.id for i in issues]
        assert (await load_issue_search_target(db, issues[1].id)).issue_id == issues[1].id

        sweep = await create_wanted_search_sweep(db, trigger_type="scheduled")
        assert sweep.pending_issue_ids == expected
        issues[0].store_date = later
        await db.flush()
        resumed = await load_wanted_search_sweep(db)
        batch = await load_wanted_search_batch(db, resumed, limit=20)
        assert batch.skipped_issue_ids == [issues[0].id]
        assert [t.issue_id for t in batch.targets] == expected[1:]

        await create_wanted_search_sweep(db, trigger_type="manual")
        issues[2].manual_skip = True
        await db.flush()
        manual_sweep = await load_wanted_search_sweep(db)
        batch = await load_wanted_search_batch(db, manual_sweep, limit=20)
        assert [t.issue_id for t in batch.targets] == [i.id for i in issues if not i.manual_skip]
        assert batch.skipped_issue_ids == [issues[2].id]
