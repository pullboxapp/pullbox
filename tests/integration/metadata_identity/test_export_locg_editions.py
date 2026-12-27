"""Standalone edition exports must share the normal identity rules, not per-row reads."""

import json

from sqlalchemy import event, select

from pullbox.models import Issue, LocgEditionParent, Series, User
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import CatalogIssue, CatalogSelection, Publication, SeriesHit
from pullbox.services.locg_edition_parents import context
from pullbox.services.locg_editions import linked_edition
from pullbox.services.locg_series_add import record_edition_identity
from pullbox.utilities.export_links import provider_rows


async def test_export_batches_verified_editions_and_rejects_stale_proof(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as db:
        user = User(username="editor", password_hash="unused")
        db.add(user)
        await db.flush()
        ids = []
        for n in range(14):
            title = f"Book {n}"
            series = Series(
                title=title, sort_title=title, series_type=SeriesType.TPB, metadata_source="locg"
            )
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
            db.add(issue)
            await db.flush()
            key = 500 + n
            selection = CatalogSelection(
                SeriesHit(id=15, title="Example", slug="example"),
                (CatalogIssue(key, 1, "1"),),
                "a" * 64,
                Publication(id=key, title=title + " TP", slug=f"book-{key}"),
            )
            await record_edition_identity(db, issue, selection, user.id)
            ids.append(series.id)
        parents = list(await db.scalars(select(LocgEditionParent).order_by(LocgEditionParent.id)))
        links = list(
            await db.scalars(select(IssueExternalIdentity).order_by(IssueExternalIdentity.id))
        )
        events = list(await db.scalars(select(IssueIdentityEvent).order_by(IssueIdentityEvent.id)))
        parents[0].identity_revision += 1
        parents[1].slug = "../bad"
        events[2].request_fingerprint = "0" * 64
        links[3].evidence_locator = "{}"
        db.add(Issue(series_id=ids[4], issue_number=2))
        db.add(
            SeriesExternalIdentity(
                series_id=ids[5],
                identity_namespace="locg",
                external_id="77",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        for link in links[6:9]:
            legacy = json.loads(link.evidence_locator)
            del legacy["edition"]
            link.evidence_locator = json.dumps(legacy)
        # The latest event wins even when an earlier confirmation is valid.
        old = events[9]
        db.add(
            IssueIdentityEvent(
                issue_id=old.issue_id,
                identity_namespace="locg",
                external_id=old.external_id,
                verification_state="verified",
                evidence_kind="user_selection",
                request_fingerprint="0" * 64,
                request_json=old.request_json,
                event_key="f" * 64,
            )
        )

    async with factory() as db:
        expected = {}
        for sid in ids:
            if edition := await linked_edition(db, sid):
                expected[sid] = (edition.parent_id, (await context(db, edition)).slug)
        assert set(expected) == set(ids) - {ids[i] for i in (2, 3, 4, 5, 9)}
        statements = []

        def count_reads(conn, cursor, sql, *args):
            if sql.lstrip().upper().startswith("SELECT"):
                statements.append(sql)

        event.listen(engine.sync_engine, "before_cursor_execute", count_reads)
        try:
            rows, _ = await provider_rows(
                db, set(ids), set(), {"series_locg_id", "series_locg_url"}
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count_reads)
        assert rows[ids[5]]["series_locg_id"] == "77"
        for sid in ids:
            if sid == ids[5]:
                continue
            key, slug = expected.get(sid, (None, None))
            assert rows.get(sid, {}).get("series_locg_id") == key
            address = f"https://leagueofcomicgeeks.com/comics/series/{key}/{slug}" if slug else None
            assert rows.get(sid, {}).get("series_locg_url") == address
        assert len(statements) <= 6
