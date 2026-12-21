"""Only explicit, publisher-scoped imprint aliases belong in the library preview."""

from dataclasses import replace

from sqlalchemy import event, select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.services import publisher_relationships as relationships
from pullbox.services.imprint_reconciliation import preview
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
        label.publisher_id = unrelated.publisher_id
        await db.flush()
        (held,) = (await preview(db, relationships.Report())).records
        assert held.reason and not held.proposed
