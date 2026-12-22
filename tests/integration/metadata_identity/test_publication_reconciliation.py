"""Only evidence for the current verified identity can suggest a publication change."""

from datetime import UTC, datetime

from sqlalchemy import event, select

from pullbox.core.metadata_identity import IdentityEvidenceKind, MetadataSource
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
    SeriesProviderObservation,
)
from pullbox.providers.metadata.locg import EditionDetail, IssueDetails
from pullbox.schemas.publication import PublicationFacts, PublicationRead
from pullbox.services.editor_observations import Binding
from pullbox.services.locg_cache import LocgStore
from pullbox.services.publication_evidence import Evidence
from pullbox.services.publication_reconciliation import _compare, preview


async def seed(db):
    series = Series(title="A Collection", sort_title="Collection", year_start=2020)
    db.add(series)
    await db.flush()
    issue = Issue(series_id=series.id, issue_number=1, issue_type=IssueType.TPB)
    db.add(issue)
    await db.flush()
    metron = SeriesExternalIdentity(
        series_id=series.id,
        external_id="21",
        identity_namespace=Namespace.METRON,
        verification_state=State.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )
    locg = SeriesExternalIdentity(
        series_id=series.id,
        external_id="32",
        identity_namespace=Namespace.LOCG,
        verification_state=State.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )
    child = IssueExternalIdentity(
        issue_id=issue.id,
        external_id="33",
        identity_namespace=Namespace.LOCG,
        verification_state=State.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )
    db.add_all([metron, locg, child])
    await db.flush()
    db.add(
        SeriesProviderObservation(
            identity_id=metron.id,
            external_id="21",
            checked_at=datetime.now(UTC),
            values_json={
                "series_id": series.id,
                "source": "metron_api",
                "revision": 1,
                "cross_identities": [],
                "values": {
                    "title": "A Collection",
                    "year_start": "2020",
                    "series_type": "omnibus",
                },
            },
        )
    )
    db.add(
        IssueProviderObservation(
            identity_id=child.id,
            identity_revision=1,
            source="locg",
            parent_id=locg.id,
            parent_revision=1,
            checked_at=datetime.now(UTC),
            values_json={
                "issue_id": "33",
                "parent_id": "32",
                "number": "1",
                "detail": {"edition_format": "Trade Paperback", "isbn": "9780306406157"},
            },
        )
    )
    await db.flush()
    return series, metron, locg


async def test_comparisons_require_current_parent_and_printing_without_writes(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, metron, locg = await seed(db)
        ids = metron.id, locg.id
    writes = []

    def capture(conn, cursor, statement, *args):
        if statement.lower().lstrip().startswith(("update", "delete", "insert")):
            writes.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with factory() as db:
            (group,) = (await preview(db)).groups
            assert group.series.status == "Verified"
            assert {field.proposed for field in group.series.fields} == {
                "Collected Edition",
                "Omnibus",
            }
            (issue,) = group.issues
            assert issue.status == "Needs review"
            assert "printing" in issue.fields[0].reason
            assert issue.fields[0].proposed == "Trade Paperback"
            assert not (db.dirty or db.deleted or db.new or writes)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    async with factory.begin() as db:
        for identity in ids:
            parent = await db.get(SeriesExternalIdentity, identity)
            parent.revision += 1
        await db.flush()
        (group,) = (await preview(db)).groups
        assert group.series.status == group.issues[0].status == "Not enough evidence"


async def test_catalog_year_change_is_held(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        series.year_start = 2021
        await db.flush()
        (group,) = (await preview(db)).groups
        assert group.series.status == "Needs review"
        assert "year" in group.series.fields[0].reason


async def test_no_inferences_from_standard_or_absent_comparisons(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await seed(db)
        row = await db.scalar(select(SeriesProviderObservation))
        row.values_json = {
            **row.values_json,
            "values": {**row.values_json["values"], "series_type": "standard"},
        }
        await db.flush()
        (group,) = (await preview(db)).groups
        assert group.series.status == "Not enough evidence"
        assert "Metron" in group.unclassified
        assert "LOCG" in group.unavailable


async def test_verified_issue_classification_outlives_cached_details(identity_probe_db):
    from pullbox.services.publication_classification import record_locg_issue

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await seed(db)
        child = await db.scalar(select(IssueExternalIdentity))
        issue = await db.get(Issue, child.issue_id)
        issue.issue_type = IssueType.ISSUE
        await db.delete(await db.scalar(select(IssueProviderObservation)))
        await db.flush()
        await record_locg_issue(db, child, None, IssueDetails(edition_format="Hardcover"))
        (group,) = (await preview(db)).groups
        assert group.issues[0].fields[0].current == "Hardcover"
        child.revision += 1
        await db.flush()
        (group,) = (await preview(db)).groups
        assert not group.issues


async def test_cached_book_title_requires_the_reviewed_issue_and_series(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, _, parent = await seed(db)
        child = await db.scalar(select(IssueExternalIdentity))
        binding = Binding(child.id, child.revision, parent.id, parent.revision)
    store = LocgStore(factory)
    book = EditionDetail(
        id=33,
        parent_id=32,
        local_number="1",
        title="A Collection Vol. 1 TP",
        slug="a-collection-vol-1-tp",
    )
    await store.save_detail(32, book, IssueDetails(), datetime.now(UTC), binding)
    async with factory() as db:
        (group,) = (await preview(db)).groups
        fields = {f.label: f for f in group.issues[0].fields}
        assert fields["Numbering"].evidence == ("LOCG: Volume 1",)
        assert fields["Binding"].proposed == "Trade Paperback"
        assert "printing" in fields["Binding"].reason
    await store.save_detail(
        32, book, IssueDetails(), datetime.now(UTC), Binding(binding.id, binding.revision + 1)
    )
    async with factory() as db:
        (group,) = (await preview(db)).groups
        assert [f.label for f in group.issues[0].fields] == ["Binding"]


def test_no_silent_choice_for_conflicts_protected_blanks_and_reviewed_editions():
    gcd = Evidence(MetadataSource.GCD_LOCAL, PublicationFacts(binding="hardcover"))
    locg = Evidence("locg", PublicationFacts(binding="trade_paperback"))
    (conflict,) = _compare(
        PublicationRead(),
        "standard",
        [locg, gcd],
        set(),
        printing=True,
        reviewed=False,
    )
    assert not conflict.proposed and "disagree" in conflict.reason
    assert conflict.evidence == ("LOCG: Trade Paperback", "GCD Local: Hardcover")
    (locked,) = _compare(
        PublicationRead(),
        "standard",
        [gcd],
        {"binding"},
        printing=True,
        reviewed=True,
    )
    assert "protected" in locked.reason and "identity only" in locked.reason
