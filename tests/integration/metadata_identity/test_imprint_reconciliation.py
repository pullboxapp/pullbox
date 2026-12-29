"""Only explicit, publisher-scoped imprint aliases belong in the library preview."""

from dataclasses import replace

import pytest
from sqlalchemy import event, insert, select, update

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.services import imprint_reconciliation as imprints
from pullbox.services import publisher_relationships as relationships
from pullbox.services.imprint_reconciliation import preview
from pullbox.services.metadata_baselines import load_metadata_baseline
from tests.fixtures.publisher_reconciliation import imprint_snapshot


async def _series(db, publisher, title, label):
    parent = Publisher(name=publisher)
    db.add(parent)
    await db.flush()
    imprint = Imprint(name=label, publisher_id=parent.id)
    db.add(imprint)
    await db.flush()
    series = Series(title=title, sort_title=title, publisher_id=parent.id)
    db.add(series)
    await db.flush()
    return series, imprint


async def test_preview_only_compares_explicit_imprints_and_never_writes(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, label = await _series(db, "DC Comics", "Bleeding Hearts", "Vertigo Comics")
        series.imprint_id = label.id
        issues = [Issue(series_id=series.id, issue_number=i) for i in range(1, 6)]
        for issue in issues[2:]:
            issue.imprint_id = label.id
        db.add_all(issues)
        await db.flush()
        await imprint_snapshot(db, series, label.name)
        await imprint_snapshot(db, issues[1], None, locked=True)
        await imprint_snapshot(db, issues[2], label.name, locked=True)
        await imprint_snapshot(db, issues[3], "Another imprint")
        # Simulate an out-of-editor change after the baseline wrote the issue imprint.
        await db.refresh(issues[3])
        issues[3].imprint_id = label.id
        other, correct = await _series(db, "Dark Horse Comics", "Another book", "Curious Objects")
        other.imprint_id = correct.id

    statements = []

    def track(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", track)
    try:
        async with factory.begin() as db:
            report = await preview(db, relationships.Report())
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", track)
    assert statements and set(statements) == {"SELECT"}
    assert report.compared == 5
    assert len(report.records) == 4
    change = next(r for r in report.records if r.kind == Kind.SERIES)
    assert change.id == series.id and change.proposed == "Vertigo"
    assert not change.reason and not change.requires_relationship
    held = {r.id: r.reason for r in report.records if r.kind == Kind.ISSUE}
    assert "locked" in held[issues[2].id]
    assert "saved" in held[issues[3].id]
    assert "saved" in held[issues[4].id]


async def test_issue_alias_requires_verified_parent_before_and_after_reparenting(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, label = await _series(db, "Archaia", "Persephone", "BOOM! - Archaia")
        issue = Issue(series_id=series.id, issue_number=1, imprint_id=label.id)
        db.add(issue)
        await db.flush()
        await imprint_snapshot(db, issue, label.name)
        pair = relationships.Relationship(
            series.id,
            series.title,
            "Archaia",
            "Archaia",
            "Boom! Studios",
            "Boom! Studios",
            "Archaia",
        )
        missing = await preview(db, relationships.Report())
        assert missing.records[0].reason and not missing.records[0].proposed
        for unverified in (
            replace(pair, reason="The series title differs."),
            replace(pair, imprint=None, brands=("Archaia",)),
            replace(pair, imprint="Different line"),
        ):
            (held,) = (await preview(db, relationships.Report(1, (unverified,)))).records
            assert held.reason and not held.proposed
        report = await preview(db, relationships.Report(1, (pair,)))
        (item,) = report.records
        assert item.id == issue.id and item.kind == Kind.ISSUE
        assert item.publisher == "Archaia" and item.imprint == "BOOM! - Archaia"
        assert item.proposed_publisher == "Boom! Studios" and item.proposed == "Archaia"
        assert item.requires_relationship and not item.reason
        assert not report.ready_codes
        with pytest.raises(ValueError):
            await imprints.apply(db, 7, report.confirmation(7), [item.code])
        assert issue.imprint_id == label.id

        parent = Publisher(name="BOOM! Studios")
        db.add(parent)
        await db.flush()
        new = Imprint(name="Archaia", publisher_id=parent.id)
        db.add(new)
        await db.flush()
        series.publisher_id, series.imprint_id = parent.id, new.id
        await db.flush()
        (item,) = (await preview(db, relationships.Report())).records
        assert not item.requires_relationship and not item.reason
        assert item.proposed == "Archaia"
        assert issue.imprint_id == label.id
        assert await db.scalar(select(IssueMetadataBaseline.revision)) == 1
        unrelated, _ = await _series(db, "Other press", "Other book", "Other line")
        original_owner = label.publisher_id
        label.publisher_id = unrelated.publisher_id
        await db.flush()
        (held,) = (await preview(db, relationships.Report())).records
        assert held.reason and not held.proposed
        label.publisher_id = original_owner
        await db.flush()
        plan = await preview(db, relationships.Report())
        before = await load_metadata_baseline(db, Kind.ISSUE, issue.id)
        assert await imprints.apply(db, 7, plan.confirmation(7), [item.code]) == 1
        await db.refresh(issue)
        assert issue.imprint_id == new.id
        after = await load_metadata_baseline(db, Kind.ISSUE, issue.id)
        assert after.revision == before.revision + 1
        assert after.snapshot.values.imprint == "Archaia"
        assert after.snapshot.origins == before.snapshot.origins
        assert not (await preview(db, relationships.Report())).records


async def test_apply_corrects_only_selected_records_not_shared_imprints(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, label = await _series(db, "DC Comics", "Bleeding Hearts", "Vertigo Comics")
        series.imprint_id = label.id
        other = Series(
            title="Other", sort_title="Other", publisher_id=series.publisher_id, imprint_id=label.id
        )
        explicit, locked, blank, inherited = issues = [
            Issue(series_id=series.id, issue_number=i) for i in range(1, 5)
        ]
        db.add_all([other, *issues])
        await db.flush()
        for target in (series, other, explicit):
            await imprint_snapshot(db, target, label.name)
        await imprint_snapshot(db, locked, label.name, locked=True)
        await imprint_snapshot(db, blank, None, locked=True)
        plan = await preview(db, relationships.Report())
        proof = plan.confirmation(7)
        chosen = [f"series:{series.id}", f"issue:{explicit.id}"]
        assert set(plan.ready_codes) == {*chosen, f"series:{other.id}"}
        for invalid in ([], chosen * 2, [*chosen, f"issue:{locked.id}"], ["series:999999"]):
            with pytest.raises(ValueError):
                await imprints.apply(db, 7, proof, invalid)
        with pytest.raises(ValueError):
            await imprints.apply(db, 8, proof, chosen)
        assert await imprints.apply(db, 7, proof, chosen) == 2
        with pytest.raises(ValueError):
            await imprints.apply(db, 7, proof, chosen)
    async with factory() as db:
        canonical = await db.scalar(select(Imprint).where(Imprint.name == "Vertigo"))
        assert canonical.publisher_id == series.publisher_id
        assert (await db.get(Series, series.id)).imprint_id == canonical.id
        assert (await db.get(Issue, explicit.id)).imprint_id == canonical.id
        assert (await db.get(Imprint, label.id)).name == "Vertigo Comics"
        assert (await db.get(Series, other.id)).imprint_id == label.id
        assert (await db.get(Issue, locked.id)).imprint_id == label.id
        for issue in (inherited, blank):
            assert (await db.get(Issue, issue.id)).imprint_id is None
        for kind, target in ((Kind.SERIES, series), (Kind.ISSUE, explicit)):
            saved = await load_metadata_baseline(db, kind, target.id)
            assert saved.revision == 2 and saved.snapshot.values.imprint == "Vertigo"
        assert (await load_metadata_baseline(db, Kind.ISSUE, blank.id)).revision == 1
        assert (await preview(db, relationships.Report())).ready_codes == (f"series:{other.id}",)


async def test_apply_rejects_stale_batch_even_when_spelling_is_unchanged(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, label = await _series(db, "DC Comics", "Bleeding Hearts", "Vertigo Comics")
        series.imprint_id = label.id
        issue = Issue(series_id=series.id, issue_number=1)
        db.add(issue)
        await db.flush()
        await imprint_snapshot(db, series, label.name)
        await imprint_snapshot(db, issue, label.name)
        plan = await preview(db, relationships.Report())
        assert len(plan.ready_codes) == 2
        await db.execute(update(IssueMetadataBaseline).values(revision=2))
        with pytest.raises(ValueError):
            await imprints.apply(db, 7, plan.confirmation(7), list(plan.ready_codes))
        assert await db.scalar(select(SeriesMetadataBaseline.revision)) == 1
        assert await db.scalar(select(Series.imprint_id)) == label.id
        assert not await db.scalar(select(Imprint.id).where(Imprint.name == "Vertigo"))


async def test_parent_and_children_across_batches_are_atomic(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, label = await _series(db, "DC Comics", "Shared line", "Vertigo Comics")
        series.imprint_id = label.id
        issues = [
            Issue(series_id=series.id, issue_number=i, imprint_id=label.id) for i in range(1, 201)
        ]
        db.add_all(issues)
        await db.flush()
        await imprint_snapshot(db, series, label.name)
        await imprint_snapshot(db, issues[0], label.name)
        raw = await db.scalar(select(IssueMetadataBaseline.snapshot_json))
        await db.execute(
            insert(IssueMetadataBaseline),
            [{"issue_id": issue.id, "revision": 1, "snapshot_json": raw} for issue in issues[1:]],
        )
        plan = await preview(db, relationships.Report())
        assert len(plan.ready_codes) == 201
        token = plan.confirmation(7)
        save = imprints.save_metadata_baselines
        batches = []

        async def fail_second(session, writes, *, workflow):
            assert workflow == "reconcile"
            batches.append(len(writes))
            if len(batches) == 2:
                raise ValueError("Second batch failed")
            return await save(session, writes, workflow=workflow)

        with monkeypatch.context() as patch:
            patch.setattr(imprints, "save_metadata_baselines", fail_second)
            with pytest.raises(ValueError, match="Second batch failed"):
                await imprints.apply(db, 7, token, list(plan.ready_codes))
        assert batches == [200, 1]
        assert (await preview(db, relationships.Report())).fingerprint() == plan.fingerprint()
        assert not await db.scalar(select(Imprint.id).where(Imprint.name == "Vertigo"))
        assert await imprints.apply(db, 7, token, list(plan.ready_codes)) == 201
        assert not (await preview(db, relationships.Report())).records
